"""Tmux Session — interactive ``claude`` REPL inside a tmux session.

PR8 of the #486 sequence. New transport backend for the Dymok test agent
and (eventually) Misha. Bills against the Claude Code subscription's
interactive limits instead of the capped SDK credit pool that
``StreamingSession`` consumes.

## Architecture

Each TmuxSession owns a single detached tmux session named after the
agent (``pinky-<agent_name>``). Inside that tmux session, an
interactive ``claude --continue --dangerously-skip-permissions`` REPL
runs. Inbound messages are delivered via ``tmux send-keys``; outbound
responses are captured by transcript-file tailing and delivered through
the shared ``response_callback`` contract.

## State machine integration

TmuxSession adopts the full StateMachine matrix from PR1/#487 — same
choreography as ``StreamingSession`` after PR3-PR6:

- Cold-start: ``UNINITIALIZED → BOOTING`` via ``Trigger.BOOT``; on success
  ``BOOTING → CONNECTED`` via ``BOOT_COMPLETE``; on failure
  ``BOOTING → DEAD`` via ``BOOT_FAILED``.
- Cold-start guard widened to ``state in {UNINITIALIZED, BOOTING}`` to
  defend the concurrent-connect race fixed in PR6 (Murzik's catch on
  PR #494).
- Warm-reconnect: ``CONNECTED → RECONNECTING → CONNECTED|DEAD`` via the
  standard triggers (USER_AGENT for ``force_restart``, WATCHDOG for
  watchdog-driven restarts, INTERNAL for the completion edge).
- Idle-sleep: ``CONNECTED → IDLE_SLEEPING`` via USER_AGENT.

CodexSession's coarse 3-state derivation is intentionally NOT mirrored
here. Greenfield backend, full matrix from day one — exactly the design
Brad green-lit in the side-by-side framing.

## Resume handle

TmuxSession's resume handle is the **tmux session name** itself.
``claude --continue`` resolves by ``cwd``'s most-recent transcript, and
the tmux session pins ``cwd``, so the session name uniquely identifies a
resumable conversation. Survives daemon restart as long as the tmux
session stays alive.

## Out of scope for PR8

- Context-budget watchdog (``_check_context``). StreamingSession's
  context warn/restart logic is SDK-specific (uses ``get_context_usage``);
  the equivalent for tmux requires reading the transcript file's token
  totals. Deferred until response pipeline lands.
- ``cost_usd`` reporting. Documented as a known gap on the Transport
  protocol (``stats`` shape varies per backend; tmux can't report cost
  the way SDK does because billing is against the subscription, not the
  metered credit pool).
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import re
import secrets
import shlex
import sys
import threading
import time
import uuid
from collections import OrderedDict, deque
from collections.abc import Callable, Iterator
from contextlib import ExitStack
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from pathlib import Path
from stat import S_ISREG
from typing import Literal

from pinky_daemon import (
    claude_session_env,
    isolated_launch_env,
    launch_env_authority,
    tmux_launch_env,
    tmux_launch_env_loader,
    tmux_server_env,
)
from pinky_daemon.agent_registry import (
    CLAUDE_NATIVE_CROSS_SESSION_DENIED_TOOLS,
    claude_settings_update,
    replace_agent_bytes,
    replace_agent_text,
    resolve_agent_path,
    validate_restart_tokens_cap,
)
from pinky_daemon.api_readiness import (
    DeferredPrompt,
    api_allows_submission,
    defer_wake,
    render_prompt,
    wait_for_api,
)
from pinky_daemon.async_settings import run_settings_worker
from pinky_daemon.auth_relay import coordinator as _auth_relay
from pinky_daemon.auth_relay import extract_relay_oauth_url, looks_like_login_wall
from pinky_daemon.codex_tmux_transcript import _DISCOVERY_SCAN_LIMIT
from pinky_daemon.command_runner import (
    CommandRunner,
    ContainerCommandRunner,
    LocalCommandRunner,
    RunuserCommandRunner,
)
from pinky_daemon.context_window import _coerce_window
from pinky_daemon.effort import EFFORT_LEVELS, is_ultracode, resolve_cli_effort
from pinky_daemon.fallback_model import resolve_fallback_model
from pinky_daemon.isolated_files import open_owned_transcript
from pinky_daemon.pricing import compute_cost_from_usage
from pinky_daemon.runtime_model_catalog import ModelCatalogError
from pinky_daemon.scheduler_delivery import PASTE_HOLD_SECONDS, accept_in_turn, scheduler_busy_delay
from pinky_daemon.sessions import SessionUsage
from pinky_daemon.streaming_session import (
    StreamingSessionConfig,
    _is_outreach_tool,
    _log,
    _notify_turn_idle,
)
from pinky_daemon.tmux_targets import (
    _addressable,
    exact_pane_target,
    exact_session_target,
    text_argument,
)
from pinky_daemon.tmux_transcript import (
    _PLACEHOLDER_TRANSCRIPT_PATH,
    _RETIRE_DISCOVERY_ALLOWANCE_SEC,
    TmuxTranscriptTailer,
    TurnResponse,
    claude_project_slug,
)
from pinky_daemon.transcript_fold_history import (
    FoldHistoryIndex,
)
from pinky_daemon.transcript_fold_history import (
    _TranscriptProbeFoldChain as _TranscriptProbeFoldChain,
)
from pinky_daemon.transcript_fold_history import (
    _TranscriptProbeFoldOccurrence as _TranscriptProbeFoldOccurrence,
)
from pinky_daemon.transcript_fold_history import (
    _TranscriptProbeRow as _TranscriptProbeRow,
)
from pinky_daemon.transport import TransportReplacementMixin
from pinky_daemon.transport_state import (
    SessionState,
    StateMachine,
    Trigger,
)
from pinky_daemon.wake_context import WakeContextDelivery
from pinky_daemon.wake_prompt import (
    WakePromptInput,
    WakeReason,
    build_context_autorestart_prompt,
    build_context_nudge_prompt,
    build_idle_sleep_prompt,
    build_wake_prompt,
)
from pinky_daemon.watchdog_log import log_watchdog_decision

# Narrow test seam for engine-controlled delays. Keep the asyncio module's
# global sleep untouched so independent event loops cannot interfere.
_async_sleep = asyncio.sleep


def _regular_transcript_candidates(paths: Iterator[Path]) -> Iterator[tuple[Path, float]]:
    """Yield regular files and their mtimes, isolating each filesystem failure."""
    for path in paths:
        try:
            metadata = path.lstat()
        except OSError:
            continue
        if S_ISREG(metadata.st_mode):
            yield path, metadata.st_mtime


# Soft context-watermark default (#614) — used when an agent's
# ``context_nudge_threshold_pct`` is unset (0). Sits well below the
# hard ``restart_threshold_pct`` (default 80) so the agent gets an
# early, graceful heads-up to checkpoint before the safety net trips.
DEFAULT_CONTEXT_NUDGE_THRESHOLD_PCT = 35.0

# A successful force-fresh launch can be followed by delayed watchdog/broker
# wakes that still see the old transcript on disk.  Keep those respawns fresh
# long enough to cover the scheduler's five-attempt resurrection burst
# (30-second ticks).  The first completed replacement turn clears it sooner;
# otherwise it remains deliberately bounded so legitimate warm-wake-after-
# crash returns to normal ``--continue`` behavior.
FRESH_CONTEXT_RESPAWN_GRACE_SEC = 180.0

# Allow namespace entry and interpreter startup the same budget as credential seeding.
_NAMESPACE_SEED_TIMEOUT_SEC = 15.0
# Cache both target programs once. Only the small loader crosses tmux's
# command-size boundary; staging uses the runner directly.
_LAUNCH_ENV_LOADER_SOURCE = Path(tmux_launch_env_loader.__file__).read_text()
_LAUNCH_ENV_SOURCE = (
    "import sys, types\n"
    "_package = types.ModuleType('pinky_daemon')\n"
    "_package.__path__ = []\n"
    "sys.modules['pinky_daemon'] = _package\n"
    "_loader = types.ModuleType('pinky_daemon.tmux_launch_env_loader')\n"
    f"exec({_LAUNCH_ENV_LOADER_SOURCE!r}, _loader.__dict__)\n"
    "sys.modules[_loader.__name__] = _loader\n"
    f"exec({Path(tmux_launch_env.__file__).read_text()!r})\n"
)

# ──────────────────────────────────────────────────────────────────────────
# Tmux subprocess control
# ──────────────────────────────────────────────────────────────────────────


# Context-lock check (pulse-v2 port, queue-drain.ts:252-263). When the
# daemon-level context manager is mid-rewrite of an agent's CLAUDE.md /
# transcript files, it touches ``data/transport-locks/<agent>.lock`` to
# tell the worker to skip pasting for now. Directory is the repo-root
# ``data/transport-locks/`` — consistent with other runtime-state dirs
# under ``data/`` (``data/agents/``, ``data/transfers/``, ``data/kb/``)
# and not per-agent because the lock signals daemon-wide intent, not
# agent-internal state.
_TRANSPORT_LOCK_DIR = Path("data/transport-locks")


# ──────────────────────────────────────────────────────────────────────────
# Claude Code first-run trust pre-seed (#112)
# ──────────────────────────────────────────────────────────────────────────
#
# A fresh ``claude`` REPL on a box that has never run Claude Code in this
# agent-home wedges at three interactive first-run gates:
#   1. the login / onboarding wizard ("Welcome to Claude Code")
#   2. "Do you trust the files in this folder?"
#   3. "Bypass Permissions mode" acceptance
# ``claude --dangerously-skip-permissions`` does NOT auto-accept either —
# the pane parks at the prompt, no transcript is ever written, and the
# session sits CONNECTED-but-mute with ``pending_responses=true`` forever
# (the symptom that wedged Angel on a fresh box). Claude Code persists the
# "already accepted" state in its global ``.claude.json``; pre-seeding the
# relevant flags before launch makes every new tmux agent boot clean on
# any box without an operator manually clearing the prompts.

# Serializes read-modify-write of the shared ``.claude.json`` across the
# daemon's concurrent agent launches so two simultaneous seeds can't drop
# each other's ``projects[...]`` entry (last-write-wins clobber).
#
# NOTE (cross-process race, accepted): this lock only serializes seeds
# WITHIN the daemon process. On a box where many agents' ``claude``
# processes share one ``.claude.json``, an already-running claude could
# write its own per-session keys (``numStartups``, ``lastCost``, ...)
# between our read and our ``os.replace`` — silently dropping that write.
# Window is tiny and severity low (those keys are non-load-bearing
# telemetry), so we accept it for now. A file lock (``fcntl.flock``)
# around the read-modify-write is the proper fix if this ever matters.
_CLAUDE_JSON_SEED_LOCK = threading.Lock()

_CLAUDE_AUTH_MODE_ENV = "PINKY_CLAUDE_AUTH_MODE"
_CLAUDE_AUTH_MODE_SHARED_REFRESH = "shared_refresh_file"
_CLAUDE_AUTH_MODE_PER_AGENT_OAUTH = "per_agent_oauth"
_CLAUDE_AUTH_MODES = {
    _CLAUDE_AUTH_MODE_SHARED_REFRESH,
    _CLAUDE_AUTH_MODE_PER_AGENT_OAUTH,
}


def _claude_auth_mode_env_for_agent(agent_name: str | None) -> str | None:
    if not agent_name:
        return None
    suffix = re.sub(r"[^A-Za-z0-9]", "_", agent_name).upper()
    return f"{_CLAUDE_AUTH_MODE_ENV}_{suffix}"


def _resolve_claude_auth_mode(raw: str, *, source: str) -> str | None:
    mode = raw.strip().lower() or _CLAUDE_AUTH_MODE_SHARED_REFRESH
    if mode in _CLAUDE_AUTH_MODES:
        return mode
    _log(
        f"tmux: unsupported {source}={raw!r}; "
        f"falling back to {_CLAUDE_AUTH_MODE_ENV}"
    )
    return None


def _claude_auth_mode(agent_name: str | None = None) -> str:
    """Auth mode for Claude Code tmux sessions.

    The default preserves the historical bootstrap path: copy the daemon user's
    Claude subscription OAuth credentials into container agents. A per-agent
    ``PINKY_CLAUDE_AUTH_MODE_<AGENT>`` override wins over the fleet-wide
    ``PINKY_CLAUDE_AUTH_MODE`` so one container can be canaried without putting
    the whole daemon into ``per_agent_oauth``. ``per_agent_oauth`` is the durable
    interactive-container mode: each agent owns its own Claude login in its
    container home volume, and the daemon must never import shared host
    credentials on normal restart/update.
    """
    agent_env = _claude_auth_mode_env_for_agent(agent_name)
    if agent_env:
        raw_agent = os.environ.get(agent_env)
        if raw_agent is not None:
            mode = _resolve_claude_auth_mode(raw_agent, source=agent_env)
            if mode is not None:
                return mode
    raw = os.environ.get(_CLAUDE_AUTH_MODE_ENV, _CLAUDE_AUTH_MODE_SHARED_REFRESH)
    mode = _resolve_claude_auth_mode(raw, source=_CLAUDE_AUTH_MODE_ENV)
    if mode is not None:
        return mode
    return _CLAUDE_AUTH_MODE_SHARED_REFRESH


def _credential_fingerprint(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()[:12]


def _claude_creds_state(path: Path) -> str:
    """Return non-secret telemetry for a Claude Code credentials file."""
    if not path.exists():
        return "home_creds_present=false"
    try:
        data = json.loads(path.read_text())
    except Exception as e:
        return (
            "home_creds_present=true home_creds_parse_error="
            f"{type(e).__name__}"
        )
    if not isinstance(data, dict):
        return "home_creds_present=true home_creds_parse_error=not_object"
    oauth = data.get("claudeAiOauth")
    if not isinstance(oauth, dict):
        return "home_creds_present=true home_creds_has_refresh=false"
    refresh = oauth.get("refreshToken")
    access = oauth.get("accessToken")
    refresh_s = refresh if isinstance(refresh, str) else ""
    access_s = access if isinstance(access, str) else ""
    fp_token = refresh_s or access_s
    parts = [
        "home_creds_present=true",
        f"home_creds_has_refresh={str(bool(refresh_s)).lower()}",
    ]
    expires_at = oauth.get("expiresAt")
    if isinstance(expires_at, int):
        parts.append(f"home_creds_expires_at={expires_at}")
    if fp_token:
        parts.append(f"creds_fingerprint={_credential_fingerprint(fp_token)}")
    return " ".join(parts)


_CONTAINER_CREDS_STATE_PY = (
    "import hashlib,json,os,pathlib\n"
    "p=pathlib.Path(os.environ.get('HOME') or '/')/'.claude'/'.credentials.json'\n"
    "def fp(s): return hashlib.sha256(s.encode('utf-8')).hexdigest()[:12]\n"
    "if not p.exists():\n"
    "    print('home_creds_present=false')\n"
    "    raise SystemExit(0)\n"
    "try:\n"
    "    d=json.loads(p.read_text())\n"
    "except Exception as e:\n"
    "    print('home_creds_present=true home_creds_parse_error='+type(e).__name__)\n"
    "    raise SystemExit(0)\n"
    "if not isinstance(d,dict):\n"
    "    print('home_creds_present=true home_creds_parse_error=not_object')\n"
    "    raise SystemExit(0)\n"
    "o=d.get('claudeAiOauth')\n"
    "if not isinstance(o,dict):\n"
    "    print('home_creds_present=true home_creds_has_refresh=false')\n"
    "    raise SystemExit(0)\n"
    "r=o.get('refreshToken') if isinstance(o.get('refreshToken'),str) else ''\n"
    "a=o.get('accessToken') if isinstance(o.get('accessToken'),str) else ''\n"
    "parts=['home_creds_present=true','home_creds_has_refresh='+str(bool(r)).lower()]\n"
    "if isinstance(o.get('expiresAt'),int): parts.append('home_creds_expires_at='+str(o['expiresAt']))\n"
    "tok=r or a\n"
    "if tok: parts.append('creds_fingerprint='+fp(tok))\n"
    "print(' '.join(parts))\n"
)


def _resolve_claude_config_path(env: dict[str, str] | None = None) -> Path:
    """Resolve the path to Claude Code's global ``.claude.json``.

    Mirrors the CLI's resolution: ``$CLAUDE_CONFIG_DIR/.claude.json`` when
    ``CLAUDE_CONFIG_DIR`` is set, else ``$HOME/.claude.json``. ``env``
    defaults to the daemon process environment. Managed launch callers supply
    the captured pane HOME and explicit configuration-directory selection so
    trust seeding and the child resolve the same file. Injectable for tests.
    """
    e = env if env is not None else os.environ
    cfg_dir = (e.get("CLAUDE_CONFIG_DIR") or "").strip()
    base = Path(cfg_dir) if cfg_dir else Path(e.get("HOME") or Path.home())
    return base / ".claude.json"


# Sentinel distinguishing "caller passed no agent" from "caller passed None
# (= local)" in the container-aware helpers below.
_UNSET = object()


def _container_start_timeout_sec() -> float:
    """Budget for provision+start of a container at spawn (#638). Separate from
    (and much larger than) the 60s cold-start umbrella because it can include a
    legitimate multi-minute ``podman pull`` on slow links. Env-overridable."""
    raw = os.environ.get("PINKY_CONTAINER_START_TIMEOUT_SEC", "").strip()
    try:
        val = float(raw) if raw else 600.0
    except (TypeError, ValueError):
        val = 600.0
    return max(val, 1.0)


def _is_dead_runtime_stderr(stderr: str) -> bool:
    """True when a tmux command's stderr says the execution substrate is gone —
    either the tmux pane itself, or (for container agents, #638) the container
    that ``podman exec`` needs. Both mean the same thing for the session state
    machine: no future paste can succeed, so the worker must schedule disconnect
    instead of silently eating every subsequent message against a zombie."""
    low = (stderr or "").lower()
    if any(
        needle in low
        for needle in (
            "can't find pane",
            # Exact ``=NAME:`` pane targets report a vanished session this way.
            "can't find session",
            # podman exec into a stopped container
            "can only create exec sessions on running containers",
            # podman/docker: container was removed entirely
            "no such container",
        )
    ):
        return True
    # docker exec into a stopped container: "Error response from daemon:
    # container <id> is not running" — the id sits between the words, so a
    # contiguous-substring needle can never match. Require both fragments.
    return "container" in low and "is not running" in low


_CLAUDE_MANAGED_DENY_KEY = "_pinkyManagedDeny"


def _claude_required_denies(disallowed_tools: list[str]) -> list[str]:
    stored = disallowed_tools if isinstance(disallowed_tools, list) else []
    return list(
        dict.fromkeys(
            [
                *CLAUDE_NATIVE_CROSS_SESSION_DENIED_TOOLS,
                *(tool for tool in stored if isinstance(tool, str)),
            ]
        )
    )


def _seed_claude_denied_tools(
    agent_name: str,
    project_dir: str,
    disallowed_tools: list[str],
) -> bool:
    """Reconcile owned deny entries without claiming pre-existing rules."""
    with claude_settings_update():
        path = resolve_agent_path(agent_name, project_dir, ".claude", "settings.json")
        try:
            original = path.read_bytes() if path.exists() else b"{}"
            settings = json.loads(original.decode("utf-8"))
        except (json.JSONDecodeError, UnicodeDecodeError):
            # Preserve malformed hook configuration before repairing policy.
            stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%S.%fZ")
            backup = path.with_name(f"{path.name}.invalid-{stamp}")
            replace_agent_bytes(
                agent_name, project_dir, backup, original,
                create_only=True, nofollow=True,
            )
            _log(f"WARN settings deny seed preserved invalid settings in {backup}")
            settings = {}
        if not isinstance(settings, dict):
            settings = {}
        changed = False
        permissions = settings.get("permissions")
        if not isinstance(permissions, dict):
            permissions = {}
            settings["permissions"] = permissions
            changed = True
        denied_tools = permissions.get("deny")
        if not isinstance(denied_tools, list):
            denied_tools = []
            permissions["deny"] = denied_tools
            changed = True
        required = _claude_required_denies(disallowed_tools)
        managed = settings.get(_CLAUDE_MANAGED_DENY_KEY, [])
        if not isinstance(managed, list) or any(not isinstance(tool, str) for tool in managed):
            managed = []
        managed = list(dict.fromkeys(managed))
        for tool in managed:
            if tool not in required and tool in denied_tools:
                denied_tools.remove(tool)
                changed = True
        new_managed = [tool for tool in managed if tool in required]
        for tool in required:
            if tool not in denied_tools:
                denied_tools.append(tool)
                if tool not in new_managed:
                    new_managed.append(tool)
                changed = True
        if (new_managed or _CLAUDE_MANAGED_DENY_KEY in settings) and (
            settings.get(_CLAUDE_MANAGED_DENY_KEY) != new_managed
        ):
            settings[_CLAUDE_MANAGED_DENY_KEY] = new_managed
            changed = True
        if changed:
            replace_agent_text(
                agent_name,
                project_dir,
                path,
                json.dumps(settings, indent=2) + "\n",
                nofollow=True,
            )
        return changed


def _seed_claude_trust_file(config_path: Path, project_dir: str) -> bool:
    """Idempotently pre-seed first-run trust/bypass flags in
    ``config_path`` (Claude Code's ``.claude.json``) for ``project_dir``.

    Sets top-level ``bypassPermissionsModeAccepted`` +
    ``hasCompletedOnboarding`` and, under ``projects[<resolved
    project_dir>]``, ``hasTrustDialogAccepted`` +
    ``hasCompletedProjectOnboarding`` — all to ``True``. Preserves every
    other key (the file also holds oauth creds + per-project history).

    Returns ``True`` if the file was modified, ``False`` if every flag was
    already set (no write). Raises on a corrupt/non-object file rather than
    clobbering it — callers treat seeding as best-effort and swallow.

    Atomic: writes a sibling temp file and ``os.replace``s it in, so a
    concurrent reader never sees a half-written config. Serialized
    process-wide via ``_CLAUDE_JSON_SEED_LOCK``.
    """
    proj_key = str(Path(project_dir).resolve())
    with _CLAUDE_JSON_SEED_LOCK:
        data: dict = {}
        if config_path.exists():
            with config_path.open("r", encoding="utf-8") as f:
                data = json.load(f)
            if not isinstance(data, dict):
                raise ValueError(
                    f"{config_path} root is not a JSON object "
                    f"(got {type(data).__name__}) — refusing to overwrite"
                )

        changed = False
        # Top-level first-run gates, re-asserted on every launch.
        # ``hasCompletedOnboarding`` skips the initial login/onboarding wizard
        # ("Welcome to Claude Code"); ``bypassPermissionsModeAccepted`` skips
        # the "Bypass Permissions mode" consent. Both persist globally in
        # ``.claude.json`` — but when a shared-home fleet corrupts that file and
        # the CLI recreates it BLANK, both vanish and every agent re-wedges at
        # the wizard. Seeding them here makes the corruption self-heal: the next
        # launch repairs the config instead of parking at an interactive prompt.
        for flag in ("bypassPermissionsModeAccepted", "hasCompletedOnboarding"):
            if data.get(flag) is not True:
                data[flag] = True
                changed = True

        projects = data.setdefault("projects", {})
        if not isinstance(projects, dict):
            raise ValueError(f"{config_path} 'projects' is not an object")
        proj = projects.setdefault(proj_key, {})
        if not isinstance(proj, dict):
            raise ValueError(f"{config_path} projects[{proj_key!r}] is not an object")
        for flag in ("hasTrustDialogAccepted", "hasCompletedProjectOnboarding"):
            if proj.get(flag) is not True:
                proj[flag] = True
                changed = True

        if changed:
            config_path.parent.mkdir(parents=True, exist_ok=True)
            tmp = config_path.parent / f".claude.json.pinky-seed.{os.getpid()}.tmp"
            with tmp.open("w", encoding="utf-8") as f:
                json.dump(data, f, indent=2)
            os.replace(tmp, config_path)
        return changed

# Transient-failure retry cadence for the worker loop. Fixed (not
# exponential) — mirrors pulse-v2's poll cadence and keeps the
# semantics simple: "park, sleep, retry the same turn". The worker
# does not move on to the next queue item until the inflight turn
# either succeeds or hits a permanent failure.
_TRANSIENT_RETRY_BACKOFF_SEC = 2.0

# Bounded retry budget for per-turn delivery attempts that died on the
# tmux command timeout (``_TmuxControl._run``'s 5s subprocess ceiling).
# A momentarily busy tmux server / loaded host is transient; treating it
# as permanent silently dropped the user's message. Kept small because a
# retry after a timeout that landed AFTER the paste could double-paste
# the prompt into the input area.
_DELIVERY_TIMEOUT_RETRY_LIMIT = 3

# Capture-pane double-submit guard (see ``_timed_out_turn_landed``).
# ``_PANE_MARKER_CHARS`` is how much of the prompt's first line we look
# for in the pane -- short enough to survive an 80-col pane without
# wrapping, long enough to be distinctive. Markers shorter than
# ``_PANE_MARKER_MIN_CHARS`` are too ambiguous to trust (a false match
# would silently drop the message), so the guard declines and the worker
# falls back to a plain retry.
_PANE_MARKER_CHARS = 40
_PANE_MARKER_MIN_CHARS = 12

# Issue #953 — Claude's composer needs more time to absorb/render a large
# bracketed paste before the submit Enter arrives.  The old fixed 300 ms delay
# was adequate for short prompts but lost Enter on a live 6,207-character wake
# prompt.  Scale the Claude delay with payload size, while bounding startup
# latency.  Codex keeps its independently validated 4,000 ms override.
_PASTE_ENTER_BASE_DELAY_MS = 300
_PASTE_ENTER_DELAY_CHARS_PER_MS = 4
_PASTE_ENTER_MAX_DELAY_MS = 2_000

# Wait for exact transcript evidence that a wake prompt started, then retry
# only Enter (never the already-pasted text) while the prompt remains visible
# in the composer.  Three total submit attempts match the bounded retry shape
# used by the dashboard terminal transport.
_WAKE_SUBMISSION_RECEIPT_TIMEOUT_SEC = 5.0
_WAKE_SUBMISSION_STORM_RECEIPT_TIMEOUT_SEC = 20.0
_WAKE_SUBMISSION_MAX_RECEIPT_TIMEOUT_SEC = 30.0
_WAKE_LAUNCH_UPTIME_WINDOW_SEC = 120.0
_WAKE_LAUNCH_SPAWN_WINDOW_SEC = 90.0
_WAKE_PROMPT_PROBE_RETRY_DELAYS = (1, 2, 4)
_WAKE_PROMPT_PROBE_BUDGET_SEC = 30.0
_WAKE_SUBMISSION_ENTER_RETRY_LIMIT = 2
# A context-restart wake that exhausts the ordinary verifier gets one final
# receipt-only grace window.  The mechanical exactly-once contract is narrow:
# the original wake text is never pasted a second time.  A distinct broker
# continuation is protected by enqueue/drain late-row fences, with the
# instruction's semantic guard covering the residual post-drain-check window.
# An empty composer can mean Claude already accepted the original while
# transcript/tailer evidence still lags, so pane state cannot authorize replay.
_WAKE_SUBMISSION_RECEIPT_QUIESCENCE_SEC = 5.0
_WAKE_SUBMISSION_BROKER_TIMEOUT_SEC = 5.0
_WAKE_CONTEXT_RELOAD_INSTRUCTION = (
    "CONTEXT-RELOAD: If an orientation wake for this session already appears "
    "above and you have begun acting on it, say 'already oriented' in your own "
    "turn (do not message transport-recovery: it is a daemon sender and nothing "
    "reads replies), do not reload or restart, and continue the work you were "
    "doing in this same turn. Otherwise, reload the saved continuation state now with load_my_context, "
    "then resume from that durable artifact. This is a distinct recovery "
    "instruction; never replay the failed orientation wake text."
)


class _WakeLaunchHistory:
    """Monotonic launch pressure shared by the daemon's tmux sessions."""

    def __init__(self, daemon_started_at: float | None = None):
        self.daemon_started_at = time.monotonic() if daemon_started_at is None else daemon_started_at
        self._spawns: deque[float] = deque()

    def _prune(self, now: float) -> None:
        while self._spawns and self._spawns[0] < now - _WAKE_LAUNCH_SPAWN_WINDOW_SEC:
            self._spawns.popleft()

    def record_spawn(self, *, now: float | None = None) -> None:
        now = time.monotonic() if now is None else now
        self._prune(now)
        self._spawns.append(now)

    def in_launch_storm(self, *, now: float | None = None) -> bool:
        now = time.monotonic() if now is None else now
        self._prune(now)
        return now - self.daemon_started_at < _WAKE_LAUNCH_UPTIME_WINDOW_SEC or len(self._spawns) >= 2


def _wake_submission_escalation_enabled() -> bool:
    """Whether verified-failed resume/context-restart wakes run the recovery ladder.

    Default ON.  Read at verdict time so an operator can disable the ladder
    without restarting the daemon while retaining the existing loud
    UNVERIFIED terminal outcome.
    """
    return os.environ.get(
        "PINKY_WAKE_SUBMISSION_ESCALATION", "1"
    ).strip().lower() not in ("0", "false", "no", "off")


def _adaptive_paste_enter_delay_ms(text: str) -> int:
    """Bounded Claude paste-to-Enter settle scaled to payload size."""
    scaled = _PASTE_ENTER_BASE_DELAY_MS + (
        len(text) // _PASTE_ENTER_DELAY_CHARS_PER_MS
    )
    return min(_PASTE_ENTER_MAX_DELAY_MS, scaled)

# Poll for a fresh transcript when the startup hook is lost. Transcripts
# can appear lazily after the first prompt, well after the first attempt.
_FIRST_BIND_RECOVERY_DELAY_SEC = 5.0
_FIRST_BIND_RECOVERY_CAP_SEC = 300.0

# #1148 — this per-session marker gates daemon-spawned headless sessions because
# the daemon environment never carries it. Pane-descendant processes inherit
# the marker; the session-lineage guard is the backstop for their binds.
_TMUX_TRANSCRIPT_BIND_MARKER_ENV = "PINKY_TMUX_TRANSCRIPT_BIND"
_TMUX_TRANSCRIPT_BIND_MARKER_VALUE = "1"

# Stable incident signature for api.log greps. Keep the prefix unchanged even
# if the structured fields below evolve.
_TRANSCRIPT_BIND_REJECTED_LOG_PREFIX = "TRANSCRIPT_BIND_REJECTED"


class _DeadRuntimeError(RuntimeError):
    """A failed delivery observed endpoint/session absence."""


class _AmbiguousSessionAbsenceError(RuntimeError):
    """The control could prove neither presence nor absence."""


class _ColdStartProbeError(RuntimeError):
    """Startup stopped before acquiring a pane."""


class _ColdStartProbeExhaustedError(_ColdStartProbeError):
    """The final pre-launch probe still could not prove absence."""


class _ContextLockDeferral(Exception):  # noqa: N818
    """Transient: context-lock file present at paste time.

    Murzik #522 round-1: ``_deliver_turn`` previously raised a bare
    ``RuntimeError`` here, which the worker's catch-all dropped (turn
    was consumed from the queue with ``get()`` BEFORE ``_deliver_turn``
    ran, so an exception lost the message). The fix: raise a typed
    exception that the worker recognises as "transient, keep the
    inflight turn, sleep + retry without re-fetching from the queue".
    """


class _SchedulerDeliveryCancelled(Exception):  # noqa: N818
    """A timed-out scheduler receipt cancelled this turn before paste."""


class _WakeSubmissionFallbackQueued(Exception):  # noqa: N818
    """The failed wake was replaced by a broker context-reload handoff."""


class _WakeSubmissionLateDetected(Exception):  # noqa: N818
    """A late original wake started, so remaining escalation was aborted."""


class _WakeSubmissionRecoveryScheduled(Exception):  # noqa: N818
    """The failed wake scheduled transport recovery; stop the old worker."""


@dataclass
class TmuxCommandResult:
    """Outcome of one ``tmux ...`` invocation."""

    returncode: int
    stdout: str
    stderr: str
    launch_env: tuple[CommandRunner, str, str] | None = field(default=None, repr=False, compare=False)
    paste_not_sent: bool = field(default=False, compare=False)

    @property
    def ok(self) -> bool:
        return self.returncode == 0


async def _cleanup_launch_env(receipt: tuple[CommandRunner, str, str] | None) -> None:
    """Finish exact-nonce cleanup before allowing cancellation to unwind."""
    if receipt is None:
        return
    runner, scope, nonce = receipt

    async def cleanup() -> None:
        if isinstance(runner, LocalCommandRunner):
            await asyncio.to_thread(tmux_launch_env.cancel_env, scope, nonce)
        else:
            result = await runner.run(
                ["python3", "-I", "-c", _LAUNCH_ENV_SOURCE],
                stdin_data=json.dumps({"action": "cancel", "scope": scope, "nonce": nonce}).encode(),
                timeout=tmux_launch_env.PUBLICATION_TIMEOUT + _NAMESPACE_SEED_TIMEOUT_SEC,
            )
            if not result.ok:
                raise RuntimeError("launch environment cleanup failed")

    task = asyncio.create_task(cleanup())
    cancelled = False
    while not task.done():
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError:
            cancelled = True
        except Exception:
            break
    try:
        task.result()
    except (Exception, asyncio.CancelledError):
        # Runner exceptions can contain command input; never interpolate them.
        _log("WARNING launch environment cleanup failed")
    if cancelled:
        raise asyncio.CancelledError


class _TmuxControl:
    """Thin async wrapper over the ``tmux`` CLI.

    All subprocess calls live here so they can be mocked in tests without
    touching the host's tmux. One instance per TmuxSession.

    Why a separate class instead of free functions: the session name +
    socket path are configuration state, not arguments callers should
    keep repeating. Encapsulating them here also gives tests a single
    monkeypatch target (``ts._tmux = MockTmuxControl()``).
    """

    def __init__(
        self,
        session_name: str,
        *,
        tmux_binary: str = "tmux",
        socket_name: str = "",
        socket_path: str = "",
        command_runner: CommandRunner | None = None,
        server_config: tmux_server_env.ServerConfig | None = None,
        cleanup_only: bool = False,
    ) -> None:
        self.session_name = session_name
        self.tmux_binary = tmux_binary
        # An explicit socket isolates Pinky's tmux sessions from the
        # operator's own. Empty = use tmux's default socket.
        self.socket_name = socket_name
        # Cleanup-debt replay pins the exact local server path with ``-S`` so
        # a daemon restart under a changed TMUX/TMUX_TMPDIR cannot silently
        # target a different server. Ordinary controls leave this empty.
        self.socket_path = socket_path
        self.server_config = server_config
        self.cleanup_only = cleanup_only
        # #149 phase-3 execution seam: who runs the tmux subprocess. Default
        # LocalCommandRunner reproduces the prior inline create_subprocess_exec
        # verbatim (daemon's own user). An isolation_mode='unix_user' tenant is
        # wired with a RunuserCommandRunner so its tmux server + REPL run under
        # the agent's own pinky-<agent> uid. See command_runner.py.
        self._runner: CommandRunner = command_runner or LocalCommandRunner()

    def set_command_runner(self, runner: CommandRunner) -> None:
        """Swap the execution seam. #638: the runner must be RE-SELECTED at
        every spawn (TmuxSession._spawn_tmux_repl), not fixed at construction —
        session objects survive isolation_mode changes (PUT /agents flips the
        registry row with no session teardown, and reconnect/restart reuse the
        SAME object), and a stale runner is a silent isolation bypass: a
        flipped-to-container agent would keep launching claude on the HOST
        through a construction-time LocalCommandRunner while every other
        container decision (provision, seeds, tailer path, hook env) reads the
        live row and pretends isolation is in force."""
        self._runner = runner

    def _base_cmd(self) -> list[str]:
        cmd = [self.tmux_binary]
        if self.socket_path:
            cmd.extend(["-S", self.socket_path])
        elif self.socket_name:
            cmd.extend(["-L", self.socket_name])
        if self.server_config is not None:
            cmd.extend(["-f", "/dev/null"])
        return cmd

    def client_env_options(self) -> dict:
        if self.server_config is not None and type(self._runner) is LocalCommandRunner:
            return {"env": dict(self.server_config.client_env)}
        return {}

    async def _run_raw(self, *args, timeout=5.0, stdin_data=None, max_output_bytes=None):
        options = self.client_env_options()
        if max_output_bytes is not None:
            options["max_output_bytes"] = max_output_bytes
        return await self._runner.run(self._base_cmd() + list(args), timeout=timeout,
                                      stdin_data=stdin_data, **options)

    async def _run(
        self,
        *args: str,
        timeout: float = 5.0,
        stdin_data: bytes | None = None,
    ) -> TmuxCommandResult:
        """Run ``tmux <args>`` and return its result.

        ``timeout`` defends against a hung tmux server. A timeout raises
        ``asyncio.TimeoutError``; the caller decides how to respond
        (typically: surface as a connect failure).
        """
        # Timeout layering note: this ``timeout`` is the per-tmux-command
        # ceiling (default 5s — generous for ``has-session`` / ``send-keys``
        # / ``kill-session`` which are local IPC and should return in <100ms).
        # The cold-start umbrella timeout (``_COLD_START_TIMEOUT_SEC`` = 60s)
        # bounds the whole ``_spawn_tmux_repl`` flow, which composes multiple
        # _run calls plus the new-session command (which spawns the REPL).
        # 5s here defends a hung tmux server; 60s up there defends a hung
        # REPL bootstrap (auth flow, CLAUDE.md load, etc.).
        # Delegate the actual exec to the injected CommandRunner. For local
        # agents this is LocalCommandRunner — identical to the prior inline
        # create_subprocess_exec. For unix_user tenants the runner wraps the
        # argv in ``runuser -u pinky-<agent> --`` so tmux runs under the
        # agent's uid. Timeout/kill semantics live in the runner; a timeout
        # still raises asyncio.TimeoutError for the caller to handle.
        result = await self._run_raw(
            *args,
            timeout=timeout,
            stdin_data=stdin_data,
        )
        return TmuxCommandResult(
            returncode=result.returncode,
            stdout=result.stdout.decode("utf-8", errors="replace"),
            stderr=result.stderr.decode("utf-8", errors="replace"),
        )

    async def has_session(self) -> bool:
        """Return presence, or False only after positively proving absence.

        ``tmux has-session`` uses a non-zero status both for an absent target
        and for transport/permission failures.  Collapsing those cases to
        False lets spawn callers overwrite state while the owned session may
        still be live.  Preserve that third, ambiguous state as an exception;
        callers that merely observe liveness already treat probe exceptions as
        diagnostic uncertainty.
        """
        result = await self._run("has-session", "-t", exact_session_target(self.session_name))
        if result.ok:
            return True
        if await self._session_absence_is_verified(result):
            return False
        raise _AmbiguousSessionAbsenceError(
            f"tmux has-session failed without verified absence: "
            f"rc={result.returncode} stdout={result.stdout.strip()!r} "
            f"stderr={result.stderr.strip()!r}"
        )

    def _local_socket_path(self) -> Path | None:
        """Return the socket path used by a locally executed tmux command.

        A missing socket proves local endpoint absence as observed, not that
        every runtime process has exited.  Wrapped runners may
        execute in another filesystem namespace, so their socket cannot be
        safely statted from the daemon process and deliberately returns
        ``None``.
        """
        if not isinstance(self._runner, LocalCommandRunner):
            return None
        if self.socket_path:
            return Path(self.socket_path)
        if self.server_config is not None:
            return Path(self.server_config.client_env.get("TMUX_TMPDIR", "/tmp")) / f"tmux-{os.getuid()}" / self.socket_name
        if not self.socket_name:
            inherited = os.environ.get("TMUX", "")
            inherited_parts = inherited.rsplit(",", 2)
            if len(inherited_parts) == 3 and inherited_parts[0]:
                return Path(inherited_parts[0])
        socket_dir = Path(os.environ.get("TMUX_TMPDIR") or "/tmp")
        return socket_dir / f"tmux-{os.getuid()}" / (self.socket_name or "default")

    def _server_socket_is_missing(self) -> bool:
        """Return True only when local socket absence is positively known."""
        socket_path = self._local_socket_path()
        if socket_path is None:
            return False
        try:
            os.lstat(socket_path)
        except FileNotFoundError:
            return True
        except OSError:
            # Permission, transport, and other stat errors are not absence.
            return False
        return False

    @staticmethod
    def _server_absence_is_reported(result: TmuxCommandResult) -> bool:
        """Recognize tmux's canonical no-server or missing-socket result."""
        return (
            result.returncode == 1
            and result.stdout == ""
            and re.fullmatch(
                r"no server running on \S+"
                r"|error connecting to \S+ \(No such file or directory\)",
                result.stderr.strip(),
            )
            is not None
        )

    async def _session_absence_is_verified(
        self,
        failed_result: TmuxCommandResult,
    ) -> bool:
        """Prove observed endpoint/session absence from the client or server state."""
        if self._server_absence_is_reported(failed_result):
            return True
        if self._server_socket_is_missing():
            return True
        listing = await self._run("list-sessions", "-F", "#{session_name}")
        if not listing.ok:
            return False
        session_names = listing.stdout.splitlines()
        # A live tmux server cannot successfully enumerate zero sessions.
        # Treat empty/malformed output conservatively instead of inventing
        # absence from an ambiguous result.
        if not session_names or any(not name for name in session_names):
            return False
        return self.session_name not in session_names

    async def new_session(
        self,
        *,
        cwd: str,
        command: str,
        env: dict[str, str] | None = None,
        inherit: str = "all",
        granted: tuple[str, ...] = (),
        codex_headers: bool = False,
        before_dispatch: Callable[[], None] | None = None,
        on_dispatch_result: Callable[[TmuxCommandResult], None] | None = None,
    ) -> TmuxCommandResult:
        """Spawn using isolated Python to consume private JSON before shell exec."""
        if self.cleanup_only:
            raise isolated_launch_env.LaunchEnvError("cleanup-only tmux control cannot launch")
        env = env or {}
        if self.server_config is not None and type(self._runner) is LocalCommandRunner:
            await self.server_config.verify(self, clean=inherit == "none", log=_log)
            # A retained server can have older base values than the client.
            # Match the captured HOME used for trust seeding on every launch.
            env = {**env, "HOME": self.server_config.client_env["HOME"],
                   "PATH": self.server_config.client_env["PATH"]}
        tmux_launch_env.validate_env(env)
        try:
            tmux_launch_env.validate_inherit(env, inherit)
        except PermissionError:
            names = sorted(isolated_launch_env.DAEMON_ONLY.intersection(env))
            _log("ERROR isolated launch daemon-only payload refused: " + json.dumps(names))
            raise isolated_launch_env.LaunchEnvError("daemon-only payload refused") from None
        policy_options = {"inherit": inherit, "granted": granted} if inherit == "none" else {}
        if codex_headers:
            policy_options["codex_headers"] = True
        scope = hashlib.sha256(json.dumps(
            [self._base_cmd(), self.session_name], separators=(",", ":"),
        ).encode()).hexdigest()
        nonce = secrets.token_hex(16)
        runner = self._runner
        has_values = codex_headers or inherit == "none" or any(v != "" for v in env.values())
        receipt = (runner, scope, nonce) if has_values else None
        deadline = time.time() + tmux_launch_env.PUBLICATION_TIMEOUT
        try:
            if isinstance(runner, LocalCommandRunner):
                staged = await asyncio.to_thread(
                    tmux_launch_env.stage_env, env, scope, nonce, deadline=deadline,
                    **policy_options,
                )
            else:
                result = await runner.run(
                    ["python3", "-I", "-c", _LAUNCH_ENV_SOURCE],
                    stdin_data=json.dumps({
                        "action": "stage", "env": env, "scope": scope,
                        "nonce": nonce, "deadline": deadline, **policy_options,
                    }).encode(),
                    timeout=_NAMESPACE_SEED_TIMEOUT_SEC,
                )
                if not result.ok:
                    raise RuntimeError("launch environment staging failed")
                try:
                    staged = json.loads(result.stdout)
                except (ValueError, UnicodeError):
                    raise RuntimeError("invalid launch environment staging response") from None
            if (staged is None) != (not has_values):
                raise RuntimeError("incomplete launch environment staging response")
            if staged is not None:
                if not isinstance(staged, dict) or set(staged) != {"path"}:
                    raise RuntimeError("invalid launch environment staging response")
                path = staged["path"]
                suffix = (".local", "state", "pinkybot", "tmux-launch-env", scope, f"env-{nonce}.json")
                if (
                    not isinstance(path, str) or "\x00" in path or "\n" in path or "\r" in path
                    or not Path(path).is_absolute() or ".." in Path(path).parts
                    or Path(path).parts[-len(suffix):] != suffix
                ):
                    raise RuntimeError("invalid launch environment staging response")
                python = sys.executable if isinstance(runner, LocalCommandRunner) else "python3"
                command = "exec " + shlex.join([
                    python, "-I", "-c", _LAUNCH_ENV_LOADER_SOURCE, path, nonce, command,
                ])
            args = ["new-session", "-d", "-s", self.session_name, "-c", cwd]
            for key, value in env.items():
                if value == "":
                    args.extend(["-e", f"{key}="])
            args.append(command)
            if self._runner is not runner:
                raise RuntimeError("launch execution namespace changed")
            # Keep the handoff synchronous with dispatch. Verification and
            # staging can suspend without ever sending new-session.
            if before_dispatch is not None:
                before_dispatch()
            result = await self._run(*args)
            # Publish the reply before nonce cleanup can re-raise cancellation.
            if on_dispatch_result is not None:
                on_dispatch_result(result)
            if result.ok:
                result.launch_env = receipt
            else:
                cleanup_receipt, receipt = receipt, None
                await _cleanup_launch_env(cleanup_receipt)
            return result
        except BaseException:
            await _cleanup_launch_env(receipt)
            raise

    async def kill_session(self) -> TmuxCommandResult:
        """Kill the tmux session. Idempotent — succeeds whether or not the
        session exists (callers shouldn't pre-check)."""
        result = await self._run("kill-session", "-t", exact_session_target(self.session_name))
        if result.ok:
            return result
        # Positive absence is tmux's exact canonical no-server result, a missing
        # local server socket, or an rc=0 session enumeration which omits the
        # owned target. Non-ok probes, ambiguous output, stat errors, and a
        # still-listed target all preserve the original failure so strict
        # replacement callers fail closed. Probe exceptions still propagate.
        if await self._session_absence_is_verified(result):
            return TmuxCommandResult(returncode=0, stdout="", stderr=result.stderr)
        return result

    async def rename_session(self, new_name: str) -> TmuxCommandResult:
        """Rename the owned session without retargeting this control object.

        #916 uses this as a freeze primitive: the daemon/supervisor continues to
        look for ``pinky-<agent>`` while the preserved OAuth pane lives under
        ``login-hold-<agent>``. Keeping ``self.session_name`` unchanged is
        therefore intentional.

        The renamed session is later addressed by exact name, so ``new_name``
        must pass the same allowlist as targets; anything else raises
        ``ValueError`` before tmux runs.
        """
        return await self._run(
            "rename-session",
            "-t",
            exact_session_target(self.session_name),
            "--",
            _addressable(new_name),
        )

    async def resize_window(
        self, *, cols: int, rows: int,
    ) -> TmuxCommandResult:
        """Resize the session's window to ``cols`` × ``rows`` characters.

        Used by the read-only pane viewer so the agent's tmux pane
        reflows to match the modal's xterm grid dimensions — without
        this the pane stays at tmux's detached default (80×24) and the
        captured snapshot looks like a postage stamp inside a larger
        modal.

        Dims are clamped defensively to ``[20, 500]`` cols and
        ``[10, 200]`` rows: tmux itself caps around 500×200, and
        anything below 20×10 is too small for Claude Code's TUI to
        render coherently. The session's pane (active by default in
        single-pane layouts) follows the window size automatically.
        """
        cols = max(20, min(500, int(cols)))
        rows = max(10, min(200, int(rows)))
        return await self._run(
            "resize-window",
            "-t", exact_pane_target(self.session_name),
            "-x", str(cols),
            "-y", str(rows),
        )

    async def send_keys(self, text: str, *, enter: bool = True) -> TmuxCommandResult:
        """Send ``text`` to the active pane of the session.

        ``enter=True`` (default) appends a literal carriage return after
        the text, equivalent to ``tmux send-keys ... Enter``. The REPL
        receives the keystrokes and (for claude) processes them as a
        prompt.

        ``text`` is passed as a single tmux argument after ``--``, so text
        starting with ``-`` is never parsed as tmux flags, and a trailing
        ``;`` is escaped so tmux does not split it off as a command
        separator; tmux interprets no further shell metacharacters.

        Use ``paste_text`` instead for prompts that need to survive the
        claude cold-start splash UI (issue #514) — bracketed-paste plus
        a short delay is more reliable than raw keystrokes during the
        splash-to-chat transition.
        """
        args = ["send-keys", "-t", exact_pane_target(self.session_name), "--", text_argument(text)]
        if enter:
            args.append("Enter")
        return await self._run(*args)

    async def send_literal(self, text: str) -> TmuxCommandResult:
        """Send ``text`` as LITERAL characters (``send-keys -l``).

        Unlike ``send_keys``, tmux performs no keyname interpretation —
        "Enter" types the five letters, "C-c" types three characters.
        Used by the typeable pane view, where the operator's typed text
        must never be accidentally promoted to a control key. ``--`` ends
        tmux's flag parsing, so text starting with ``-`` is typed too rather
        than read as flags (a later ``-t`` there would re-target the command),
        and ``text_argument`` keeps a trailing ``;`` from being split off as a
        command separator.
        """
        return await self._run(
            "send-keys",
            "-t",
            exact_pane_target(self.session_name),
            "-l",
            "--",
            text_argument(text),
        )

    async def paste_text(
        self,
        text: str,
        *,
        enter: bool = True,
        enter_delay_ms: int | None = None,
    ) -> TmuxCommandResult:
        """Deliver ``text`` to the pane via tmux paste-buffer with
        bracketed paste mode, then (optionally) send Enter after a
        short delay.

        Adopted from Pulse v2's session manager (issue #514). Bracketed
        paste sequences are buffered atomically by the terminal —
        claude receives the full payload as a single block rather than
        as a stream of keystrokes. The ``enter_delay_ms`` window gives
        claude's post-login splash UI time to dismiss itself (which it
        does on input focus) before the submit Enter arrives.

        Compared to raw ``send-keys text Enter``: the keystroke-based
        path delivers text and Enter back-to-back, and claude's splash
        absorbs the Enter during its rendering transition. The result
        is text buffered in claude's input area with no submission —
        a permanently wedged session.

        Args:
            text: Prompt payload. Fed to ``tmux load-buffer -`` over stdin,
                avoiding tmux's command-argument length ceiling.
            enter: If True (default), send a submit Enter after
                ``enter_delay_ms`` ms. If False, leaves the pasted text
                in the input buffer unsubmitted.
            enter_delay_ms: Sleep between paste and Enter. ``None`` (the
                default) selects a bounded adaptive Claude delay based on
                payload size. Codex supplies its separately validated
                4000 ms override.

        Returns the last tmux command's result (either the Enter send
        or the paste, depending on ``enter``). On any intermediate
        failure, returns that failure result immediately.
        """
        # Per-session buffer name so concurrent paste_text on different
        # sessions don't race on a shared buffer.
        buf_name = f"pinky-{self.session_name}"

        set_result = await self._run(
            "load-buffer",
            "-b",
            buf_name,
            "-",
            stdin_data=text.encode("utf-8"),
        )
        if not set_result.ok:
            return replace(set_result, paste_not_sent=True)

        # ``-p`` enables bracketed paste mode (atomic, single block).
        # ``-d`` deletes the buffer after paste (saves memory on long
        # prompts; the buffer name is reusable for the next call).
        paste_result = await self._run(
            "paste-buffer",
            "-b",
            buf_name,
            "-d",
            "-t",
            exact_pane_target(self.session_name),
            "-p",
        )
        # Only a definite target rejection proves no bytes reached the pane.
        # Losing the connection or failing Enter after a paste is ambiguous.
        if not paste_result.ok and (
            _is_dead_runtime_stderr(paste_result.stderr)
            or _TmuxControl._server_absence_is_reported(paste_result)
        ):
            return replace(paste_result, paste_not_sent=True)
        if not paste_result.ok or not enter:
            return paste_result

        if enter_delay_ms is None:
            enter_delay_ms = _adaptive_paste_enter_delay_ms(text)
        if enter_delay_ms > 0:
            await _async_sleep(enter_delay_ms / 1000.0)

        return await self._run("send-keys", "-t", exact_pane_target(self.session_name), "Enter")

    async def capture_pane(
        self,
        *,
        lines: int = 200,
        escapes: bool = False,
        join: bool = False,
        target_session: str = "",
    ) -> TmuxCommandResult:
        """Capture the last ``lines`` lines of the pane's visible content.

        Used by the response pipeline as a fallback when transcript-file
        tailing isn't available, and by the read-only pane-view SSE
        endpoint (with ``escapes=True``) to stream the live pane to
        xterm.js in the chat UI.

        ``escapes=True`` adds ``-e`` so tmux includes the ANSI colour
        and cursor escapes it stripped by default — needed for xterm
        to render the pane faithfully. Default ``False`` preserves the
        plain-text shape callers expect.

        ``join=True`` adds ``-J`` so tmux joins wrapped lines and preserves
        trailing spaces — needed by the auth-relay watcher (#205) to read a
        long OAuth URL back as one contiguous string rather than column-wrapped
        fragments. Default ``False`` keeps the per-line shape.
        """
        args = [
            "capture-pane",
            "-t", exact_pane_target(target_session or self.session_name),
            "-p",  # print to stdout instead of paste buffer
        ]
        if escapes:
            args.append("-e")  # include ANSI escape sequences
        if join:
            args.append("-J")  # join wrapped lines (de-wrap long URLs)
        args.extend(["-S", str(-abs(lines))])
        return await self._run(*args)


_TMUX_SPAWN_CLEANUP_DEBT_DIR = "tmux-spawn-cleanup-debt"
_TMUX_SPAWN_CLEANUP_DEBT_VERSION = 1


def production_tmux_control(
    session_name, *, command_runner=None, tmux_binary="tmux", socket_name=None,
    socket_path="", server_config=None, control_type=_TmuxControl, cleanup=False,
):
    """Create a managed control, or retain a recorded cleanup-only route."""
    if server_config is None:
        if cleanup:
            base = {name: value for name, value in os.environ.items()
                    if tmux_launch_env_loader.is_base_name(name) or name == "TMUX_TMPDIR"}
            server_config = tmux_server_env.ServerConfig(
                socket_name or "default", tmux_server_env.client_environment(base),
            )
        else:
            server_config = tmux_server_env.ServerConfig.capture(label=socket_name)
    return control_type(session_name, tmux_binary=tmux_binary,
                        socket_name=server_config.label, socket_path=socket_path,
                        command_runner=command_runner, server_config=server_config, cleanup_only=cleanup)


_LEGACY_TMUX_COMPLETE = "tmux_dedicated_server_migration_complete"
_LEGACY_TMUX_BLOCKED: set[str] = set()
_LEGACY_TMUX_BLOCK_ALL = True
_LEGACY_TMUX_REFUSAL = "legacy tmux cleanup has not completed; start the daemon once"


def require_legacy_tmux_reaped(agent_name, *, setting_provider=None, server_config=None):
    label = (server_config.label if isinstance(server_config, tmux_server_env.ServerConfig)
             else os.environ.get("PINKY_TMUX_SOCKET", "pinkybot") or "default")
    if label == "default":
        return
    if agent_name not in _LEGACY_TMUX_BLOCKED:
        if not _LEGACY_TMUX_BLOCK_ALL:
            return
        try:
            if setting_provider is not None and setting_provider(_LEGACY_TMUX_COMPLETE):
                return
        except Exception:
            # A settings failure can contain private values; refuse silently.
            pass
    raise isolated_launch_env.LaunchEnvError(_LEGACY_TMUX_REFUSAL)


async def reap_legacy_tmux_sessions(registry, *, log=_log):
    """One startup pass over exact registered names on the pinned old route."""
    global _LEGACY_TMUX_BLOCK_ALL
    _LEGACY_TMUX_BLOCK_ALL = True

    from types import SimpleNamespace

    from pinky_daemon.codex_app_server_tmux import CodexAppServerSupervisor
    from pinky_daemon.codex_tmux_session import CodexTmuxSession
    from pinky_daemon.tmux_dream_runner import TmuxDreamRunner

    config = tmux_server_env.ServerConfig.capture()
    if config.label == "default":
        # Compatibility authorizes only that route, not a later managed launch.
        return set()
    if registry.get_setting(_LEGACY_TMUX_COMPLETE):
        _LEGACY_TMUX_BLOCK_ALL = False
        _LEGACY_TMUX_BLOCKED.clear()
        return set()
    legacy = replace(config, label="default")
    agents = registry.list(include_retired=True)
    blocked = set()
    for agent in agents:
        identity = SimpleNamespace(agent_name=agent.name, _agent_name=agent.name)
        names = (
            TmuxSession._build_session_name(identity),
            CodexTmuxSession._build_session_name(identity),
            CodexAppServerSupervisor.session_name.fget(identity),
            TmuxDreamRunner.session_name.fget(identity),
        )
        for name in names:
            control = production_tmux_control(name, server_config=legacy, cleanup=True)
            try:
                if not await control.has_session():
                    continue
                failure = await _strict_owned_tmux_cleanup(
                    control, agent_name=agent.name, action="legacy tmux cleanup",
                )
                if failure is not None or await control.has_session():
                    blocked.add(agent.name)
            except asyncio.CancelledError:
                raise
            except Exception:
                blocked.add(agent.name)
        if agent.name in blocked:
            log("WARNING legacy tmux cleanup failed: " + agent.name)
    if not blocked:
        registry.set_setting(_LEGACY_TMUX_COMPLETE, "1")
    _LEGACY_TMUX_BLOCKED.clear()
    _LEGACY_TMUX_BLOCKED.update(blocked)
    _LEGACY_TMUX_BLOCK_ALL = False
    return blocked


def _tmux_spawn_cleanup_identity_key(
    *,
    agent_name: str,
    session_name: str,
) -> str:
    # One owned session name per agent. Keep the record location stable when
    # daemon environment or execution mode changes; the JSON retains the full
    # binary/socket/runner identity needed to reach the original child.
    raw = "\0".join((agent_name, session_name))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class _TmuxSpawnCleanupDebt:
    """Durable identity for an owned tmux child whose teardown is unresolved."""

    agent_name: str
    session_name: str
    socket_name: str
    socket_path: str
    tmux_binary: str
    runner: dict[str, object]
    site: str
    created_at: float

    def identity_key(self) -> str:
        return _tmux_spawn_cleanup_identity_key(
            agent_name=self.agent_name,
            session_name=self.session_name,
        )

    def to_json(self) -> str:
        return json.dumps(
            {
                "version": _TMUX_SPAWN_CLEANUP_DEBT_VERSION,
                "agent_name": self.agent_name,
                "session_name": self.session_name,
                "socket_name": self.socket_name,
                "socket_path": self.socket_path,
                "tmux_binary": self.tmux_binary,
                "runner": self.runner,
                "site": self.site,
                "created_at": self.created_at,
            },
            sort_keys=True,
            separators=(",", ":"),
        ) + "\n"

    @classmethod
    def from_path(cls, path: Path) -> _TmuxSpawnCleanupDebt:
        raw = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            raise ValueError("record root is not an object")
        if raw.get("version") != _TMUX_SPAWN_CLEANUP_DEBT_VERSION:
            raise ValueError(f"unsupported record version {raw.get('version')!r}")
        required_strings = (
            "agent_name",
            "session_name",
            "socket_name",
            "socket_path",
            "tmux_binary",
            "site",
        )
        if any(not isinstance(raw.get(key), str) for key in required_strings):
            raise ValueError("record identity fields must be strings")
        if not raw["agent_name"] or not raw["session_name"] or not raw["tmux_binary"]:
            raise ValueError("record identity fields must be non-empty")
        runner = raw.get("runner")
        if not isinstance(runner, dict) or not isinstance(runner.get("kind"), str):
            raise ValueError("record runner is invalid")
        try:
            created_at = float(raw["created_at"])
        except (KeyError, TypeError, ValueError) as exc:
            raise ValueError("record created_at is invalid") from exc
        record = cls(
            agent_name=raw["agent_name"],
            session_name=raw["session_name"],
            socket_name=raw["socket_name"],
            socket_path=raw["socket_path"],
            tmux_binary=raw["tmux_binary"],
            runner=runner,
            site=raw["site"],
            created_at=created_at,
        )
        if path.name != f"{record.identity_key()}.json":
            raise ValueError("record filename does not match owned identity")
        return record


def _tmux_cleanup_runner_spec(runner: CommandRunner) -> dict[str, object]:
    if isinstance(runner, ContainerCommandRunner):
        return {
            "kind": "container",
            "container": runner.container,
            "user": runner.user,
            "workdir": runner.workdir,
            "container_binary": runner.container_binary,
        }
    if isinstance(runner, RunuserCommandRunner):
        return {
            "kind": "runuser",
            "username": runner.username,
            "runuser_binary": runner.runuser_binary,
        }
    if isinstance(runner, LocalCommandRunner):
        return {"kind": "local"}
    raise TypeError(
        f"unsupported tmux cleanup runner {type(runner).__name__}; "
        "cannot durably retain its execution identity"
    )


def _tmux_cleanup_runner_from_spec(spec: dict[str, object]) -> CommandRunner:
    kind = spec.get("kind")
    if kind == "local":
        return LocalCommandRunner()
    if kind == "runuser":
        username = spec.get("username")
        binary = spec.get("runuser_binary")
        if not isinstance(username, str) or not username:
            raise ValueError("runuser cleanup record has no username")
        if not isinstance(binary, str) or not binary:
            raise ValueError("runuser cleanup record has no binary")
        return RunuserCommandRunner(username, runuser_binary=binary)
    if kind == "container":
        container = spec.get("container")
        binary = spec.get("container_binary")
        user = spec.get("user")
        workdir = spec.get("workdir")
        if not isinstance(container, str) or not container:
            raise ValueError("container cleanup record has no container")
        if not isinstance(binary, str) or not binary:
            raise ValueError("container cleanup record has no binary")
        if user is not None and not isinstance(user, str):
            raise ValueError("container cleanup record user is invalid")
        if workdir is not None and not isinstance(workdir, str):
            raise ValueError("container cleanup record workdir is invalid")
        return ContainerCommandRunner(
            container,
            user=user,
            workdir=workdir,
            container_binary=binary,
        )
    raise ValueError(f"unsupported cleanup runner kind {kind!r}")


def _tmux_spawn_cleanup_debt_dir(state_dir: Path) -> Path:
    return state_dir / _TMUX_SPAWN_CLEANUP_DEBT_DIR


def _fsync_directory(path: Path) -> None:
    flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0)
    fd = os.open(path, flags)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _persist_tmux_spawn_cleanup_debt(
    state_dir: Path,
    debt: _TmuxSpawnCleanupDebt,
) -> Path:
    """Atomically retain cleanup debt before bounded teardown starts."""
    debt_dir = _tmux_spawn_cleanup_debt_dir(state_dir)
    debt_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    try:
        debt_dir.chmod(0o700)
    except OSError:
        pass
    path = debt_dir / f"{debt.identity_key()}.json"
    tmp_path = debt_dir / f".{path.name}.{os.getpid()}.{time.time_ns()}.tmp"
    fd = os.open(tmp_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        payload = debt.to_json().encode("utf-8")
        offset = 0
        while offset < len(payload):
            offset += os.write(fd, payload[offset:])
        os.fsync(fd)
    finally:
        os.close(fd)
    try:
        try:
            # link() is the publish point: atomic and no-clobber, so two
            # concurrent rollback owners cannot overwrite each other's debt.
            os.link(tmp_path, path)
        except FileExistsError:
            existing = _TmuxSpawnCleanupDebt.from_path(path)
            if existing.identity_key() != debt.identity_key():
                raise RuntimeError("cleanup debt identity collision")
            if (
                existing.tmux_binary != debt.tmux_binary
                or existing.socket_name != debt.socket_name
                or existing.socket_path != debt.socket_path
                or existing.runner != debt.runner
            ):
                raise RuntimeError(
                    "cleanup debt already exists for this agent/session under "
                    "a different tmux execution identity"
                )
        _fsync_directory(debt_dir)
    finally:
        try:
            tmp_path.unlink()
        except FileNotFoundError:
            pass
    return path


def _clear_tmux_spawn_cleanup_debt(path: Path) -> None:
    try:
        path.unlink()
    except FileNotFoundError:
        return
    _fsync_directory(path.parent)


async def _strict_owned_tmux_cleanup(
    control: _TmuxControl,
    *,
    agent_name: str,
    action: str,
) -> str | None:
    """Prove teardown under per-command limits and one hard outer deadline."""

    async def _attempts() -> str | None:
        diagnostics: list[str] = []
        for attempt in range(1, _SPAWN_ROLLBACK_ATTEMPTS + 1):
            try:
                async with asyncio.timeout(_SPAWN_ROLLBACK_COMMAND_TIMEOUT_SEC):
                    kill_result = await control.kill_session()
            except Exception as exc:
                diagnostics.append(
                    f"attempt {attempt} kill raised {type(exc).__name__}"
                )
            else:
                if kill_result.ok:
                    _log(
                        f"tmux[{agent_name}]: {action} proved teardown on "
                        f"kill attempt {attempt}"
                    )
                    return None
                diagnostics.append(
                    f"attempt {attempt} kill returned rc={kill_result.returncode}"
                )

            try:
                async with asyncio.timeout(_SPAWN_ROLLBACK_COMMAND_TIMEOUT_SEC):
                    live = await control.has_session()
            except Exception as exc:
                diagnostics.append(
                    f"attempt {attempt} verify couldn't answer "
                    f"({type(exc).__name__})"
                )
            else:
                if not live:
                    _log(
                        f"tmux[{agent_name}]: {action} verified absence after "
                        f"failed kill attempt {attempt}"
                    )
                    return None
                diagnostics.append(f"attempt {attempt} verify found session live")

            if attempt < _SPAWN_ROLLBACK_ATTEMPTS:
                await _async_sleep(_SPAWN_ROLLBACK_RETRY_DELAY_SEC)

        message = (
            f"tmux[{agent_name}]: {action} could not prove teardown after "
            f"{_SPAWN_ROLLBACK_ATTEMPTS} attempts; owned session is possibly "
            f"live: {'; '.join(diagnostics)}"
        )
        _log(f"ERROR {message}")
        return message

    try:
        async with asyncio.timeout(_SPAWN_ROLLBACK_TIMEOUT_SEC):
            return await _attempts()
    except TimeoutError as exc:
        message = (
            f"tmux[{agent_name}]: {action} could not prove teardown within "
            f"{_SPAWN_ROLLBACK_TIMEOUT_SEC}s; owned session is possibly live "
            f"({type(exc).__name__})"
        )
        _log(f"ERROR {message}")
        return message


async def reconcile_tmux_spawn_cleanup_debts(
    state_dir: Path,
    *,
    _control_factory=None,
) -> tuple[int, int]:
    """Daemon-boot reaper for every durable, pre-registration tmux debt."""
    debt_dir = _tmux_spawn_cleanup_debt_dir(Path(state_dir))
    if not debt_dir.exists():
        return (0, 0)

    reaped = 0
    outstanding = 0
    for path in sorted(debt_dir.glob("*.json")):
        try:
            debt = _TmuxSpawnCleanupDebt.from_path(path)
            _log(
                f"ERROR tmux[{debt.agent_name}]: retained spawn cleanup debt "
                f"is outstanding at daemon boot ({path})"
            )
            control = (
                _control_factory(debt)
                if _control_factory is not None
                else production_tmux_control(
                    debt.session_name,
                    tmux_binary=debt.tmux_binary,
                    socket_name=debt.socket_name,
                    socket_path=debt.socket_path,
                    command_runner=_tmux_cleanup_runner_from_spec(debt.runner),
                    cleanup=True,
                )
            )
            failure = await _strict_owned_tmux_cleanup(
                control,
                agent_name=debt.agent_name,
                action="daemon-boot retained spawn cleanup",
            )
            if failure is not None:
                outstanding += 1
                continue
            _clear_tmux_spawn_cleanup_debt(path)
            reaped += 1
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            outstanding += 1
            _log(
                f"ERROR tmux spawn cleanup debt reconciliation failed for "
                f"{path}: {type(exc).__name__}: {exc}"
            )
    return (reaped, outstanding)


# ──────────────────────────────────────────────────────────────────────────
# Worker queue payload
# ──────────────────────────────────────────────────────────────────────────


def _snapshot_transcript_boundary(
    path: Path,
    *,
    expected_identity: tuple[int, int] | None = None,
    expected_offset: int | None = None,
    owned_predicate: Callable[[Path], bool] | None = None,
) -> tuple[tuple[int, int], int, int, bytes, int] | None:
    """Read one descriptor-bound EOF and its exact bounded suffix."""
    try:
        handle = open_owned_transcript(path, owned_predicate) if owned_predicate else path.open("rb")
        if handle is None:
            return None
        with handle:
            opened = os.fstat(handle.fileno())
            identity = (opened.st_dev, opened.st_ino)
            offset = opened.st_size
            if (
                (expected_identity is not None and identity != expected_identity)
                or (expected_offset is not None and offset != expected_offset)
            ):
                return None
            anchor_start = max(
                0, offset - _TRANSCRIPT_BOUNDARY_ANCHOR_BYTES
            )
            handle.seek(anchor_start)
            anchor = handle.read(offset - anchor_start)
            revalidated = os.fstat(handle.fileno())
    except (OSError, TypeError, ValueError):
        return None
    if (
        (revalidated.st_dev, revalidated.st_ino) != identity
        or revalidated.st_size != offset
        or len(anchor) != offset - anchor_start
    ):
        return None
    return (identity, offset, anchor_start, anchor, time.time_ns())


@dataclass(frozen=True)
class _TranscriptOccurrenceTicket:
    """Descriptor-validated pre-paste boundary plus its content epoch anchor.

    Iteration intentionally exposes the historical three-tuple interface used
    by focused tests; production reads the anchor fields explicitly.
    """

    path: Path | None
    identity: tuple[int, int] | None
    offset: int | None
    anchor_start: int | None = None
    anchor: bytes | None = None
    captured_at_ns: int | None = None

    def __iter__(
        self,
    ) -> Iterator[Path | tuple[int, int] | int | None]:
        yield self.path
        yield self.identity
        yield self.offset


_TranscriptSourceKey = tuple[int, int]
_FoldPairKey = tuple[_TranscriptSourceKey | None, str]
_TranscriptCandidateSource = tuple[
    _TranscriptSourceKey,
    int,
    bool,
    bool | None,
]


@dataclass
class _QueuedTurn:
    """Inbound message awaiting delivery to the claude REPL.

    Two flavors share this dataclass:

    - **External** (default): inbound user / broker messages. Counted as
      ``messages_sent``, logged to conversation_store, routed back via
      ``_response_callback`` with platform/chat_id/message_id.
    - **Internal** (``internal=True``): daemon-side prompts for lifecycle
      orientation — e.g. wake prompts at ``connect()``, pre-sleep save
      reminders at ``idle_sleep()``. Skip conversation_store appends and
      external-stats increments, do not route through response_callback,
      do not write to ``_inflight_metas``. Optional ``completion_event`` is
      set when the turn completes so callers can ``wait_for_completion``.
    """

    prompt: str
    platform: str = ""
    chat_id: str = ""
    message_id: str = ""
    queued_at: float = field(default_factory=time.time)
    # Internal-prompt flag set by ``_enqueue_internal_prompt``. See
    # ``_deliver_turn`` and ``_handle_turn_complete`` for the
    # conditional bypasses (no conversation_store append, no
    # response_callback, no ``_inflight_metas`` writes).
    internal: bool = False
    # Human-readable label for the internal-turn audit log
    # (``wake_prompt_sent``, ``idle_sleep_presave``, etc.). Ignored when
    # ``internal=False``.
    reason: str = ""
    # Optional event set by ``_handle_turn_complete`` when this turn
    # finishes — lets internal-prompt callers ``wait_for_completion`` so
    # they don't progress (e.g. disconnect) before the agent honors the
    # prompt. Ignored when ``None``.
    completion_event: asyncio.Event | None = None
    # #591 P1#2 (Murzik round-2): for wake prompts, the
    # ``on_wake_delivered`` callback must fire ONLY after delivery —
    # enqueue-time firing advances the cycle-gate
    # boundary even when the paste later fails (context-lock deferral
    # or REPL not-ready), eating the directive on the next RESUME.
    # #953 further requires an exact transcript turn-start receipt for
    # production wakes; tmux command success alone is insufficient. ``None`` for
    # non-wake turns and for any internal turn whose enqueuer doesn't
    # care about post-delivery hooks.
    on_delivered: object = None  # Callable() -> None — fires on delivery proof
    # #846 — replay-amplification guard. Incremented whenever inflight recovery
    # requeues this turn (watchdog restart, idle-phantom proof, or graceful
    # disconnect). Once it exceeds ``_inflight_replay_cap()`` recovery DROPS
    # the turn (fires its completion_event, logs loudly) instead of requeuing
    # it again, so a never-clearing wedge can't replay the same turn forever
    # and grow the deque unboundedly.
    replay_count: int = 0
    # Scheduler-only receipt. A serialized scheduler turn waits for the
    # pane to become explicitly idle before paste. True requires a matching
    # transcript user row, or queue enqueue followed by dequeue; successful
    # tmux keystrokes alone are not a receipt.
    scheduler_delivery: asyncio.Future[bool] | None = None
    # Exact-fire durable acceptance callback. It MUST run successfully before
    # ``scheduler_delivery`` resolves True; otherwise a process death can lose
    # the only positive evidence and replay work that already entered the pane.
    scheduler_accept: object = None  # Callable() -> bool
    scheduler_serialized: bool = False
    scheduler_busy_deliver_at: float | None = None
    scheduler_paste_held_logged_at: float | None = None
    scheduler_marked_at: float | None = None
    scheduler_redelivery_paste: _UnreceiptedSchedulerPaste | None = None
    pane_delivery_started: bool = False
    pane_queue_enqueued: bool = False
    transport_accepted: bool = False
    # Idempotency guard for routing metadata. Exact transcript acceptance can
    # race ahead of the tmux command coroutine's return; in that case the
    # transcript callback records metadata before a same-read Stop row fires.
    pane_delivery_recorded: bool = False
    # Occurrence ticket captured immediately before the physical pane paste.
    # The idle-phantom fallback uses the exact file identity + byte boundary
    # to prove that one complete user row belongs to this paste, rather than
    # accepting matching text retained from an older occurrence.
    transcript_path_at_paste: Path | None = None
    transcript_session_id_at_paste: str = ""
    transcript_file_identity_at_paste: tuple[int, int] | None = None
    transcript_offset_at_paste: int | None = None
    transcript_anchor_start_at_paste: int | None = None
    transcript_anchor_at_paste: bytes | None = None
    transcript_ticket_captured_at_ns: int | None = None
    # Bound warning deduplication to the turn's lifetime, including redelivery.
    transcript_ticket_warned_shapes: set[str] = field(default_factory=set)
    # Wake-only exact submission receipt (#953). True requires a matching
    # transcript user row or queue enqueue→dequeue; successful tmux paste/Enter
    # commands alone are deliberately insufficient. Kept separate from the
    # scheduler receipt because wake prompts remain ordinary worker-queued
    # internal turns rather than scheduler-serialized external turns.
    submission_receipt: asyncio.Future[bool] | None = None
    wake_submit_attempts: int = 0
    wake_submission_latency_ms: int = 0
    wake_terminal_reported: bool = False
    wake_owner_alerted: bool = False


@dataclass(frozen=True)
class _QueuedPromptEvidence:
    """One native queue occurrence plus optional cleanup ownership.

    ``retired`` is a tombstone, not permission to delete the occurrence. A
    contentless dequeue must consume the same FIFO slot Claude recorded at
    enqueue time even if a racing Stop has already retired that turn's meta.
    """

    content: str | None
    turn: _QueuedTurn | None
    occurrence_id: int
    retired: bool = False
    entry_offset: int | None = None
    source_identity: tuple[int, int] | None = None
    ticket_offset: int | None = None
    ticket_identity: tuple[int, int] | None = None


@dataclass(frozen=True)
class _QueuedCommandAttachmentEvidence:
    """One queued-command attachment awaiting its matching remove."""

    prompt: str
    occurrence_id: int | None
    entry_offset: int | None
    source_identity: tuple[int, int] | None


@dataclass(frozen=True)
class _RemovedPromptEvidence:
    """One matched native remove awaiting its queued-command attachment."""

    queued: _QueuedPromptEvidence
    entry_offset: int | None
    source_identity: tuple[int, int] | None


@dataclass(frozen=True)
class _DequeuedPromptEvidence:
    """Content proof carried from a native queue dequeue to its user row."""

    content: str | None
    accepted_at_dequeue: bool
    turn: _QueuedTurn | None
    retired: bool = False


@dataclass
class _WakeContextReloadGuard:
    """Short-lived fence joining one failed wake to its broker fallback."""

    original_turn: _QueuedTurn
    instruction: str
    original_seen: bool = False


_TRANSCRIPT_MATERIALIZE_PROMPT = (
    "[SYSTEM] Transport initialization probe. Reply with exactly: ready"
)


@dataclass
class _InflightMeta:
    """One in-flight turn's routing metadata + completion signal.

    Issue #560 / PR for concurrent dispatch. Appended to
    ``_inflight_metas`` by ``_deliver_turn`` after a successful paste;
    popped FIFO by ``_handle_turn_complete`` on each ``stop_hook_summary``.
    Multiple entries co-exist when steering messages are pasted back-to-
    back into a busy REPL — Claude Code's native queued-prompt feature
    handles the in-pane queue; this deque tracks OUR routing/completion
    state per pending turn.

    Replaces PR #496 round-2's single ``_inflight_meta`` dict, which was
    the chokepoint forcing strictly serial dispatch and made mid-turn
    steering impossible (the worker awaited ``_turn_done`` between
    dispatches to protect the dict from being clobbered).

    **Ordering** is preserved end-to-end: Claude Code processes pasted
    prompts sequentially (its native input queue is FIFO); the transcript
    tailer reads the JSONL file in line order; FIFO pop matches FIFO
    append. The single-meta-clobber bug (#496 Case 1) is defended by
    each turn carrying its OWN routing dict that lives in the deque
    entry — no shared mutable cell.
    """

    # Routing metadata: {"platform", "chat_id", "message_id"}. Empty
    # dict for internal turns (wake prompts, pre-sleep save reminders) —
    # they have no external recipient. Used by ``_handle_turn_complete``
    # to populate the ``TurnResponse`` it passes to ``_response_callback``.
    meta: dict
    # Per-turn completion event. Set by ``_handle_turn_complete`` when
    # THIS entry is popleft'd from the deque. Used by callers with
    # ``wait_for_completion=True`` (e.g. pre-sleep save) to block until
    # their specific turn finishes — NOT some later turn. Also set on
    # the watchdog timeout path for the HEAD only (tail entries get
    # requeued instead; their event fires when they're actually rerun).
    # None for fire-and-forget.
    completion_event: asyncio.Event | None
    # True for daemon-internal turns. ``_handle_turn_complete`` skips the
    # ``conversation_store.append`` + ``_response_callback`` calls when
    # this flag is set. The turn's response still flows through the
    # transcript JSONL (audit), just not into the chat-side surfaces.
    internal: bool
    # When the paste+Enter succeeded. Informational only — the watchdog
    # ages turns by deque-head transitions (``_head_started_at``), NOT
    # by ``dispatched_at``, so a queued turn gets its OWN fair timeout
    # window once it becomes the head (Murzik review on PR for #560).
    dispatched_at: float
    # Original ``_QueuedTurn`` carried so the watchdog can REQUEUE the
    # tail entries for replay after a stuck-head force_restart, instead
    # of silently dropping them. Murzik review on PR #561 found that
    # the initial deque shape only stored routing metadata; when A
    # wedged and the watchdog force-restarted, B/C (already dispatched
    # into CC's native queue but not yet run) were killed with the old
    # REPL and could not be replayed. The replay path uses ``turn`` to
    # push the original prompt + completion_event back to the front of
    # ``_message_queue`` so the new worker re-dispatches them after
    # the restart settles.
    turn: _QueuedTurn
    # Paste-time baselines for the watchdog's secondary stall verdict (#592).
    # The verdict compares the CURRENT transcript mtime against
    # ``max(transcript_mtime_at_paste, paste_succeeded_at) + _TRANSCRIPT_PASTE_SLACK``:
    # growth past that floor means the REPL was active on this turn, so a stale
    # live_status.last_updated (Stop hook missed advancing it) can be ignored and
    # the meta drained as phantom.
    #
    # ``paste_succeeded_at`` is a daemon-clock stamp taken right after paste
    # success; it is the authoritative floor. ``transcript_mtime_at_paste`` is the
    # file mtime sampled at the same moment, but the file write can LAG the tmux
    # paste (paste_text only waits on paste-buffer + 300 ms + Enter, not on Claude
    # writing the JSONL), so on its own it can be a stale PREVIOUS-turn mtime far in
    # the past — which would let a real hang-on-paste's echo clear the slack and
    # false-drain as idle (Murzik, #595 review). Taking the max anchors the floor to
    # this turn's paste time regardless of write lag. Both None ⇒ fall back to wedged.
    transcript_mtime_at_paste: float | None = None
    paste_succeeded_at: float | None = None
    # Direct idle-reconcile fallback ticket. ``transcript_offset_at_paste``
    # is the opened descriptor's size immediately before the pane paste. The
    # device/inode pair and exact EOF suffix bind a physical append epoch.
    # Identity/epoch loss may scan byte zero only to reserve FIFO rows; it
    # cannot prove acceptance by matching content alone.
    transcript_path_at_paste: Path | None = None
    transcript_file_identity_at_paste: tuple[int, int] | None = None
    transcript_offset_at_paste: int | None = None
    transcript_anchor_start_at_paste: int | None = None
    transcript_anchor_at_paste: bytes | None = None
    transcript_ticket_captured_at_ns: int | None = None
    transcript_owned_predicate: Callable[[Path], bool] | None = None
    # Non-zero only for turns delivered during the active post-fresh lineage.
    # A completion may end ``_fresh_context_respawn_grace_until`` only when
    # this epoch matches the session's active epoch.  This prevents an
    # autonomous/stale Stop hook (or any pre-fresh metadata) from reopening
    # ``--continue`` before the replacement turn completes.
    fresh_context_epoch: int = 0

    def __post_init__(self) -> None:
        """Give direct production-shaped fixtures the same boundary guard."""
        if (
            self.transcript_ticket_captured_at_ns is not None
            or self.transcript_path_at_paste is None
            or self.transcript_file_identity_at_paste is None
            or self.transcript_offset_at_paste is None
        ):
            return
        snapshot = _snapshot_transcript_boundary(
            self.transcript_path_at_paste,
            expected_identity=self.transcript_file_identity_at_paste,
            expected_offset=self.transcript_offset_at_paste,
            owned_predicate=self.transcript_owned_predicate,
        )
        if snapshot is None:
            return
        _identity, _offset, anchor_start, anchor, captured_at_ns = snapshot
        self.transcript_anchor_start_at_paste = anchor_start
        self.transcript_anchor_at_paste = anchor
        self.transcript_ticket_captured_at_ns = captured_at_ns


# ──────────────────────────────────────────────────────────────────────────
# TmuxSession
# ──────────────────────────────────────────────────────────────────────────


# Reconnect backoff schedule (seconds). Kept in step with StreamingSession's
# ``_RECONNECT_BACKOFF`` so api._heartbeat_resurrect can treat runtimes
# uniformly.
_RECONNECT_BACKOFF = (2, 8, 30)

# Cold-start timeout: how long we wait for the tmux ``new-session`` +
# ``claude`` REPL boot to complete before declaring the cold-start failed.
# Generous (60s) because tmux startup is cheap but the claude REPL may need
# to authenticate / fetch first turn / load CLAUDE.md.
_COLD_START_TIMEOUT_SEC = 60.0

# Spawn rollback is deliberately tighter than the normal tmux command bound.
# Local tmux IPC should complete in well under 100ms; two seconds per command
# still leaves ample headroom while ensuring cancellation cannot park forever
# behind cleanup. Two attempts let a transient permission/socket race clear,
# and the outer ceiling is the hard guarantee that preserving the original
# spawn exception remains bounded.
_SPAWN_ROLLBACK_ATTEMPTS = 2
_SPAWN_ROLLBACK_COMMAND_TIMEOUT_SEC = 2.0
_SPAWN_ROLLBACK_RETRY_DELAY_SEC = 0.05
_SPAWN_ROLLBACK_TIMEOUT_SEC = 9.0

# A detached tmux session can reap itself just after ``new-session`` reports
# success when the in-pane command exits immediately. Give that failure time
# to surface, then verify the session still exists before starting the tailer
# or declaring the transport connected (issue #513).
_POST_SPAWN_LIVENESS_DELAY_SEC = 0.15

# Per-turn timeout: how long ANY single in-flight turn can be at the
# HEAD of ``_inflight_metas`` without its ``stop_hook_summary`` landing
# before the watchdog considers it stuck and triggers ``force_restart``.
# Generous (10 min) to cover tool-use loops + slow models + cold-model
# dispatch. Anything longer is "stuck".
#
# Note (#560): pre-PR this was the worker's per-iteration ``_turn_done``
# wait timeout. With concurrent dispatch, the worker no longer awaits
# between turns — the watchdog ages turns by deque-HEAD transitions
# (``_head_started_at``) so each queued turn gets its own fair timeout
# window once it becomes the head (Murzik review).
_TURN_DONE_TIMEOUT_SEC = 600.0

# Watchdog poll cadence. 15s strikes a balance: tight enough that a
# stuck REPL gets force_restarted inside one cycle past
# ``_TURN_DONE_TIMEOUT_SEC``; loose enough that the loop is invisible
# in CPU profiles even with many active tmux sessions.
_WATCHDOG_TICK_SEC = 15.0

# #118 — idle-signal freshness floor. When trusting Claude Code's "idle"
# hook signal to reconcile a phantom inflight head, the idle must be
# at-or-after when the CURRENT head was pasted (``min(_head_started_at,
# head.dispatched_at)``). No fixed slack window: the Stop-hook idle stamp
# and the dispatch stamp share the daemon clock (no skew), so a stale idle
# left over from the previous turn is rejected outright — a genuine
# hang-on-paste is classified ``wedged``, not phantom-drained. (Replaces the
# unsafe ``_head_started_at - 5s`` window flagged in Murzik's round-2 review.)

# #592 — transcript-activity slack for the secondary stall-verdict check.
# After the idle-freshness floor check fails (Stop hook didn't advance
# live_status.last_updated for this turn), we fall back to transcript mtime:
# if the transcript grew more than this many seconds after the paste, the
# REPL was active on the turn and the meta is phantom. The slack prevents the
# paste echo itself (~0–1 s in the transcript) from triggering the check —
# we want evidence of a *response*, not just the pasted text landing.
_TRANSCRIPT_PASTE_SLACK = 5.0

# #692 — background-task activity window for the stall verdict. A turn parked
# on a long-running background task (a Dynamic Workflow, or an ``Agent`` /
# background tool call) emits nothing to the MAIN transcript — its subagents
# stream to their own transcripts under ``<session>/subagents`` and
# ``<session>/workflows``. ``_transcript_recently_grew`` only watches the main
# transcript, so such a turn looks "quiet" and the watchdog would force_restart
# it (killing the in-flight work) ~``_TURN_DONE_TIMEOUT_SEC`` in. We treat a
# subagent/workflow transcript written within this window as positive "still
# making progress" evidence → ``growing``, not ``wedged``. Tighter than the
# main-transcript window: a workflow making background progress writes a
# subagent transcript far more often than this, while a workflow that has been
# silent this long AND whose main REPL is quiet is genuinely stuck.
_BACKGROUND_TASK_ACTIVE_WINDOW_SEC = 180.0

# #731 — absolute ceiling for crediting an in-flight FOREGROUND tool call as
# liveness. A single long blocking foreground tool call (e.g. a deliberate
# ``gh run watch`` up to ~10 min, or a slow build) writes nothing to the main
# transcript and — unlike a Workflow/Agent — spawns no subagent dir, so it
# looks identical to a wedge to the stall verdict. The PreToolUse/PostToolUse
# hooks (task #93) tell us a tool is genuinely in flight, and we extend the
# wedge window while one is. The ceiling bounds that trust: a tool "in flight"
# longer than this is treated as a lost finish-POST or a genuinely hung child
# and is NOT credited (and is pruned), so a real stuck REPL still recovers —
# just later. 30 min is generous headroom over the ~10 min worst-case legit
# foreground wait while keeping the worst-case false-negative (delayed wedge
# recovery) bounded.
_FOREGROUND_TOOL_ACTIVE_CEILING_SEC = 1800.0

# #832 — pane-content liveness for the inflight stall verdict. A long pure-
# reasoning / slow-generation turn (common at ultracode/xhigh effort) writes
# NOTHING to the JSONL transcript and has no foreground tool or background task
# in flight, so the stall verdict reaches "wedged" even though the REPL is alive
# — the Claude Code TUI's spinner / token counter / elapsed timer is still
# animating. The inflight watchdog samples the pane twice ~_PANE_LIVENESS_SAMPLE_
# GAP_SEC apart; a CHANGED pane is positive liveness (extend the window), a frozen
# pane is a genuine wedge (force_restart). The gap is wider than the TUI's ~1s
# redraw tick so a single tick is always observable; capturing the last N lines is
# enough — the status/spinner line renders at the bottom.
_PANE_LIVENESS_CAPTURE_LINES = 40
_PANE_LIVENESS_SAMPLE_GAP_SEC = 1.5


def _watchdog_frozen_liveness_trigger_enabled() -> bool:
    """Whether frozen live-status vetoes may escalate to recovery (#984).

    Default ON.  Read per watchdog tick so operators can disable both the
    never-started signature and the general stale-veto age cap without a
    daemon restart.
    """
    return os.environ.get(
        "PINKY_WATCHDOG_FROZEN_LIVENESS_TRIGGER", "1"
    ).strip().lower() not in ("0", "false", "no", "off")


def _watchdog_seconds_env(name: str, default: float) -> float:
    """Read a non-negative watchdog duration, falling back safely."""
    raw = os.environ.get(name, "").strip()
    try:
        value = float(raw) if raw else default
    except (TypeError, ValueError):
        value = default
    return max(0.0, value)


def _watchdog_never_started_grace_sec() -> float:
    """Grace before a frozen at-or-before-launch status becomes actionable."""
    return _watchdog_seconds_env(
        "PINKY_WATCHDOG_NEVER_STARTED_GRACE_SEC", 300.0
    )


def _watchdog_stale_veto_cap_sec() -> float:
    """Maximum continuous age of one frozen stale-veto timestamp."""
    return _watchdog_seconds_env("PINKY_WATCHDOG_STALE_VETO_CAP_SEC", 1800.0)


def _watchdog_frozen_restart_interval_sec() -> float:
    """Minimum spacing between frozen-liveness restart attempts per session."""
    return _watchdog_seconds_env(
        "PINKY_WATCHDOG_FROZEN_RESTART_INTERVAL_SEC", 600.0
    )


def _pane_liveness_enabled() -> bool:
    """Whether the inflight watchdog credits an animating tmux pane as liveness
    (#832). Default ON; ``PINKY_WATCHDOG_PANE_LIVENESS=0`` is the kill switch
    (falls back to the pre-#832 transcript/tool-only verdict). Read per call so
    it can be flipped without a daemon restart."""
    return os.environ.get("PINKY_WATCHDOG_PANE_LIVENESS", "1").strip().lower() not in (
        "0", "false", "no", "off",
    )


def _inflight_hard_ceiling_sec() -> float:
    """Absolute upper bound on an inflight head's age (#832). Pane-liveness can
    extend a long turn for as long as the TUI keeps animating; this ceiling
    guarantees an animating-but-genuinely-stuck REPL (e.g. a live render loop over
    a deadlocked agent loop) is still force_restarted. Env-overridable
    (``PINKY_INFLIGHT_HARD_CEILING_SEC``); generous so a legitimately deep
    ultracode turn is never cut off mid-flight. Never below the base timeout."""
    raw = os.environ.get("PINKY_INFLIGHT_HARD_CEILING_SEC", "").strip()
    try:
        val = float(raw) if raw else 3600.0
    except (TypeError, ValueError):
        val = 3600.0
    return max(val, _TURN_DONE_TIMEOUT_SEC)


# #846 — replay-amplification defense for the inflight watchdog. Each
# force_restart requeues the stuck head's tail (and any in-hand) turn for
# replay; codex resume then replays rollout history. If the underlying wedge
# never clears, the same turns get replayed every ``_TURN_DONE_TIMEOUT_SEC``
# and the deque GROWS unboundedly (the #846 murzik loop: 3→6→7). These caps
# bound the blast radius so a stuck agent degrades instead of amplifying.
def _inflight_replay_cap() -> int:
    """Max times a single turn may be requeued for replay before it is DROPPED
    (with a loud log) instead of replayed again (#846). Default 3;
    ``PINKY_INFLIGHT_REPLAY_CAP=0`` disables the cap (revert to unbounded
    replay without a deploy). Read per call so ops can flip it live."""
    raw = os.environ.get("PINKY_INFLIGHT_REPLAY_CAP", "").strip()
    try:
        val = int(raw) if raw else 3
    except (TypeError, ValueError):
        val = 3
    return max(0, val)


def _inflight_replay_tail_cap() -> int:
    """Max number of TAIL entries requeued for replay in a single force_restart
    (#846). Bounds a pathological deque (amplified across prior cycles) from
    all being replayed at once. Default 20; ``PINKY_INFLIGHT_REPLAY_TAIL_CAP=0``
    disables the cap. Read per call so ops can flip it live."""
    raw = os.environ.get("PINKY_INFLIGHT_REPLAY_TAIL_CAP", "").strip()
    try:
        val = int(raw) if raw else 20
    except (TypeError, ValueError):
        val = 20
    return max(0, val)


# A watchdog reconciliation runs on the daemon event loop, so transcript
# evidence must have a fixed synchronous I/O ceiling. The bound is cumulative
# per opened physical file, not per candidate/path alias.
_PHANTOM_TRANSCRIPT_SCAN_BYTES = 4 * 1024 * 1024
_FOLD_HISTORY_WARMUP_BYTES = 2 * 1024 * 1024

# Live attachment/remove pairing may span many minutes, so it is occurrence-
# bounded rather than time-windowed. Each side owns both caps independently;
# oldest eviction is fail-closed and logged with enough detail to diagnose a
# later replay whose certification evidence was starved.
_FOLD_PAIR_MAX_OCCURRENCES = 1024
_FOLD_PAIR_MAX_PROMPT_BYTES = 4 * 1024 * 1024

# Exact bytes immediately below the pre-paste EOF distinguish a stable append
# epoch from copy-truncate/regrow on the same inode. The anchor is deliberately
# small because it is captured on every pane delivery.
_TRANSCRIPT_BOUNDARY_ANCHOR_BYTES = 4096


# Issue #570 — wake-prompt readiness-gate timeout. ``_deliver_turn`` awaits
# ``_session_ready_event`` for turns with ``internal=True and
# reason.startswith("wake_")`` so the wake prompt's paste doesn't land while
# Claude Code is still in its splash/MCP-bootstrap phase (where bracketed-paste
# + 300ms-Enter is consumed by transition state instead of submitting the
# turn). The event opens when ``set_transcript_path`` is called by the
# SessionStart hook. 30s is generous — the worst observed claude boot on the
# prod Mac Mini takes ~5-15s loading shared-MCP + per-agent MCP servers; the
# timeout exists as a safety fallback (not a target). On timeout we proceed
# with the paste anyway (legacy behavior), so a regressed hook degrades to
# the pre-#570 race rather than hanging the session. Gate lives at delivery
# time (not enqueue time) so the wake turn stays at the queue HEAD and
# external sends arriving during the wait queue BEHIND it — preserves FIFO
# across the bootstrap window (Murzik #571 review catch).
_SESSION_READY_GATE_TIMEOUT_SEC = 30.0

# Auth-relay (#205): after spawn, watch the pane for the claude OAuth login
# wall for this long, polling at this interval. The wall (if any) appears
# within seconds of launch; if it never shows the session authed normally and
# the watcher exits. Read-only capture_pane — no turn is pasted, so the
# inflight watchdog never ages the session out from under the watcher.
_AUTH_WALL_DETECT_WINDOW_SEC = 90.0
_AUTH_WALL_POLL_SEC = 2.5
# Pause after injecting the code before re-reading the pane, to let claude
# complete the login handshake and clear the wall.
_AUTH_LOGIN_SETTLE_SEC = 2.5

# Issue #151 — native ultracode activation settle. After typing the interactive
# ``/effort ultracode`` into a freshly-ready REPL (see ``_deliver_turn``), pause
# briefly so the CLI processes the slash command before the wake prompt's
# bracketed-paste lands. The command is client-side + instant (no model turn),
# so a short settle is sufficient; it is NOT a correctness gate, just ordering
# slack between two send paths into the same pane.
_NATIVE_ULTRACODE_SETTLE_SEC = 0.4

# Live REPL control commands (/effort, /model — issue: model/effort selector).
# Settle after typing a slash command so the CLI processes it (and renders a
# confirmation dialog, if any) before the pane is inspected or reused.
_REPL_COMMAND_SETTLE_SEC = 0.8
# Case-insensitive substrings that identify the mid-session /effort
# confirmation dialog ("Change effort level?" — the prompt-cache re-read
# warning) in a pane capture. Deliberately narrow: the idle input line also
# renders selector-ish glyphs, so generic markers would false-positive.
_EFFORT_DIALOG_NEEDLES = ("change effort", "effort level?")
# Same idea for a mid-session /model switch dialog, plus failure needles the
# CLI prints for an unknown model id.
_MODEL_DIALOG_NEEDLES = ("change model", "switch model?")
_MODEL_ERROR_NEEDLES = ("unknown model", "invalid model", "not a valid model")


# Auth names shared by host Claude sessions and dreams are builder-owned;
# configured values (including empty strings) remain in the private payload.
_CLAUDE_AUTH_ENV_NAMES = frozenset("""
ANTHROPIC_API_KEY ANTHROPIC_AUTH_TOKEN ANTHROPIC_BASE_URL ANTHROPIC_CUSTOM_HEADERS
CLAUDE_CONFIG_DIR CLAUDE_CODE_OAUTH_TOKEN CLAUDE_CODE_OAUTH_REFRESH_TOKEN
CLAUDE_CODE_OAUTH_SCOPES
CLAUDE_CODE_SKIP_BEDROCK_AUTH CLAUDE_CODE_SKIP_VERTEX_AUTH CLAUDE_CODE_SKIP_FOUNDRY_AUTH
CLAUDE_CODE_SKIP_MANTLE_AUTH CLAUDE_CODE_SKIP_ANTHROPIC_AWS_AUTH
CLAUDE_CODE_PROVIDER_MANAGED_BY_HOST ANTHROPIC_BEDROCK_BASE_URL
ANTHROPIC_BEDROCK_MANTLE_BASE_URL ANTHROPIC_FOUNDRY_API_KEY ANTHROPIC_FOUNDRY_AUTH_TOKEN
ANTHROPIC_FOUNDRY_BASE_URL ANTHROPIC_FOUNDRY_RESOURCE ANTHROPIC_VERTEX_BASE_URL
ANTHROPIC_VERTEX_PROJECT_ID ANTHROPIC_AWS_API_KEY ANTHROPIC_AWS_BASE_URL
ANTHROPIC_AWS_WORKSPACE_ID ANTHROPIC_FEDERATION_RULE_ID ANTHROPIC_ORGANIZATION_ID
ANTHROPIC_WORKSPACE_ID ANTHROPIC_PROFILE AWS_ACCESS_KEY_ID AWS_SECRET_ACCESS_KEY
AWS_SESSION_TOKEN AWS_BEARER_TOKEN_BEDROCK AWS_PROFILE AWS_REGION AWS_DEFAULT_REGION
AWS_SHARED_CREDENTIALS_FILE AWS_CONFIG_FILE GOOGLE_APPLICATION_CREDENTIALS
GCLOUD_PROJECT GOOGLE_CLOUD_PROJECT CLOUD_ML_REGION
""".split()).union(claude_session_env.PROVIDER_SWITCHES)
# Every key whose presence or value is decided by the explicit Claude builder,
# including auth helpers and the retired autocompact override.
_CLAUDE_BUILDER_ENV_NAMES = _CLAUDE_AUTH_ENV_NAMES | claude_session_env.NAMES | frozenset({
    "CLAUDE_CODE_ENABLE_PROMPT_SUGGESTION",
    "CLAUDE_CODE_AUTO_COMPACT_WINDOW", "PINKY_AGENT_NAME", "PINKY_AGENT_KEY",
    "PINKY_DAEMON_URL", "PINKY_CONTAINER_DAEMON_URL", "PINKY_EXPECTED_EFFORT",
    "PINKY_STRICT_EFFORT", "PINKY_TOOL_POLICY", "PINKY_SESSION_SECRET",
    "PINKYBOT_FERRY_SHARED_SECRET", "PINKYBOT_FERRY_PEER_SECRETS",
    "PINKYBOT_FERRY_RELAY_TOKEN", "PINKYBOT_FERRY_RELAY_KEY_FILE",
    _TMUX_TRANSCRIPT_BIND_MARKER_ENV,
})
_CLAUDE_PANE_ENV_NAMES = frozenset({"PATH", "HOME", "USER", "LOGNAME", "SHELL", "TERM", "LANG"})


def _claude_host_payload(explicit: dict[str, str]) -> dict[str, str]:
    """Overlay daemon configuration while retaining pane shell/terminal state."""
    ambient = tmux_launch_env.ambient_env(os.environ.items(), _log)
    resolved = _claude_daemon_controls(ambient)
    resolved.update(launch_env_authority.filter_env(explicit))
    inherited = launch_env_authority.filter_env(ambient, _CLAUDE_BUILDER_ENV_NAMES)
    inherited = {
        name: value for name, value in inherited.items()
        if name not in _CLAUDE_PANE_ENV_NAMES and not name.startswith(("LC_", "TMUX"))
    }
    return {**inherited, **resolved}


def _claude_daemon_controls(ambient: dict[str, str]) -> dict[str, str]:
    """A daemon-held route/policy is an explicit input, never server inheritance."""
    return {
        name: ambient[name] for name in ("PINKY_DAEMON_URL", "PINKY_TOOL_POLICY")
        if name in ambient
    }


def _claude_forward_oauth_enabled() -> bool:
    return os.environ.get("PINKY_FORWARD_OAUTH_TOKEN", "0").strip().lower() in (
        "1", "true", "yes", "on",
    )


def _claude_host_auth_env(
    *, provider_url: str = "", provider_key: str = "", forward_oauth: bool | None = None,
) -> dict[str, str]:
    """Resolve auth without overriding subscription intent or provider authority."""
    env = tmux_launch_env.ambient_env(
        ((name, value) for name, value in os.environ.items() if name in _CLAUDE_AUTH_ENV_NAMES),
        _log,
    )
    if forward_oauth is None:
        forward_oauth = _claude_forward_oauth_enabled()
    custom_provider = claude_session_env.uses_custom_provider(env, provider_url, provider_key)
    if forward_oauth and not custom_provider:
        # Static subscription intent must not silently select API billing.
        env.pop("ANTHROPIC_API_KEY", None)
        env.pop("ANTHROPIC_AUTH_TOKEN", None)
    else:
        # Never send a first-party subscription token to a custom endpoint.
        env.pop("CLAUDE_CODE_OAUTH_TOKEN", None)
    return env


def _claude_host_command(command: str, env: dict[str, str]) -> str:
    """Remove unowned server authority without placing values in argv."""
    absent = launch_env_authority.absent_names(env, _CLAUDE_BUILDER_ENV_NAMES)
    unset = [arg for name in sorted(absent) for arg in ("-u", name)]
    return shlex.join(["/usr/bin/env", *unset, "/bin/sh", "-c", command])


@dataclass
class _UnreceiptedSchedulerPaste:
    entry: _InflightMeta
    popped_at: float
    qualifying_ticks: int = 0


class TmuxSession(TransportReplacementMixin):
    """Agent session backed by an interactive ``claude`` REPL in tmux.

    Implements the ``Transport`` protocol (see ``transport.py``). Drop-in
    replacement for ``StreamingSession`` and ``CodexSession`` from the
    broker / api / scheduler's perspective.

    See module docstring for architecture overview and out-of-scope items
    (the response capture pipeline is the principal remaining gap).
    """

    # ``send`` only appends a turn to the in-memory ``_message_queue``; a
    # worker later pastes it into an EXTERNAL tmux pane. A dead / mid-turn /
    # restarted or stale-CONNECTED pane silently drops the paste and the queue
    # is lost on teardown, so a successful inject is NOT a positive handoff.
    # The transport therefore never confirms consumption; agent delivery is
    # nevertheless live-only with no durable inbox fallback. Inherited by
    # CodexTmuxSession. See
    # MessageBroker.injection_confirms_consumption.
    injection_confirms_consumption: bool = False
    _settle_unreceipted_scheduler_pastes_enabled = True
    _trace_transport_kind = "tmux_claude"
    _scrub_codex_headers = False

    def __init__(
        self,
        config: StreamingSessionConfig,
        *,
        response_callback=None,
        conversation_store=None,
        cost_callback=None,
        stream_event_callback=None,
        analytics_store=None,
        registry=None,
        tmux_control: _TmuxControl | None = None,
        prepare_spawn_callback=None,
    ) -> None:
        self._config = config
        self._wake_context_delivery = WakeContextDelivery()
        self._scheduler_paste_session_id = uuid.uuid4().hex
        self._wake_launch_history = config.wake_launch_history
        self._wake_owner_alerted = False
        self._response_callback = response_callback
        self._cost_callback = cost_callback
        self._conversation_store = conversation_store
        self._stream_event_callback = stream_event_callback
        self._analytics_store = analytics_store
        self._registry = registry
        self._prepare_spawn_callback = prepare_spawn_callback

        self.agent_name = config.agent_name

        # State machine — full matrix, mirrors StreamingSession post-PR6.
        self._state_machine = StateMachine(f"{self.agent_name}-tmux")

        # Resume handle for tmux is the session name itself. Pinning by
        # name preserves cwd → ``claude --continue`` resumes via that cwd's
        # most-recent transcript automatically.
        self._session_name = self._build_session_name()
        self._preserve_tmux_on_startup_cleanup = False

        # Tmux subprocess control. Injectable for tests (mock the whole
        # ``_TmuxControl`` rather than monkeypatching subprocess primitives).
        # For an isolation_mode="container" agent (runtime gate ON), the tmux
        # server + REPL run INSIDE its container via a ContainerCommandRunner;
        # Local clients use a constructed environment on the managed server.
        self._tmux = tmux_control or production_tmux_control(
            self._session_name, command_runner=self._select_command_runner()
        )

        # Worker queue + task.
        self._message_queue: asyncio.Queue[_QueuedTurn] = asyncio.Queue()
        self._worker_task: asyncio.Task | None = None
        # Scheduler turns use separate delivery tasks so their conservative
        # idle wait can never occupy the ordinary worker's head-of-line.
        self._scheduler_delivery_tasks: set[asyncio.Task] = set()
        self._scheduler_delivery_lock = asyncio.Lock()
        # Turns remain here after paste until their exact transcript receipt
        # resolves. Raw queue-operation dequeue rows carry no content, so the
        # companion deques preserve enqueue content ordering across all pane
        # turns. Exact-content tickets survive a racing Stop that retires the local
        # turn object before Claude emits its dequeue row (#1098).
        self._scheduler_pending_turns: list[_QueuedTurn] = []
        # Transcript order owns these receipts. A fold can join the running
        # turn even when its own routing entry is further back in the FIFO.
        self._scheduler_turn_ends: list[Callable[[], bool]] = []
        self._scheduler_turn_id: str | None = None
        self._scheduler_stop_id: str | None = None
        self._unreceipted_scheduler_pastes: list[_UnreceiptedSchedulerPaste] = []
        self._pane_queue_operations: deque[_QueuedPromptEvidence] = deque()
        self._pane_dequeued_turns: deque[_DequeuedPromptEvidence] = deque()
        self._pane_fold_attachments: deque[_QueuedCommandAttachmentEvidence] = deque()
        self._pane_fold_removes: deque[_RemovedPromptEvidence] = deque()
        self._pane_fold_attachment_bytes = 0
        self._pane_fold_remove_bytes = 0
        self._pane_fold_next_occurrence_id = 0
        self._pane_fold_ambiguous_keys: set[_FoldPairKey] = set()
        self._pane_fold_ambiguous_bytes = 0
        self._pane_fold_certification_disabled = False
        self._fold_history = FoldHistoryIndex(anchor_bytes=_TRANSCRIPT_BOUNDARY_ANCHOR_BYTES)
        self._fold_history_bound_path: Path | None = None
        # Dashboard terminal requests start immediately and may arrive out of
        # order. Serialize pane input and remember each client's acknowledged
        # sequence so cumulative retries never duplicate text or Enter.
        self._pane_input_lock = asyncio.Lock()
        self._pane_input_acked: OrderedDict[str, int] = OrderedDict()
        # Background watchdog that ages the deque head against
        # ``_TURN_DONE_TIMEOUT_SEC`` and triggers ``force_restart`` when
        # a stop hook fails to land. Issue #560 replaces the per-iter
        # worker timeout with a separate task so concurrent dispatch
        # isn't blocked behind a per-turn wait. Started/cancelled
        # alongside ``_worker_task``.
        self._watchdog_task: asyncio.Task | None = None
        # Auth-relay watcher (#205): flag-gated background task that detects the
        # claude OAuth login wall and relays it to the owner. Started at the end
        # of ``_spawn_tmux_repl``, cancelled in ``disconnect``.
        self._auth_watcher_task: asyncio.Task | None = None
        self._processing = False

        # Operational stats. Shape matches StreamingSession.stats for the
        # keys callers actually read (broker, api, watchdog); cost_usd is
        # absent because subscription billing isn't per-turn metered.
        self._stats = {
            "turns": 0,
            "messages_sent": 0,
            "errors": 0,
            "reconnects": 0,
            "auto_restarts": 0,
            "transcript_bind_rejections": 0,
            "pane_entries_popped_unaccepted": 0,
        }
        self.usage = SessionUsage()

        # Context-budget watchdog state (task #95). The nudge latch
        # prevents firing ``restart_nudge`` SSE events on every turn
        # once we're above the agent's ``restart_threshold_pct`` — it
        # re-arms only after context drops below the threshold (e.g.
        # post-/compact). Per-turn token accumulation lives in
        # ``self.usage`` (a SessionUsage dataclass).
        self._restart_nudge_fired = False

        # Soft context-watermark latch (#614). Distinct from
        # ``_restart_nudge_fired`` (which gates the SSE-to-UI restart_nudge
        # at the hard threshold): this gates the one-shot in-REPL nudge
        # injected when usage first crosses the agent's *soft* threshold.
        # Re-arms when usage drops back below the soft line (e.g. after a
        # context_restart), so it can fire once per window.
        self._soft_nudge_fired = False

        # Mid-turn context gauge. The tailer surfaces every assistant
        # entry's usage block as it lands (``on_usage`` hook), not just
        # at turn end; ``_on_transcript_usage`` folds it into
        # ``usage.last_usage`` and schedules a coalesced
        # ``context_usage`` emit. Single-flight task ref so a burst of
        # entries in one read chunk produces one SSE, not N.
        self._ctx_usage_emit_task: asyncio.Task | None = None

        # Effort knob. The stashed override feeds ``--effort`` on the next
        # relaunch (see ``_build_claude_cmd``); ``apply_effort_live`` also
        # tries to push it into the RUNNING REPL by typing the interactive
        # ``/effort`` command when the pane is idle.
        self._effort_override: str | None = None
        # Serializes typed REPL control commands (/effort, /model) against
        # turn-prompt pastes — two send paths into the same pane. Held by
        # ``_type_repl_command`` and by ``_deliver_turn`` around its sends.
        self._repl_control_lock = asyncio.Lock()
        # Effort level (CLI vocabulary) waiting to be typed into the REPL
        # once the current work drains — armed by ``apply_effort_live`` when
        # the pane is busy, consumed by ``_handle_turn_complete`` at idle.
        self._pending_live_effort: str | None = None
        # Actual runtime effort as last reported by hooks ($CLAUDE_EFFORT
        # piggybacked on the PreToolUse tool-use POST, or a drift report).
        # Empty until the first hook fires. This is the READ side of the
        # effort knob — what the REPL is really running at, not what we
        # asked for.
        self.last_reported_effort: str = ""
        # What the last accepted Stop hook said: (model, window, the config's
        # model_changes at that time). See ``record_harness_report``.
        self._harness_report: tuple[str, int, int] | None = None
        # The conversation bound since the current pane was launched. Unlike
        # ``_bound_transcript_session_id`` it does not outlive the pane.
        self._pane_session_id: str = ""

        # Resume-handle update callback (e.g. AgentRegistry persistence).
        # For tmux the resume_handle is stable from construction (= session
        # name), so this is fired exactly once on connect for symmetry with
        # the SDK backend's persistence hook.
        self._on_resume_handle = None

        self.created_at = time.time()
        self.last_active = self.created_at
        self.account_info: dict = {"apiProvider": "tmux_claude_repl"}
        self._current_activity = ""
        self._current_thinking = ""
        # #731: tool_use_id → start-time for tool calls that have started
        # (PreToolUse hook) but not finished (PostToolUse hook). The inflight
        # watchdog reads this as positive liveness so a long foreground tool
        # call isn't mistaken for a wedged REPL. Bounded/pruned by the verdict.
        self._inflight_tool_calls: dict[str, float] = {}
        self._activity_log: list[str] = []

        # Response capture pipeline (PR8b). Lazily constructed in
        # ``_spawn_tmux_repl`` after we know the transcript path. The
        # tailer reads Claude Code's JSONL transcript, accumulates each
        # turn's assistant content, and fires ``_handle_turn_complete``
        # on every ``stop_hook_summary`` entry — which routes to
        # ``_response_callback`` to deliver the response upstream.
        self._tailer: TmuxTranscriptTailer | None = None
        self._transcript_ownership: frozenset[Path] | None = None
        # FIFO of in-flight turn routing metadata. Issue #560 replaces
        # PR #496 round-2's single ``_inflight_meta`` dict (which forced
        # strictly serial dispatch via a worker gate, breaking mid-turn
        # steering). Each successful ``paste_text(..., enter=True)`` in
        # ``_deliver_turn`` appends one ``_InflightMeta``; each
        # ``stop_hook_summary`` in ``_handle_turn_complete`` pops the
        # oldest. Multiple entries co-exist while Claude Code's native
        # queued-prompt feature drains the in-pane queue.
        #
        # Defense of #496 Case 1 (response routed to wrong chat_id):
        # each entry carries its OWN routing dict; there is no shared
        # mutable cell to clobber. Ordering is FIFO end-to-end because
        # CC processes pasted prompts sequentially, the tailer reads
        # transcript JSONL in line order, and ``popleft`` matches
        # ``append``.
        self._inflight_metas: deque[_InflightMeta] = deque()
        # Timestamp (``time.time()``) of when the CURRENT deque HEAD
        # became the head — either via empty→nonempty append, or via
        # popleft when entries remain behind it. Reset to ``None`` when
        # the deque drains. The ``_inflight_watchdog`` ages turns
        # against this, NOT against ``dispatched_at``, so a queued turn
        # gets its own ``_TURN_DONE_TIMEOUT_SEC`` window once it becomes
        # the head (Murzik review on PR for #560).
        self._head_started_at: float | None = None
        # (#832) Absolute-ceiling anchor for the inflight pane-liveness rescue.
        # The pane-animating branch resets ``_head_started_at`` on EVERY sample,
        # so the ceiling can't be measured against it (age would reset each cycle
        # and never reach the bound). Instead anchor to ``(head_meta, t0)``: ``t0``
        # is when the CURRENT head first got pane-liveness credit, and it is NOT
        # reset by subsequent samples — so ``now - t0`` truly accumulates toward
        # ``_inflight_hard_ceiling_sec()``. Keyed by the head meta's identity so a
        # genuinely new head (deque advanced) auto-starts a fresh ceiling budget
        # without having to touch the out-of-loop head-start sites.
        self._inflight_pane_ext_anchor: tuple[object, float] | None = None
        # (#1156) One watchdog-tick grace for transcript proof that lags the
        # busy→idle boundary. Keyed by the deque head's identity so advancing
        # to a genuinely new turn grants that turn its own bounded recheck.
        self._inflight_idle_grace_head: object | None = None
        # #984 Defect 2 — continuous frozen-live-status observation.  One
        # bounded tuple per TmuxSession: (last_updated value, first-seen wall
        # clock, consecutive observations).  Any changed value starts a new
        # observation window, so a fossilized reader that still ADVANCES can
        # never match the never-started signature or stale-veto age cap.
        self._watchdog_frozen_live_status: tuple[float, float, int] | None = None
        # Pacing survives force_restart's retained-instance respawn.  If a
        # restart does not cure the frozen signal, this prevents the new
        # watchdog from immediately tearing the replacement pane down again.
        self._watchdog_last_frozen_restart_at: float | None = None
        # Back-compat advisory signal. Pre-#560 this was the worker's
        # per-iteration gate (the bottleneck that broke steering).
        # Post-#560 the worker no longer awaits it between dispatches;
        # ``_handle_turn_complete`` still ``.set()``s it on every turn
        # so external observers (tests, ``_enqueue_internal_prompt`` with
        # ``wait_for_completion=True`` callers via the per-turn
        # ``completion_event``, ``connect``-time clears, etc.) keep
        # working unchanged. Treat as "ANY turn completed since last
        # clear", not "exactly one turn was inflight".
        self._turn_done: asyncio.Event = asyncio.Event()
        # Becomes true only after the worker observes a successful turn_done.
        # Before that, restart cannot discard completed agent work, so
        # watchdog recovery may bypass the persistence guard.
        self._has_completed_turn = False

        # Murzik #522 round-1: the worker keeps the current turn IN-HAND
        # across transient failures instead of ``get()``-ing a new one
        # every iteration. ``_inflight_turn`` is None when the worker is
        # idle / between turns; populated by the worker as soon as it
        # pulls from the queue, and cleared only on success or permanent
        # failure. Survives ``force_restart`` (instance state on self
        # outlives worker-task cancellation + re-spawn), which is what
        # lets the new REPL pick the same turn back up after a stuck-
        # REPL escalation.
        self._inflight_turn: _QueuedTurn | None = None

        # Launch-mode snapshot written by ``_build_claude_cmd`` and read
        # by ``connect()`` to derive wake-prompt orientation. None until
        # the first launch. Cleared/overwritten on each launch.
        self._last_launch_used_continue: bool = False
        self._last_launch_forced_fresh: bool = False
        self._last_launch_had_prior_transcript: bool = False
        self._last_launch_force_fresh_once: bool = False
        self._last_launch_in_fresh_grace: bool = False
        self._fresh_context_respawn_grace_until: float = 0.0
        self._fresh_context_respawn_epoch_seq: int = 0
        self._fresh_context_respawn_epoch: int = 0
        # Daemon-clock lower bound for status evidence belonging to the
        # currently-running tmux/Claude process.  Status evidence older than
        # this launch is unknown, never restart proof.
        self._current_session_started_at: float = 0.0

        # Issue #563 — "first transcript bind" tracking. Set to True in
        # ``_start_tailer`` after the tailer is constructed; consumed
        # on the first ``set_transcript_path`` call. Combined with
        # ``not _last_launch_used_continue``, drives the seek-to-byte-0
        # behavior for fresh launches whose SessionStart hook arrives
        # AFTER CC has already written the first turn's
        # ``stop_hook_summary``. Continue launches preserve the
        # seek-to-EOF default (#496 round-1 Case 3 reply-spam defense).
        self._tailer_first_bind_pending: bool = False
        self._prelaunch_transcripts: frozenset[Path] = frozenset()
        self._transcript_discovery_floor: float = 0.0
        self._first_bind_wait_logged: bool = False

        # #1148 — lineage reported by the pane's SessionStart hook. A new
        # non-empty id may replace this only while the daemon's per-spawn
        # first-bind window above is open. Retain it across relaunches; a
        # legitimate daemon relaunch re-arms the window in ``_start_tailer``.
        self._bound_transcript_session_id: str = ""
        self._low_auto_compaction_session: str | None = None
        self._low_auto_compaction_transcript_id: str | None = None

        # Issue #565 — handle to the delayed first-bind recovery task
        # scheduled from ``_start_tailer``. Cancelled in ``_stop_tailer``
        # so a torn-down session doesn't have a stray task firing
        # ``set_transcript_path`` against a stopped tailer.
        self._first_bind_recovery_task: asyncio.Task[None] | None = None
        # #984: one short-lived enqueue task for the tailer's
        # bound-path-never-materialized recovery signal.
        self._transcript_materialize_task: asyncio.Task[None] | None = None

        # Issue #570 — wake-prompt readiness gate. Set when
        # ``set_transcript_path`` is called by the SessionStart hook
        # (signalling "claude is past splash/MCP-boot, input area is
        # live"). ``_deliver_turn`` awaits this for turns with
        # ``internal=True and reason.startswith("wake_")`` so the wake
        # prompt's paste lands AFTER claude is ready to receive a
        # submit Enter. Without the gate, on ``force_fresh_context_once``
        # respawn the bracketed-paste + 300ms-Enter sequence completes
        # during MCP bootstrap and the Enter is consumed by transition
        # state instead of submitting the turn (CR-01 failure mode
        # from #543 validation matrix). Gate lives at delivery time
        # (not enqueue time) so the wake turn stays at the queue HEAD
        # and external sends arriving during the wait queue BEHIND it
        # — preserves FIFO across the bootstrap window (Murzik #571
        # review catch). Reset to a fresh ``Event()`` on every spawn
        # in ``_start_tailer`` — must NOT survive across respawns or
        # a stale "open" state from the previous session would let
        # wake prompts paste into a still-booting fresh REPL.
        self._session_ready_event: asyncio.Event = asyncio.Event()

        # Issue #151 — native ultracode activation. Armed by
        # ``_build_claude_cmd`` on a FRESH cold-start launch whose effective
        # effort is ultracode; consumed exactly once in ``_deliver_turn``,
        # which types the interactive ``/effort ultracode`` into the
        # now-ready REPL before the first prompt pastes (upgrading from
        # "xhigh + ULTRACODE_DIRECTIVE" to the CLI's real ultracode tier —
        # its own standing dynamic-workflow system-reminder). Default False
        # so non-ultracode agents — and unit tests that call ``_deliver_turn``
        # directly without building the launch command — never type the
        # slash command. Re-armed per launch (see ``_build_claude_cmd``).
        self._native_ultracode_pending: bool = False

        # Test seam: when True, ``connect()`` skips wake-prompt assembly
        # + enqueue. Production callers must NOT flip this; it exists so
        # unit tests that mock at the paste/queue layer can exercise
        # ``connect()`` without stranding the worker on a never-
        # completing wake-prompt turn (the worker awaits
        # ``_turn_done`` between turns; without a simulated transcript
        # tailer firing ``_handle_turn_complete``, the worker would
        # block forever on the first dispatched turn — wake or otherwise).
        # Dedicated wake-prompt tests leave this False and provide the
        # tailer simulation explicitly.
        self._skip_wake_prompt_for_tests: bool = False

        # #984 Defect 1 — one transport-recovery budget survives the retained
        # session object's respawn.  A verified replacement wake re-arms it;
        # without this latch, a pane that rejects every orientation wake could
        # recurse through force_restart forever.
        self._wake_submission_transport_recovery_used: bool = False
        self._wake_submission_recovery_task: asyncio.Task[None] | None = None
        self._wake_context_reload_guard: _WakeContextReloadGuard | None = None

    # ── Identity ────────────────────────────────────────────────────────

    @property
    def resume_handle(self) -> str:
        """The tmux session name remains stable across context restarts."""
        return self._session_name

    @resume_handle.setter
    def resume_handle(self, value: str | None) -> None:
        # Fresh-context intent belongs to force_fresh_context_once.
        if value is None or value == "":
            logging.getLogger(__name__).debug(
                "Ignoring blank tmux resume handle for %s", self.agent_name,
            )

    @property
    def id(self) -> str:
        """Stable identifier matching StreamingSession's format."""
        label = getattr(self._config, "label", "") or "main"
        return f"{self.agent_name}-{label}"

    def _container_agent(self, strict: bool = False):
        """Return this session's Agent iff it should run inside a container —
        the runtime gate is ON *and* isolation_mode=="container". Returns None
        (→ default local behavior) otherwise.

        ``strict`` (#638, used by the SPAWN path): a registry lookup FAILURE
        raises instead of returning None. The default fail-safe is right for
        read-side consumers (a hiccup must not break a local session's env or
        tailer), but at spawn time silently falling back to a
        LocalCommandRunner would launch a container-labeled agent UNISOLATED
        on the host — fail closed there."""
        from pinky_daemon.provisioning import container_runtime_enabled

        if not container_runtime_enabled() or not self._registry:
            return None
        try:
            agent = self._registry.get(self.agent_name)
        except Exception as e:
            if strict:
                raise RuntimeError(
                    f"registry lookup failed while resolving isolation for "
                    f"{self.agent_name!r} — refusing to spawn (a fallback to "
                    f"local execution would silently bypass container "
                    f"isolation): {e}"
                ) from e
            return None
        if not agent or getattr(agent, "isolation_mode", "") != "container":
            return None
        return agent

    def _select_command_runner(self, agent=_UNSET) -> CommandRunner:
        """LocalCommandRunner by default; a ContainerCommandRunner bound to the
        agent's container for a gated container agent, so every tmux command
        execs into the container. ``agent`` lets the spawn path pass its own
        registry snapshot so the runner and the rest of the spawn agree."""
        if agent is _UNSET:
            agent = self._container_agent()
        if agent is None:
            return LocalCommandRunner()
        from pinky_daemon.provisioning import ContainerNames, container_runtime_binary

        names = ContainerNames.for_agent(agent.name)
        # The agent's host working_dir is bind-mounted into the container at the
        # SAME absolute path (ContainerProvisioner._create_argv), so it's a valid
        # in-container cwd. Use the SESSION's (api-resolved) working_dir so the
        # `podman exec -w`, `tmux new-session -c`, trust seed, and tailer slug
        # all agree on one path (the registry row may hold a symlinked variant).
        workdir = (self._config.working_dir or "").strip() or (
            (getattr(agent, "working_dir", "") or "").strip()
        )
        return ContainerCommandRunner(
            names.container,
            container_binary=container_runtime_binary(),
            workdir=workdir or None,
        )

    async def _ensure_container_started(self, agent=_UNSET) -> None:
        """For a gated container agent, idempotently provision + start its
        container BEFORE the first ``podman exec`` (tmux new-session). No-op for
        local/non-container agents and when the gate is off. Run off-loop since
        the podman calls are blocking subprocesses.

        #638: runs OUTSIDE the 60s cold-start umbrella with its own (much
        larger) budget — ensure_started can legitimately include a multi-minute
        ``podman pull`` (image evicted, container_image changed), and a
        wait_for cancellation can't stop a to_thread anyway (it would leak a
        zombie provisioning thread that races the retry's provision)."""
        if agent is _UNSET:
            agent = self._container_agent()
        if agent is None:
            return
        from pinky_daemon.provisioning import get_provisioner

        provisioner = get_provisioner(
            "container",
            signing_key_provider=self._registry.get_or_create_signing_key,
        )
        timeout = _container_start_timeout_sec()
        try:
            await asyncio.wait_for(
                asyncio.to_thread(provisioner.ensure_started, agent),
                timeout=timeout,
            )
        except asyncio.TimeoutError:
            raise RuntimeError(
                f"container start for {self.agent_name!r} exceeded "
                f"{timeout:.0f}s (PINKY_CONTAINER_START_TIMEOUT_SEC) — likely a "
                f"slow/wedged image pull; NOTE the underlying provisioning "
                f"thread cannot be cancelled and may still complete in the "
                f"background, in which case the next start attempt is fast"
            ) from None
        await self._check_container_image_contract()

    async def _check_container_image_contract(self) -> None:
        """Fail fast (clear message → BOOT_FAILED) when the operator's
        bring-your-own image is missing a binary the daemon's runtime depends
        on: ``tmux`` (every session command is ``podman exec … tmux``),
        ``claude`` (the REPL itself), ``python3`` (in-container trust seed +
        hook scripts). Without this, a bad image surfaces as an opaque
        tmux-spawn stderr minutes later. Probe failures other than a clean
        "missing" verdict are tolerated (the spawn will surface them)."""
        runner = self._select_command_runner()
        if not isinstance(runner, ContainerCommandRunner):
            return
        probe = "for c in tmux claude python3; do command -v $c >/dev/null || echo $c; done"
        try:
            res = await runner.run(["sh", "-c", probe], timeout=15)
        except Exception as e:
            _log(
                f"tmux[{self.agent_name}]: image-contract probe errored "
                f"(non-fatal, spawn will surface real failures): {e}"
            )
            return
        missing = res.stdout.decode("utf-8", "replace").split() if res.ok else []
        if missing:
            raise RuntimeError(
                f"container image for {self.agent_name!r} is missing required "
                f"binaries: {', '.join(missing)} — the bring-your-own image must "
                f"provide tmux, claude (Claude Code CLI), and python3"
            )

    def _seed_container_claude_creds(self) -> None:
        """One-time host-side seed of the daemon user's Claude OAuth credentials
        into a container agent's (host-visible) CLAUDE_CONFIG_DIR, so the
        in-container ``claude`` starts authenticated instead of sitting at a
        login prompt (#638 creds story).

        The durable design: CLAUDE_CONFIG_DIR lives inside the same-path-mounted
        working_dir, so a subsequent in-container ``claude login`` (or a token
        refresh) persists across container restarts AND recreates. This seed is
        only the bootstrap — skipped when creds already exist there. First-party
        trusted agents sharing the operator's Claude identity is the accepted
        model on both fleets today; set PINKY_CONTAINER_SEED_CREDS=0 to disable
        and log each tenant in manually (podman exec -it pinky-<agent> claude
        login). Best-effort: failure must never block the spawn."""
        if self._container_agent() is None:
            return
        if os.environ.get("PINKY_CONTAINER_SEED_CREDS", "1").strip().lower() in (
            "0", "false", "no",
        ):
            return
        mode = _claude_auth_mode(self.agent_name)
        if mode == _CLAUDE_AUTH_MODE_PER_AGENT_OAUTH:
            _log(
                f"tmux[{self.agent_name}]: claude_auth_mode={mode} — "
                f"skipping shared host credentials seed; existing per-agent "
                f"container-home creds must be preserved"
            )
            return
        # #780: when static-token forwarding is enabled, claude authenticates
        # via CLAUDE_CODE_OAUTH_TOKEN (no refresh) — never seed the refresh-prone
        # .credentials.json. Keyed on the FLAG, not token presence: fail CLOSED
        # so a rollout misconfig (flag on, token missing) surfaces as a loud
        # login wall instead of silently falling back to the shared refresh-
        # token file (Murzik #781 P2).
        if self._forward_oauth_enabled():
            _log(
                f"tmux[{self.agent_name}]: static OAuth token forwarding enabled — "
                f"skipping container creds seed (#780; fail-closed if token absent)"
            )
            return
        wd = (self._config.working_dir or "").strip()
        if not wd or not Path(wd).is_absolute():
            return
        from pinky_daemon.provisioning import container_config_dir

        dst_dir = Path(container_config_dir(wd))
        dst = dst_dir / ".credentials.json"
        if dst.exists():
            return
        host_cfg = (os.environ.get("CLAUDE_CONFIG_DIR") or "").strip()
        src = (Path(host_cfg) if host_cfg else Path.home() / ".claude") / ".credentials.json"
        try:
            if not src.exists():
                _log(
                    f"tmux[{self.agent_name}]: no host claude credentials at "
                    f"{src} to seed — in-container claude will need a manual "
                    f"login (non-fatal)"
                )
                return
            _log(
                f"tmux[{self.agent_name}]: claude_auth_mode={mode} "
                f"host_seed_source_state={_claude_creds_state(src)}"
            )
            dst_dir.mkdir(parents=True, exist_ok=True)
            # Create 0600 from the first byte (no write→chmod gap in a
            # bind-mounted dir): open with mode via os.open, then write.
            fd = os.open(str(dst), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            try:
                with os.fdopen(fd, "wb") as fh:
                    fh.write(src.read_bytes())
            except Exception:
                dst.unlink(missing_ok=True)
                raise
            _log(
                f"tmux[{self.agent_name}]: seeded claude credentials into "
                f"container config dir {dst_dir}"
            )
        except Exception as e:
            _log(
                f"tmux[{self.agent_name}]: container creds seed failed "
                f"(non-fatal): {e}"
            )

    async def _seed_container_home_creds(self) -> None:
        """Copy the seeded Claude credentials from the (bind-mounted, host-
        seeded) CLAUDE_CONFIG_DIR into the home VOLUME's ``~/.claude/`` —
        INSIDE the container, after it is running.

        Live-validated on the Pi (#638 rollout): claude reads OAuth
        credentials from ``$HOME/.claude/.credentials.json``, NOT from
        CLAUDE_CONFIG_DIR — with creds only in the config dir it sits at the
        OAuth login screen forever (trust flags in CLAUDE_CONFIG_DIR *are*
        honored; credentials are not). Idempotent: skips when the volume
        already has credentials, so an agent's own later ``claude login`` (or
        a token refresh) is never clobbered. Best-effort: a failure must not
        block the spawn (worst case is the login prompt, not a regression)."""
        runner = self._select_command_runner()
        if not isinstance(runner, ContainerCommandRunner):
            return
        mode = _claude_auth_mode(self.agent_name)
        if mode == _CLAUDE_AUTH_MODE_PER_AGENT_OAUTH:
            try:
                res = await runner.run(
                    ["python3", "-c", _CONTAINER_CREDS_STATE_PY], timeout=_NAMESPACE_SEED_TIMEOUT_SEC
                )
                if res.ok:
                    state = res.stdout.decode("utf-8", "replace").strip()
                    _log(
                        f"tmux[{self.agent_name}]: claude_auth_mode={mode} "
                        f"{state or 'home_creds_state=empty'} — "
                        f"not copying shared credentials"
                    )
                else:
                    _log(
                        f"tmux[{self.agent_name}]: claude_auth_mode={mode} "
                        f"home creds probe rc={res.returncode} "
                        f"stderr={res.stderr.decode('utf-8', 'replace').strip()[:200]!r} "
                        f"(non-fatal; not copying shared credentials)"
                    )
            except Exception as e:
                _log(
                    f"tmux[{self.agent_name}]: claude_auth_mode={mode} "
                    f"home creds probe failed (non-fatal; not copying shared "
                    f"credentials): {e}"
                )
            return
        seed_sh = (
            'test -f "$HOME/.claude/.credentials.json" || { '
            'test -f "$CLAUDE_CONFIG_DIR/.credentials.json" && '
            'mkdir -p "$HOME/.claude" && '
            'cp "$CLAUDE_CONFIG_DIR/.credentials.json" '
            '"$HOME/.claude/.credentials.json" && '
            'chmod 600 "$HOME/.claude/.credentials.json"; }'
        )
        try:
            res = await runner.run(
                ["sh", "-c", seed_sh], timeout=_NAMESPACE_SEED_TIMEOUT_SEC,
            )
            if res.ok:
                _log(
                    f"tmux[{self.agent_name}]: ensured claude credentials in "
                    f"container home volume"
                )
            else:
                _log(
                    f"tmux[{self.agent_name}]: in-container creds seed "
                    f"rc={res.returncode} "
                    f"stderr={res.stderr.decode('utf-8', 'replace').strip()[:200]!r} "
                    f"(non-fatal)"
                )
        except Exception as e:
            _log(
                f"tmux[{self.agent_name}]: in-container creds seed failed "
                f"(non-fatal): {e}"
            )

    async def _seed_container_trust(self, project_dir: str) -> None:
        """Seed Claude Code's first-run trust/bypass flags INSIDE a container
        agent's home volume — its ``.claude.json`` lives there, not on a host
        path the daemon can resolve, so we ``podman exec`` the seed now that the
        container is running. No-op for local/non-container agents. Best-effort:
        a failure must never block the spawn (worst case is the pre-existing
        trust-gate wedge, not a regression). Mirrors ``_seed_claude_trust_file``
        but runs in-container and reads CLAUDE_CONFIG_DIR from the container env."""
        runner = self._select_command_runner()
        if not isinstance(runner, ContainerCommandRunner):
            return
        seed_py = (
            "import json,os,sys,pathlib\n"
            "cfg=(os.environ.get('CLAUDE_CONFIG_DIR') or '').strip()\n"
            "base=pathlib.Path(cfg) if cfg else pathlib.Path(os.environ.get('HOME') or '/')\n"
            "p=base/'.claude.json'\n"
            "proj=os.path.realpath(sys.argv[1])\n"
            "d={}\n"
            "if p.exists():\n"
            "    try: d=json.loads(p.read_text())\n"
            "    except Exception: d={}\n"
            "if not isinstance(d,dict): d={}\n"
            "d['bypassPermissionsModeAccepted']=True\n"
            # Live-validated on the Pi (#638): without the GLOBAL onboarding
            # flag, a fresh container config dir triggers claude's first-run
            # wizard, whose first step is the OAuth sign-in screen — even with
            # VALID credentials in place (claude had already written
            # oauthAccount/userID from them). Local agents inherit the
            # operator's onboarded ~/.claude.json so they never hit this.
            "d['hasCompletedOnboarding']=True\n"
            "pr=d.setdefault('projects',{})\n"
            "pr.setdefault(proj,{})\n"
            "pr[proj]['hasTrustDialogAccepted']=True\n"
            "pr[proj]['hasCompletedProjectOnboarding']=True\n"
            # Live-validated on the Pi (lera rollout, #735): a fresh container
            # also wedges on Claude Code's "N new MCP servers found" approval
            # prompt at first spawn — and the queued-message paste then sends
            # Enter onto whatever is highlighted. Pre-approve the project's own
            # .mcp.json servers (the daemon wrote that file; they're trusted).
            "pr[proj]['enableAllProjectMcpServers']=True\n"
            "p.parent.mkdir(parents=True,exist_ok=True)\n"
            "p.write_text(json.dumps(d,indent=2))\n"
            # Same rollout, second wedge: `--dangerously-skip-permissions`
            # shows the Bypass Permissions accept dialog whose DEFAULT is
            # "No, exit" — the message paste's Enter kills the REPL. The
            # .claude.json flag above is NOT sufficient on CC 2.1.x; the
            # actual switch is skipDangerousModePermissionPrompt in
            # CLAUDE_CONFIG_DIR/settings.json. Merge it in, never clobber.
            "sp=(base if cfg else base/'.claude')/'settings.json'\n"
            "sp.parent.mkdir(parents=True,exist_ok=True)\n"
            "s={}\n"
            "if sp.exists():\n"
            "    try: s=json.loads(sp.read_text())\n"
            "    except Exception: s={}\n"
            "if not isinstance(s,dict): s={}\n"
            # Keep the spawn-critical skip-prompt mutation and the policy
            # repairs before one changed/write gate so a bad policy shape
            # cannot prevent the prompt flag from reaching disk.
            "changed=False\n"
            "if not s.get('skipDangerousModePermissionPrompt'):\n"
            "    s['skipDangerousModePermissionPrompt']=True\n"
            "    changed=True\n"
            "if 'promptSuggestionEnabled' not in s:\n"
            "    s['promptSuggestionEnabled']=False\n"
            "    changed=True\n"
            "permissions=s.get('permissions')\n"
            "if not isinstance(permissions,dict):\n"
            "    permissions={}\n"
            "    s['permissions']=permissions\n"
            "    changed=True\n"
            "denied_tools=permissions.get('deny')\n"
            "if not isinstance(denied_tools,list):\n"
            "    denied_tools=[]\n"
            "    permissions['deny']=denied_tools\n"
            "    changed=True\n"
            # Match the host settings merge; only retire entries this seed added.
            f"required={_claude_required_denies(self._config.disallowed_tools)!r}\n"
            f"managed=s.get({_CLAUDE_MANAGED_DENY_KEY!r},[])\n"
            "if not isinstance(managed,list) or any(not isinstance(t,str) for t in managed):\n"
            "    managed=[]\n"
            "managed=list(dict.fromkeys(managed))\n"
            "for tool_name in managed:\n"
            "    if tool_name not in required and tool_name in denied_tools:\n"
            "        denied_tools.remove(tool_name)\n"
            "        changed=True\n"
            "new_managed=[t for t in managed if t in required]\n"
            "for tool_name in required:\n"
            "    if tool_name not in denied_tools:\n"
            "        denied_tools.append(tool_name)\n"
            "        if tool_name not in new_managed: new_managed.append(tool_name)\n"
            "        changed=True\n"
            f"if (new_managed or {_CLAUDE_MANAGED_DENY_KEY!r} in s) and "
            f"s.get({_CLAUDE_MANAGED_DENY_KEY!r})!=new_managed:\n"
            f"    s[{_CLAUDE_MANAGED_DENY_KEY!r}]=new_managed\n"
            "    changed=True\n"
            "if 'crossSessionInbound' not in s:\n"
            "    s['crossSessionInbound']='refuse'\n"
            "    changed=True\n"
            "if changed:\n"
            "    sp.write_text(json.dumps(s,indent=2))\n"
        )
        try:
            res = await runner.run(
                ["python3", "-c", seed_py, project_dir], timeout=20
            )
            if res.ok:
                _log(
                    f"tmux[{self.agent_name}]: seeded in-container claude trust "
                    f"for project {project_dir}"
                )
            else:
                _log(
                    f"tmux[{self.agent_name}]: in-container trust seed "
                    f"rc={res.returncode} "
                    f"stderr={res.stderr.decode('utf-8', 'replace').strip()[:200]!r} "
                    f"(non-fatal)"
                )
        except Exception as e:
            _log(
                f"tmux[{self.agent_name}]: in-container trust seed failed "
                f"(non-fatal): {e}"
            )

    def _build_session_name(self) -> str:
        """Tmux session name pattern: ``pinky-<agent_name>``.

        Prefix prevents collision with the operator's own tmux sessions.
        Plain ``agent_name`` if you wanted to attach without prefix; the
        prefix is the safer default.
        """
        return f"pinky-{self.agent_name}"

    # ── State ───────────────────────────────────────────────────────────

    @property
    def _inflight_meta(self) -> dict:
        """Back-compat view: routing metadata of the OLDEST in-flight turn.

        Pre-#560 this was a single mutable dict cell — the chokepoint the
        worker serialized dispatch around. Post-#560 the source of truth
        is ``_inflight_metas`` (FIFO deque); this property returns the
        OLDEST entry's meta (or ``{}`` when no turn is in flight) so
        pre-#560 tests + any external observers keep working without
        mass-rewrites. Returns a copy so callers can't mutate the deque
        through it.

        Production code (``_deliver_turn``, ``_handle_turn_complete``)
        operates on ``_inflight_metas`` directly. Do NOT introduce new
        readers of ``_inflight_meta`` — read the deque or its head.
        """
        if self._inflight_metas:
            return dict(self._inflight_metas[0].meta)
        return {}

    @_inflight_meta.setter
    def _inflight_meta(self, value: dict) -> None:
        """Back-compat setter for pre-#560 test fixtures.

        Old idiom:
            ``ss._inflight_meta = {"platform": ..., "chat_id": ..., "message_id": ...}``

        New equivalent: clear the deque, append one entry carrying
        ``value`` as its routing meta. ``ss._inflight_meta = {}`` clears
        the deque entirely.

        Production code does NOT use this setter — it goes through
        ``_inflight_metas.append`` directly in ``_deliver_turn``. The
        setter exists only so pre-#560 test fixtures don't need a
        sed-rewrite. New tests should populate the deque explicitly.
        """
        self._inflight_metas.clear()
        self._head_started_at = None
        if value:
            # Synthesize a minimal _QueuedTurn for the entry's ``turn``
            # field — tests using this setter don't care about replay
            # semantics, only routing-meta reads.
            synthetic = _QueuedTurn(
                prompt="",
                platform=value.get("platform", ""),
                chat_id=value.get("chat_id", ""),
                message_id=value.get("message_id", ""),
            )
            self._inflight_metas.append(_InflightMeta(
                meta=dict(value),
                completion_event=None,
                internal=False,
                dispatched_at=time.time(),
                turn=synthetic,
            ))
            self._head_started_at = time.time()

    @property
    def state(self) -> SessionState:
        """Single source of truth — read from the embedded StateMachine.

        Same contract as StreamingSession post-PR3: lifecycle queries go
        through the state machine, no derived bool inference.
        """
        return self._state_machine.state

    @property
    def stats(self) -> dict:
        """Operational snapshot. Keeps the keys callers actually read."""
        # ``pending_responses`` counts ONLY undelivered queue backlog --
        # it is the key session_watchdog's require_backlog gate reads, and
        # an in-flight turn must not arm that outer watchdog: it has none
        # of ``_inflight_watchdog``'s liveness carve-outs (transcript
        # growth, recent background tasks, live_status floor), so counting
        # a running turn there would warn/auto-recover mid-turn on any
        # long turn. ``inflight_turns`` exposes the pasted-awaiting-stop
        # span separately for busy-state consumers (UI badge).
        #
        # #230 — ``inflight_active`` is the live carve-out signal the OUTER
        # watchdogs (daemon SessionWatchdog warn/recover + scheduler idle-sleep)
        # read to avoid tearing down a session mid-Workflow. Computed live here
        # so those paths don't recompute slightly-different truth; cheap when no
        # turn is in flight (returns early before any filesystem stat).
        now = time.time()
        live = self._watchdog_liveness(now)
        stall_verdict = self._inflight_stall_verdict(now)
        return {
            **self._stats,
            "state": self.state.value,
            # Wall-clock epoch the current state was entered (grant time) — lets
            # the watchdog age stuck transitions precisely instead of sampling
            # (#206).
            "state_entered_at": self._state_machine.state_entered_at,
            "pending_responses": self._message_queue.qsize(),
            "inflight_turns": len(self._inflight_metas),
            "inflight_active": live["active"],
            # #949 scheduler receipt waits need the SAME positive verdict the
            # inflight watchdog uses. ``inflight_active`` intentionally has a
            # narrower recent-write window for outer teardown carve-outs; a
            # transcript that grew within the watchdog's full timeout window
            # is still proven busy-not-wedged for confirmed wake delivery.
            "inflight_busy_not_wedged": (
                live["active"] or stall_verdict == "growing"
            ),
            "inflight_liveness_reason": live["reason"],
            "inflight_liveness_age_s": live["age_s"],
            "current_activity": self._current_activity,
            "current_thinking": self._current_thinking,
            "activity_log": list(self._activity_log[-20:]),
            "account": self.account_info,
            "thinking_effort": self.effective_effort,
            # cost_usd intentionally absent — see module docstring.
        }

    @property
    def effective_effort(self) -> str:
        """Resolved thinking effort. ``auto`` is never returned (matched
        to ``Transport.effective_effort`` contract)."""
        level = self._effort_override or self._config.thinking_effort or "medium"
        if level == "auto":
            return "medium"
        return level

    async def _emit_stream_event(self, event: dict) -> None:
        if not self._stream_event_callback:
            return
        try:
            result = self._stream_event_callback(event)
            if asyncio.iscoroutine(result):
                await result
        except Exception as e:
            _log(f"tmux[{self.agent_name}]: stream_event_callback raised: {e}")

    async def record_tool_use_start(
        self,
        *,
        tool_use_id: str,
        tool_name: str,
        tool_input: dict,
        agent_id: str = "",
        agent_type: str = "",
    ) -> None:
        """Record a tool-call start (task #93).

        Called by the PreToolUse hook via
        ``POST /agents/{name}/transport/tool-use``. Mirrors what
        ``StreamingSession`` does in-band for SDK agents:

        - Update main-thread inflight and current activity state only for
          main-thread calls; subagent calls retain tagged telemetry.
        - Append a human-readable line to ``_activity_log``.
        - Open an analytics row via ``start_tool_call`` (PII-safe —
          only arg KEYS are recorded, not values).
        - Emit a ``tool_use_start`` stream event for SSE consumers.

        ``tool_use_id`` is Claude Code's per-call identifier — used
        as the analytics key so the later ``record_tool_use_finish``
        can close it out.

        Fire-and-forget semantics: failures are logged but never
        propagate to the caller (the hook is wrapped in ``|| true``
        anyway, but we'd rather have telemetry than no telemetry).
        """
        if not tool_name:
            return

        # #731: mark this tool call in-flight so the inflight watchdog doesn't
        # mistake a long foreground tool call (e.g. a blocking `gh run watch`)
        # for a wedged REPL. Cleared by record_tool_use_finish; bounded by
        # _FOREGROUND_TOOL_ACTIVE_CEILING_SEC in the verdict so a lost
        # finish-POST can't extend the window forever.
        if tool_use_id and not agent_id:
            self._inflight_tool_calls[tool_use_id] = time.time()

        # Human-readable activity line — mirror SDK by importing the
        # shared describer if available, falling back to a basic format.
        try:
            from pinky_daemon.streaming_session import _describe_tool_use
            desc = _describe_tool_use(tool_name, tool_input or {})
        except Exception:
            # Defensive fallback — keeps record_tool_use_start working
            # if streaming_session ever moves or renames the helper.
            desc = tool_name.rsplit("__", 1)[-1] if "__" in tool_name else tool_name
        if agent_id:
            desc = f"[subagent {agent_id}] {desc}"
        else:
            self._current_activity = desc
        try:
            self._activity_log.append(desc)
        except Exception:
            # Activity log is best-effort UI plumbing — never let a
            # logging quirk break tool-use tracking. Real errors below
            # surface via _log calls in the analytics block.
            pass

        # Analytics: open a row keyed by tool_use_id (or a synthetic
        # key if the hook didn't see one — Claude Code's payload
        # always includes it for normal tool calls, but defending
        # against schema drift).
        call_key = tool_use_id or f"{tool_name}_{int(time.time() * 1000)}"
        tool_ns = ""
        if "__" in tool_name:
            parts = tool_name.split("__", 2)
            if len(parts) >= 3:
                tool_ns = parts[1]
        arg_keys: list[str] = []
        if isinstance(tool_input, dict):
            arg_keys = sorted(tool_input.keys())

        # Persist description alongside arg_keys so the chat UI can
        # rebuild the chip strip after a page refresh (otherwise these
        # only live in the transient tool_use_start SSE payload).
        identity = {"agent_id": agent_id, "agent_type": agent_type} if agent_id else {}
        start_meta: dict = dict(identity)
        if arg_keys:
            start_meta["arg_keys"] = arg_keys
        if desc:
            start_meta["description"] = desc

        if self._analytics_store:
            try:
                self._analytics_store.start_tool_call(
                    session_id=self.id,
                    agent_name=self.agent_name,
                    turn_seq=None,
                    tool_call_key=call_key,
                    tool_name=tool_name,
                    tool_namespace=tool_ns,
                    metadata=start_meta or None,
                )
            except Exception as e:
                _log(
                    f"tmux[{self.agent_name}]: analytics tool start "
                    f"failed: {e}"
                )

        await self._emit_stream_event(
            {
                **identity,
                "type": "tool_use_start",
                "agent_name": self.agent_name,
                "tool_use_id": call_key,
                "tool_name": tool_name,
                "tool_namespace": tool_ns,
                "arg_keys": arg_keys,
                "description": desc,
            }
        )

    async def record_tool_use_finish(
        self,
        *,
        tool_use_id: str,
        tool_name: str = "",
        is_error: bool = False,
        tool_response: object = None,
        agent_id: str = "",
        agent_type: str = "",
    ) -> None:
        """Record a tool-call result (task #93).

        Called by the PostToolUse hook via
        ``POST /agents/{name}/transport/tool-result``. Closes the
        analytics row opened by ``record_tool_use_start`` and emits
        a ``tool_use_finish`` stream event with a short result snippet
        (capped — same 200-char cap SDK uses).

        Tolerates a missing ``tool_use_id`` (some Claude Code event
        flows omit it for synthetic tool calls); the analytics close
        is skipped in that case but the stream event still fires so
        UI consumers see the finish signal.
        """
        if not tool_name and not tool_use_id:
            return

        # #731: this tool call is done — drop it from the in-flight set so the
        # watchdog stops extending the wedge window on its behalf.
        if tool_use_id and not agent_id:
            self._inflight_tool_calls.pop(tool_use_id, None)

        # Short result snippet for the stream event — same cap SDK
        # uses for parity. Tool responses can be huge (file contents,
        # search results); never emit the full payload.
        result_preview = ""
        if tool_response is not None:
            try:
                if isinstance(tool_response, str):
                    result_preview = tool_response[:200]
                else:
                    import json as _json
                    result_preview = _json.dumps(
                        tool_response, default=str
                    )[:200]
            except Exception:
                result_preview = str(tool_response)[:200]

        # Persist result_preview so the chat UI's chip strip can show
        # the truncated tool output after a page refresh. The same
        # 200-char snippet that the live tool_use_finish SSE event
        # carries — no new PII surface.
        identity = {"agent_id": agent_id, "agent_type": agent_type} if agent_id else {}
        finish_meta: dict = dict(identity)
        if result_preview:
            finish_meta["result_preview"] = result_preview

        if tool_use_id and self._analytics_store:
            try:
                self._analytics_store.finish_tool_call(
                    session_id=self.id,
                    agent_name=self.agent_name,
                    tool_call_key=tool_use_id,
                    success=not is_error,
                    error_type="tool_error" if is_error else "",
                    metadata=finish_meta or None,
                )
            except Exception as e:
                _log(
                    f"tmux[{self.agent_name}]: analytics tool finish "
                    f"failed: {e}"
                )

        await self._emit_stream_event(
            {
                **identity,
                "type": "tool_use_finish",
                "agent_name": self.agent_name,
                "tool_use_id": tool_use_id,
                "tool_name": tool_name,
                "is_error": is_error,
                "result_preview": result_preview,
            }
        )

    def set_effort(self, level: str) -> None:
        """Stash a per-session effort override (Transport protocol parity).

        The stash feeds ``--effort`` on the next REPL relaunch. Callers that
        want the change pushed into the RUNNING REPL should use
        ``apply_effort_live`` instead — it stashes AND types the interactive
        ``/effort`` command into the pane.
        """
        valid = set(EFFORT_LEVELS)
        if level not in valid:
            raise ValueError(
                f"invalid effort {level!r}; expected one of {sorted(valid)}"
            )
        self._effort_override = None if level == "auto" else level
        _log(
            f"tmux[{self.agent_name}]: set_effort({level!r}) stashed for "
            f"next relaunch"
        )

    def clear_effort_override(self) -> None:
        self._effort_override = None

    def _repl_busy(self) -> bool:
        """True when typing a slash command into the pane is unsafe —
        a turn is in flight (queued, pasted, or a foreground tool call
        is running). Typed text would land in the input buffer and be
        submitted as a MESSAGE instead of executed as a command."""
        return bool(
            self._inflight_metas
            or not self._message_queue.empty()
            or self._inflight_tool_calls
        )

    async def _type_repl_command(
        self, command: str, *, dialog_needles: tuple[str, ...] = ()
    ) -> bool:
        """Type a slash command into the REPL and settle it (caller holds
        ``_repl_control_lock``).

        Mid-session, some commands (notably ``/effort``) pop a confirmation
        dialog (the prompt-cache full re-read warning). When the post-send
        pane tail matches one of ``dialog_needles``, press Enter to accept
        the highlighted default. If the dialog survives the confirm, press
        Escape to cancel — leaving a modal dialog open would wedge the next
        pasted prompt — and report failure so the caller falls back to the
        relaunch path.
        """
        res = await self._tmux.send_keys(command, enter=True)
        if not res.ok:
            _log(
                f"tmux[{self.agent_name}]: repl command {command!r} send "
                f"failed (rc={res.returncode})"
            )
            return False
        await asyncio.sleep(_REPL_COMMAND_SETTLE_SEC)
        if not dialog_needles:
            return True

        async def _pane_tail() -> str:
            cap = await self._tmux.capture_pane(lines=25, join=True)
            return (cap.stdout or "").lower() if cap.ok else ""

        tail = await _pane_tail()
        if not any(n in tail for n in dialog_needles):
            return True
        # Confirmation dialog — Enter accepts the highlighted default (Yes).
        await self._tmux.send_keys("", enter=True)
        await asyncio.sleep(_REPL_COMMAND_SETTLE_SEC)
        tail = await _pane_tail()
        if any(n in tail for n in dialog_needles):
            # Dialog survived the confirm — cancel it rather than leave a
            # modal open under the next prompt paste.
            await self._tmux.send_keys("Escape", enter=False)
            _log(
                f"tmux[{self.agent_name}]: repl command {command!r} dialog "
                f"did not clear — cancelled"
            )
            return False
        return True

    async def apply_effort_live(self, level: str) -> str:
        """Set the per-session effort AND push it into the running REPL.

        Returns how far the change got:

        - ``"live"`` — ``/effort <level>`` was typed into the idle REPL
          (confirmation dialog auto-accepted if one appeared).
        - ``"deferred"`` — the REPL is mid-turn; the command is armed and
          ``_handle_turn_complete`` types it when the work drains.
        - ``"pending_restart"`` — the session isn't connected or the typed
          command failed; the stashed override applies on the next
          relaunch (``--effort`` flag).

        The override is stashed in all three cases, so relaunches and
        ``effective_effort`` readers agree with the requested level even
        when the live push fails.
        """
        self.set_effort(level)  # validates + stashes ("auto" clears)
        # Type the EFFECTIVE level verbatim — unlike the --effort flag, the
        # interactive /effort accepts "ultracode" (that's how the native
        # activation path types it too). effective_effort never returns
        # "auto".
        cli_level = self.effective_effort
        if self.state != SessionState.CONNECTED or not cli_level:
            return "pending_restart"
        if self._repl_busy():
            self._pending_live_effort = cli_level
            return "deferred"
        async with self._repl_control_lock:
            # Re-check under the lock: a turn paste may have grabbed the
            # lock (and appended its inflight meta) while we waited.
            if self._repl_busy():
                self._pending_live_effort = cli_level
                return "deferred"
            ok = await self._type_repl_command(
                f"/effort {cli_level}",
                dialog_needles=_EFFORT_DIALOG_NEEDLES,
            )
        if ok:
            _log(f"tmux[{self.agent_name}]: /effort {cli_level} applied live")
            return "live"
        return "pending_restart"

    async def _apply_pending_effort(self, cli_level: str) -> None:
        """Type an armed ``/effort`` into the REPL at idle (task spawned by
        ``_handle_turn_complete``). Re-arms if a new turn slipped in."""
        async with self._repl_control_lock:
            if self._repl_busy():
                self._pending_live_effort = cli_level
                return
            ok = await self._type_repl_command(
                f"/effort {cli_level}",
                dialog_needles=_EFFORT_DIALOG_NEEDLES,
            )
        _log(
            f"tmux[{self.agent_name}]: deferred /effort {cli_level} "
            f"{'applied live' if ok else 'failed — applies on next relaunch'}"
        )

    def _schedule_pending_effort_if_idle(self) -> None:
        """Apply an armed effort command at a verified idle boundary."""
        if self._pending_live_effort and not self._repl_busy():
            pending = self._pending_live_effort
            self._pending_live_effort = None
            asyncio.create_task(self._apply_pending_effort(pending))

    async def apply_model_live(self, model: str) -> str:
        """Switch the running REPL's model via the interactive ``/model``.

        Unlike the SDK transport, the REPL handles a window-class change
        (200k ↔ 1M) itself, so no restart is forced for it. Returns:

        - ``"live"`` — typed into the idle REPL, no error printed.
        - ``"pending_restart"`` — REPL busy / not connected / send failed;
          ``_config.model`` is updated so the next relaunch boots with
          ``--model <model>`` (and the context-cap math follows now).
        - ``"rejected"`` — the CLI reported the model id as unknown;
          config is left untouched so a relaunch can't wedge on a bad
          ``--model`` flag.
        """
        model = (model or "").strip()
        if not model:
            return "rejected"
        if self.state != SessionState.CONNECTED or self._repl_busy():
            self._config.model = model
            return "pending_restart"
        async with self._repl_control_lock:
            # Re-check under the lock: a turn paste may have grabbed the
            # lock (and appended its inflight meta) while we waited.
            if self._repl_busy():
                self._config.model = model
                return "pending_restart"
            ok = await self._type_repl_command(
                f"/model {model}", dialog_needles=_MODEL_DIALOG_NEEDLES
            )
            if not ok:
                self._config.model = model
                return "pending_restart"
            cap = await self._tmux.capture_pane(lines=25, join=True)
            tail = (cap.stdout or "").lower() if cap.ok else ""
        if any(n in tail for n in _MODEL_ERROR_NEEDLES):
            _log(
                f"tmux[{self.agent_name}]: /model {model} rejected by CLI — "
                f"config unchanged"
            )
            return "rejected"
        self._config.model = model
        _log(f"tmux[{self.agent_name}]: /model {model} applied live")
        return "live"

    # ── Lifecycle methods ───────────────────────────────────────────────

    async def connect(self, *, trigger: Trigger = Trigger.BROKER) -> None:
        """Bring the tmux session up via the appropriate state-machine path.

        Handles three entry states explicitly — each drives a different
        matrix edge:

        1. **Cold-start** (state ∈ {UNINITIALIZED, BOOTING}):
           ``UNINITIALIZED → BOOTING → CONNECTED|DEAD`` via the
           ``BOOT / BOOT_COMPLETE / BOOT_FAILED`` Trigger triplet.
           The ``trigger`` argument is ignored — BOOT is mandatory by
           matrix (the only legal trigger out of UNINITIALIZED).
        2. **Warm-wake** (state ∈ {IDLE_SLEEPING, DEAD}):
           ``IDLE_SLEEPING|DEAD → RECONNECTING → CONNECTED|DEAD`` via
           the caller-supplied ``trigger`` (BROKER for auto-wake on
           inbound, WATCHDOG for watchdog-driven wake, SCHEDULER for
           cron-driven wake, API_ADMIN for explicit operator wake).
           ``Trigger.INTERNAL`` is NOT legal for this edge — the matrix
           pins it to external actors (Murzik's PR #495 round-1
           finding 1 + 2).
        3. **No-op** (state == CONNECTED): silently return. This is the
           post-completion-straggler case (Pushok's Case C from PR6);
           pre-existing across StreamingSession + CodexSession + here.
           Tracked alongside the warm-reconnect Trigger symmetry
           follow-up.

        Cold-start + warm-wake both use the same in-flight subscriber
        protection — concurrent ``connect()`` calls on a fresh or sleeping
        session result in exactly one tmux spawn; concurrent callers
        subscribe and inherit the owner's outcome (CONNECTED clean return,
        DEAD raise).

        Args:
            trigger: Actor identity for the IDLE_SLEEPING|DEAD →
                RECONNECTING edge. Ignored for cold-start (BOOT is the
                only legal trigger). Default ``BROKER`` — the most
                common caller (auto-wake on inbound message).
        """
        self._check_startup_owner()
        cold_start_token = None
        warm_wake_token = None

        if self.state in (SessionState.UNINITIALIZED, SessionState.BOOTING):
            # ── Cold-start path ───────────────────────────────────────
            boot_result = await self._state_machine.request_transition(
                SessionState.BOOTING,
                Trigger.BOOT,
                reason="cold_start_handshake",
            )
            if boot_result.owner_token is None:
                # Same-target BOOT in flight: subscribe + inherit outcome.
                # Surface DEAD as raise per PR6's failure-propagation
                # contract.
                if boot_result.in_flight_handle is not None:
                    final = await boot_result.in_flight_handle.wait()
                    if final == SessionState.CONNECTED:
                        return
                    raise RuntimeError(
                        f"tmux[{self.agent_name}]: cold-start BOOT in-flight "
                        f"resolved to {final.value} (owner failed); refusing "
                        f"to return as connected"
                    )
                # Post-DEAD rejection (Pushok's Case D): surface failure.
                _log(
                    f"tmux[{self.agent_name}]: BOOT rejected "
                    f"({boot_result.rejection_reason!r}) — refusing cold-start"
                )
                if self.state == SessionState.DEAD:
                    raise RuntimeError(
                        f"tmux[{self.agent_name}]: cold-start BOOT rejected "
                        f"post-DEAD (owner failed before we subscribed); "
                        f"refusing to return as connected"
                    )
                return
            cold_start_token = boot_result.owner_token

        elif self.state in (SessionState.IDLE_SLEEPING, SessionState.DEAD):
            # ── Warm-wake path (Murzik's #495 round-1 fix) ────────────
            # The matrix requires an external trigger (BROKER, WATCHDOG,
            # SCHEDULER, API_ADMIN) for IDLE_SLEEPING|DEAD → RECONNECTING.
            # INTERNAL is rejected here — that was the pre-fix bug:
            # connect() direct-mutated CONNECTED, bypassing the
            # RECONNECTING macro state and skipping subscriber protection
            # for concurrent wakes.
            wake_result = await self._state_machine.request_transition(
                SessionState.RECONNECTING,
                trigger,
                reason=f"warm_wake_from_{self.state.value}",
            )
            if wake_result.owner_token is None:
                # Same-target RECONNECTING in flight: subscribe.
                if wake_result.in_flight_handle is not None:
                    final = await wake_result.in_flight_handle.wait()
                    if final == SessionState.CONNECTED:
                        return
                    raise RuntimeError(
                        f"tmux[{self.agent_name}]: warm-wake RECONNECTING "
                        f"in-flight resolved to {final.value} (owner failed); "
                        f"refusing to return as connected"
                    )
                # Rejection (matrix said no, or post-completion race).
                _log(
                    f"tmux[{self.agent_name}]: warm-wake rejected "
                    f"({wake_result.rejection_reason!r}) — state={self.state.value}"
                )
                if self.state == SessionState.DEAD:
                    raise RuntimeError(
                        f"tmux[{self.agent_name}]: warm-wake rejected post-DEAD; "
                        f"refusing to return as connected"
                    )
                return
            warm_wake_token = wake_result.owner_token

        elif self.state == SessionState.CONNECTED:
            # ── No-op (post-completion straggler) ─────────────────────
            # Pre-existing class shared with StreamingSession + CodexSession.
            # Logged for visibility; no double-spawn.
            _log(
                f"tmux[{self.agent_name}]: connect() called while already "
                f"CONNECTED — no-op (post-completion straggler)"
            )
            return

        else:
            # state == RECONNECTING: another path (force_restart /
            # attempt_reconnect) owns this transition. connect() should
            # not be the entry point for that lifecycle.
            _log(
                f"tmux[{self.agent_name}]: connect() called with state="
                f"{self.state.value} — refusing (another path owns this "
                f"transition)"
            )
            return

        try:
            await self._spawn_tmux_repl()
            self._wake_context_delivery.new_process()
        except BaseException:
            # Cold-start or warm-wake failed. Drive the in-flight transition
            # to DEAD with the correct completion trigger (BOOT_FAILED for
            # cold-start, INTERNAL for warm-wake — DEAD is always legal as
            # emergency exit, so trigger choice is for audit visibility).
            if cold_start_token is not None:
                try:
                    await self._state_machine.transition_complete(
                        cold_start_token,
                        SessionState.DEAD,
                        trigger=Trigger.BOOT_FAILED,
                    )
                except Exception as ce:
                    _log(
                        f"tmux[{self.agent_name}]: BOOT_FAILED completion "
                        f"raised after cold-start error: {ce}"
                    )
            elif warm_wake_token is not None:
                try:
                    await self._state_machine.transition_complete(
                        warm_wake_token,
                        SessionState.DEAD,
                        trigger=Trigger.INTERNAL,
                    )
                except Exception as ce:
                    _log(
                        f"tmux[{self.agent_name}]: warm-wake DEAD completion "
                        f"raised after spawn error: {ce}"
                    )
            raise

        # Wake-prompt orientation snapshot (PR for #543). Read the
        # launch-mode signals that ``_build_claude_cmd`` recorded on the
        # session during ``_spawn_tmux_repl``. We snapshot now (pre-
        # state-machine completion) for a stable read; the enqueue
        # happens after CONNECTED + worker startup below.
        _was_force_fresh_launch = self._last_launch_forced_fresh
        _had_prior_transcript_pre_spawn = self._last_launch_had_prior_transcript
        _restart_reason_snapshot = self._config.restart_reason

        # Spawn succeeded. Complete the appropriate in-flight transition.
        if cold_start_token is not None:
            # Cold-start: BOOTING → CONNECTED via BOOT_COMPLETE.
            await self._state_machine.transition_complete(
                cold_start_token,
                SessionState.CONNECTED,
                trigger=Trigger.BOOT_COMPLETE,
            )
        elif warm_wake_token is not None:
            # Warm-wake: RECONNECTING → CONNECTED via INTERNAL (the matrix
            # cell for the completion edge).
            await self._state_machine.transition_complete(
                warm_wake_token,
                SessionState.CONNECTED,
                trigger=Trigger.INTERNAL,
            )

        # NOTE: tailer startup moved into ``_spawn_tmux_repl`` (Pushok's
        # PR #496 round-2 Case 1' fix) so ``force_restart`` and
        # ``attempt_reconnect`` get the same composition. The REPL + tailer
        # come up as a unit; do not start the tailer here.

        # Ensure turn_done invariant: between dispatches, the event is
        # cleared. After a force_restart, the previous worker may have
        # set it just before dying; reset to the invariant baseline so
        # the first new dispatch's await blocks on THIS session's turns,
        # not a stale signal from the killed session.
        self._turn_done.clear()

        # Start the worker.
        if not self._worker_task or self._worker_task.done():
            self._worker_task = asyncio.create_task(self._message_worker())
        # Start the inflight watchdog (#560). Independent of the worker
        # so concurrent dispatch isn't bottlenecked behind a per-turn
        # ``_turn_done`` wait. Idle when ``_inflight_metas`` is empty.
        if not self._watchdog_task or self._watchdog_task.done():
            self._watchdog_task = asyncio.create_task(self._inflight_watchdog())

        # Fire resume-handle persistence callback (one-shot for tmux —
        # session name is stable from construction but the persistence
        # hook expects a "connected" signal).
        if self._on_resume_handle:
            try:
                await self._on_resume_handle(self.agent_name, self.resume_handle)
            except Exception as e:
                _log(f"tmux[{self.agent_name}]: resume_handle callback raised: {e}")

        # Wake-prompt assembly + enqueue (PR for #543, parent defect:
        # tmux had no wake-prompt path, so Saved State / current time /
        # active channels / ToolSearch reminder all silently dropped on
        # connect). Uses the shared ``build_wake_prompt`` builder so the
        # contract matches SDK exactly.
        #
        # Reason mapping (tmux-specific because tmux ``resume_handle``
        # is stable from construction and doesn't usefully discriminate
        # fresh-vs-resume, per Murzik's pointer):
        #   - ``force_fresh_context_once`` was honored      → CONTEXT_RESTART
        #   - ``restart_reason == "auto_restart"``          → AUTO_RESTART
        #   - prior transcript existed (warm reconnect)     → RESUME
        #   - else                                          → NEW_SESSION
        #
        # Delivery: ``_enqueue_internal_prompt`` with
        # ``wait_for_completion=False`` — the wake turn flows behind any
        # external work in queue order. The internal-prompt path skips
        # ``_inflight_meta`` and ``_response_callback`` (regression guard
        # against PR #496 round-1 Case 1 surfacing through this path).
        if _was_force_fresh_launch or _restart_reason_snapshot == "context_restart":
            _wake_reason = WakeReason.CONTEXT_RESTART
        elif _restart_reason_snapshot == "auto_restart":
            _wake_reason = WakeReason.AUTO_RESTART
        elif _had_prior_transcript_pre_spawn:
            _wake_reason = WakeReason.RESUME
        else:
            _wake_reason = WakeReason.NEW_SESSION

        # Clear restart_reason after consumption — matches SDK semantics.
        self._config.restart_reason = ""

        await self._enqueue_wake_prompt(_wake_reason)

        _log(
            f"tmux[{self.agent_name}]: connected, session={self._session_name}, "
            f"worker started, wake_reason={_wake_reason.value}"
        )

    async def _enqueue_wake_prompt(self, reason: WakeReason, *, front: bool = False) -> None:
        """Build + enqueue the orientation wake prompt for ``reason``
        (``wait_for_completion=False`` so it flows behind any queued
        external work, in queue order).

        Shared by ``connect()`` and ``force_restart()``. Before this was
        extracted, ``force_restart`` respawned the REPL but — unlike
        ``connect`` — never enqueued a wake prompt, so a watchdog-driven
        restart dropped the agent onto a blank session with no
        saved-state context (the "comes back idle / no anything"
        symptom Brad reported). Routing both paths through here keeps the
        re-prime behavior identical.

        ``front=True`` prepends the wake prompt at the queue HEAD ahead
        of any existing contents. ``force_restart`` uses this because the
        inflight watchdog requeues replay/backlog at the front of the
        queue before scheduling the restart; a trailing wake prompt would
        let the resumed REPL process user turns before orientation
        (Murzik #589 review). ``connect()`` uses the default tail enqueue
        — its bootstrap queue is empty so head == tail.

        The ``_skip_wake_prompt_for_tests`` seam short-circuits here so
        unit tests without a transcript-tailer simulation don't hang the
        worker on a never-completing wake turn.

        Enqueue failure is logged, never raised — a wake-prompt hiccup
        must not strand the session in CONNECTED-but-orientationless. It
        remains usable for external turns; the agent just lacks
        saved-state context until the next restart.
        """
        if self._skip_wake_prompt_for_tests:
            return
        # #591 — rebuild wake-context body with the freshly-computed
        # ``reason`` so the builder can gate the saved-state manifest
        # against the actual wake type (RESUME drops the bulk manifest
        # since ``claude --continue`` already loaded the conversation;
        # CONTEXT_RESTART/AUTO_RESTART/NEW_SESSION emit it). The static
        # ``self._config.wake_context`` was set at config-create time
        # (BEFORE the warm-vs-fresh decision is made) so reading it here
        # without rebuilding would re-emit a stale manifest on RESUME —
        # the exact symptom #591 was filed for. Falls back to the stored
        # body when no builder is wired (tests). Trailing positional
        # kwarg keeps legacy 1-arg builders working.
        snapshot = self._wake_context_delivery.snapshot()

        def _build_initial_prompt():
            wake_context_body = self._config.wake_context or ""
            snapshot.rendered_at = self._config.wake_context_rendered_at
            if self._config.wake_context_builder:
                started_at = time.time()
                try:
                    wake_context_body = self._config.wake_context_builder(
                        self.agent_name, reason
                    )
                    snapshot.rendered_at = started_at
                except TypeError:
                    pass
                except Exception as e:
                    _log(
                        f"tmux[{self.agent_name}]: wake context rebuild failed: {e} "
                        "— using stored body"
                    )
            wake_prompt = build_wake_prompt(
                WakePromptInput(
                    reason=reason,
                    context_body=wake_context_body,
                    timezone=self._config.timezone or "America/Los_Angeles",
                )
            )
            return wake_prompt

        wake_prompt = defer_wake(self._config, _build_initial_prompt)

        # #591 P1#2 (Murzik round-2): defer on_wake_delivered until actual
        # delivery, not enqueue success. #953 now makes that proof an exact
        # transcript turn-start receipt; a successful paste/Enter command is
        # not enough. Otherwise the cycle-gate could advance against a wake
        # that never reached the model, eating the directive on next RESUME.
        # The snapshot uses that same receipt even when activity logging has
        # no callback configured.
        def _wake_delivered_cb() -> None:
            snapshot.delivered()
            if self._config.on_wake_delivered:
                self._config.on_wake_delivered(self.agent_name, reason)

        try:
            await self._enqueue_internal_prompt(
                wake_prompt,
                reason=f"wake_{reason.value}",
                wait_for_completion=False,
                front=front,
                on_delivered=_wake_delivered_cb,
                verify_submission=True,
            )
        except Exception as e:
            _log(
                f"tmux[{self.agent_name}]: wake prompt enqueue failed: {e} "
                f"(reason={reason.value}) — session remains CONNECTED"
            )

    def _prepare_tmux_spawn(self) -> None:
        """Publish transport-specific state at the final spawn boundary."""
        if self._prepare_spawn_callback is not None:
            self._prepare_spawn_callback(self._config.working_dir)

    def _spawn_cleanup_state_dir(self) -> Path:
        registry_path = getattr(self._registry, "_db_path", "")
        if isinstance(registry_path, str) and registry_path:
            return Path(registry_path).resolve().parent
        return Path(self._config.working_dir or ".").resolve() / "data"

    def _spawn_cleanup_debt(self, *, site: str) -> _TmuxSpawnCleanupDebt:
        local_socket_path = self._tmux._local_socket_path()
        return _TmuxSpawnCleanupDebt(
            agent_name=self.agent_name,
            session_name=self._tmux.session_name,
            socket_name=self._tmux.socket_name,
            socket_path=str(local_socket_path) if local_socket_path is not None else "",
            tmux_binary=self._tmux.tmux_binary,
            runner=_tmux_cleanup_runner_spec(self._tmux._runner),
            site=site,
            created_at=time.time(),
        )

    def _spawn_cleanup_debt_path(self) -> Path:
        session_name = getattr(self._tmux, "session_name", self._session_name)
        if not isinstance(session_name, str):
            session_name = self._session_name
        identity_key = _tmux_spawn_cleanup_identity_key(
            agent_name=self.agent_name,
            session_name=session_name,
        )
        return (
            _tmux_spawn_cleanup_debt_dir(self._spawn_cleanup_state_dir())
            / f"{identity_key}.json"
        )

    async def _reap_retained_spawn_cleanup_debt(self) -> None:
        """Next-spawn preflight: resolve this agent's retained child first."""
        path = self._spawn_cleanup_debt_path()
        if not path.exists():
            return
        debt = _TmuxSpawnCleanupDebt.from_path(path)
        _log(
            f"ERROR tmux[{self.agent_name}]: retained spawn cleanup debt is "
            f"outstanding at next-spawn preflight ({path})"
        )
        current_runner = _tmux_cleanup_runner_spec(self._tmux._runner)
        current_socket_path = self._tmux._local_socket_path()
        if (
            debt.session_name == self._tmux.session_name
            and debt.socket_name == self._tmux.socket_name
            and debt.socket_path
            == (str(current_socket_path) if current_socket_path is not None else "")
            and debt.tmux_binary == self._tmux.tmux_binary
            and debt.runner == current_runner
        ):
            control = self._tmux
        else:
            control = production_tmux_control(
                debt.session_name,
                tmux_binary=debt.tmux_binary,
                socket_name=debt.socket_name,
                socket_path=debt.socket_path,
                command_runner=_tmux_cleanup_runner_from_spec(debt.runner),
                cleanup=True,
            )
        failure = await _strict_owned_tmux_cleanup(
            control,
            agent_name=debt.agent_name,
            action="next-spawn retained spawn cleanup",
        )
        if failure is not None:
            raise RuntimeError(f"{failure}; cleanup debt retained at {path}")
        _clear_tmux_spawn_cleanup_debt(path)

    async def _rollback_spawned_session(
        self, *, site: str, launch_env: tuple[CommandRunner, str, str] | None = None,
    ) -> str | None:
        """Strictly and boundedly roll back a possibly-created tmux session.

        A returned non-ok kill enters the same verification path as a raise:
        ``has_session() is False`` is the only clean fallback, while ``True``
        or an exception remains possibly-live and is retried. A successful
        kill is already positive proof because ``_TmuxControl.kill_session``
        only reduces a failed raw command to success after verifying absence.

        Cleanup runs in a shielded task so cancellation cannot strand the
        just-created REPL. The per-command and outer ceilings keep waiting for
        cleanup bounded while the caller preserves the original exception.
        Returns ``None`` when teardown is proven, otherwise a loud diagnostic
        that the caller must attach to the original exception.
        """

        # The spawn timeout also covers preparation before new-session.
        if self._preserve_tmux_on_startup_cleanup:
            return None

        debt_path: Path | None = None
        debt_persist_error: Exception | None = None
        try:
            debt_path = _persist_tmux_spawn_cleanup_debt(
                self._spawn_cleanup_state_dir(),
                self._spawn_cleanup_debt(site=site),
            )
        except Exception as exc:
            debt_persist_error = exc
            _log(
                f"ERROR tmux[{self.agent_name}]: could not persist spawn "
                f"cleanup debt before {site} rollback: {type(exc).__name__}: {exc}"
            )

        async def _cleanup() -> str | None:
            try:
                failure = await _strict_owned_tmux_cleanup(
                    self._tmux,
                    agent_name=self.agent_name,
                    action=f"spawn rollback at {site}",
                )
            finally:
                # The pane may have died before its interpreter consumed JSON.
                # Complete nonce cleanup after the kill attempt, even on failure.
                await _cleanup_launch_env(launch_env)
            if failure is None:
                if debt_path is not None:
                    try:
                        _clear_tmux_spawn_cleanup_debt(debt_path)
                    except Exception as exc:
                        _log(
                            f"ERROR tmux[{self.agent_name}]: teardown proved but "
                            f"cleanup debt clear failed at {debt_path}: "
                            f"{type(exc).__name__}: {exc}"
                        )
                return None
            if debt_path is not None:
                failure = f"{failure}; cleanup debt retained at {debt_path}"
                _log(
                    f"ERROR tmux[{self.agent_name}]: retained spawn cleanup "
                    f"debt remains outstanding at {debt_path}"
                )
            elif debt_persist_error is not None:
                failure = (
                    f"{failure}; cleanup debt persistence failed "
                    f"({type(debt_persist_error).__name__}: {debt_persist_error})"
                )
            return failure

        cleanup_task = asyncio.create_task(
            _cleanup(), name=f"tmux-spawn-rollback-{self.agent_name}"
        )
        while True:
            try:
                return await asyncio.shield(cleanup_task)
            except asyncio.CancelledError:
                # Preserve the exception that selected this rollback site.
                # A second cancellation cannot strand bounded cleanup.
                if cleanup_task.cancelled():
                    message = (
                        f"tmux[{self.agent_name}]: spawn rollback at {site} "
                        "cleanup task was cancelled; owned session is possibly live"
                    )
                    if debt_path is not None:
                        message = f"{message}; cleanup debt retained at {debt_path}"
                    _log(f"ERROR {message}")
                    return message
                continue

    @staticmethod
    def _annotate_spawn_rollback_failure(
        original: BaseException,
        rollback_failure: str | None,
    ) -> None:
        """Surface rollback uncertainty without replacing ``original``."""
        if rollback_failure is None:
            return
        original.add_note(rollback_failure)
        # Notes render in tracebacks; keep ordinary stringification loud too.
        if not original.args:
            original.args = (rollback_failure,)
        elif len(original.args) == 1 and isinstance(original.args[0], str):
            original.args = (f"{original.args[0]}; {rollback_failure}",)

    async def _probe_before_spawn(self) -> bool:
        """A restarting server can briefly return an empty session list."""
        # Another launcher can acquire the name while we wait. Mark the
        # attempt before any probe can time out or lose startup ownership.
        self._preserve_tmux_on_startup_cleanup = self.state == SessionState.BOOTING
        try:
            return await self._tmux.has_session()
        except _AmbiguousSessionAbsenceError:
            if self.state != SessionState.BOOTING:
                raise

        # Only the initial probe can identify a stale pane. A different
        # launcher may acquire this name during either wait.
        for delay in (1.0, 4.0):
            self._check_startup_owner()
            await _async_sleep(delay)
            self._check_startup_owner()
            if self.state != SessionState.BOOTING:
                raise RuntimeError("tmux cold start interrupted during probe backoff")
            try:
                present = await self._tmux.has_session()
            except _AmbiguousSessionAbsenceError as exc:
                last_error = exc
                continue
            if present:
                reason = "tmux session appeared during cold-start backoff"
                _log(f"ERROR tmux[{self.agent_name}] {reason}")
                raise _ColdStartProbeError(reason)
            return False

        _log(f"ERROR tmux[{self.agent_name}] cold-start probe failed: {last_error}")
        raise _ColdStartProbeExhaustedError(str(last_error)) from last_error

    async def _spawn_tmux_repl(self) -> None:
        """Spawn the tmux session and the in-pane claude REPL, then start
        the response tailer.

        Wrapped in cold-start timeout so a hung spawn fails to DEAD
        rather than parking the state machine indefinitely.

        Invariant (Pushok's PR #496 round-2 Case 1'): REPL + tailer come
        up as a unit — single source of truth for all callers (``connect``,
        ``force_restart``, ``attempt_reconnect``). Previously the tailer
        was started only by ``connect``, which left ``force_restart`` and
        ``attempt_reconnect`` with a dead tailer task → ``turn_done`` could
        never fire → worker timed out → another ``force_restart`` →
        death loop. Bundling here makes the contract structural rather
        than docstring-only.
        """
        self._check_startup_owner()
        refresh_policy = getattr(self._config, "disallowed_tools_refresh", None)
        if self._trace_transport_kind == "tmux_claude" and refresh_policy is not None:
            try:
                self._config.disallowed_tools = await run_settings_worker(refresh_policy)
            except Exception as exc:
                _log(
                    f"WARN settings deny policy refresh failed for tmux[{self.agent_name}] "
                    f"(using cached denies): {exc!r}"
                )
            self._check_startup_owner()
        cwd = self._config.working_dir or "."
        require_legacy_tmux_reaped(self.agent_name,
            setting_provider=getattr(self._registry, "get_setting", None),
            server_config=getattr(self._tmux, "server_config", None))
        # Ensure cwd exists — claude --continue needs it.
        Path(cwd).mkdir(parents=True, exist_ok=True)

        # #638 (review-confirmed critical): take ONE strict registry snapshot
        # and RE-SELECT the execution seam from it on EVERY spawn. Session
        # objects survive isolation_mode flips (PUT /agents tears nothing
        # down; reconnect/restart/auto-wake reuse this object), so a runner
        # fixed at construction silently launches a flipped-to-container
        # agent UNISOLATED on the host (or podman-wraps a flipped-to-local
        # one into a stopped container). strict=True: a registry failure
        # raises → BOOT_FAILED, never a quiet local fallback.
        container_agent = self._container_agent(strict=True)
        self._tmux.set_command_runner(self._select_command_runner(container_agent))
        launch_policy = self._launch_env_policy()
        policy_args = (
            {"launch_policy": launch_policy}
            if (launch_policy.mode == "enforce" or self._scrub_codex_headers
                or self._uses_claude_host_payload(launch_policy)) else {}
        )
        _log(
            f"tmux[{self.agent_name}]: claude_auth_mode={_claude_auth_mode(self.agent_name)} "
            f"container_agent={str(container_agent is not None).lower()}"
        )

        # Container agents: provision + start the container BEFORE any
        # `podman exec tmux …`. Deliberately OUTSIDE the 60s cold-start
        # umbrella below — this can include a multi-minute image pull and
        # runs under its own budget (see _ensure_container_started).
        await self._ensure_container_started(container_agent)
        self._check_startup_owner()

        # A prior spawn may have exhausted bounded rollback while its owned
        # child was still live or unobservable. That debt is durable precisely
        # because this session was never registered with the broker/watchdog.
        # Resolve it before the ordinary stale-session probe and before any new
        # spawn side effects; an unresolved record fails this spawn closed.
        await self._reap_retained_spawn_cleanup_debt()
        self._check_startup_owner()

        # If a stale session is left over from a previous daemon run (e.g.
        # crash without graceful disconnect), reap it. We're the cold-start
        # owner; reclaiming the name is safe. Ambiguous ``has-session`` and
        # non-ok kill results are failed preconditions: abort before env
        # construction, trust seeding, or the transport's spawn hook can
        # publish state for a child that will never launch.
        stale_session = await self._probe_before_spawn()
        self._check_startup_owner()
        if stale_session:
            _log(
                f"tmux[{self.agent_name}]: stale session {self._session_name} "
                f"found, reaping before fresh spawn"
            )
            kill_result = await self._tmux.kill_session()
            self._check_startup_owner()
            if not kill_result.ok:
                raise RuntimeError(
                    f"tmux[{self.agent_name}]: stale kill-session failed before "
                    f"spawn: rc={kill_result.returncode} "
                    f"stderr={kill_result.stderr.strip()!r}"
                )

        # Pre-seed Claude Code's first-run trust/bypass flags (#112) so a
        # FRESH REPL doesn't wedge on the "trust this folder?" / "Bypass
        # Permissions mode" gates that --dangerously-skip-permissions does
        # NOT auto-accept. Idempotent + best-effort: a failure here must
        # never block the spawn (worst case is the pre-existing wedge, not
        # a regression). Resolve the config path against the effective env
        # the launched child receives (captured base plus explicit payload).
        # Local agents seed the host's ~/.claude.json here. A container
        # agent's trust file is seeded in-container via `podman exec` inside
        # ``_spawn()`` below (the container is running by now).
        if container_agent is None:
            try:
                effective_env = dict(os.environ)
                if launch_policy.clean:
                    effective_env = {
                        k: v for k, v in effective_env.items()
                        if tmux_launch_env_loader.is_base_name(k)
                    }
                effective_env.update(self._build_repl_env(
                    **policy_args,
                    **({"report_shadow": False} if (
                        self._scrub_codex_headers or self._uses_claude_host_payload(launch_policy)
                    ) else {}),
                ))
                config = getattr(self._tmux, "server_config", None)
                if isinstance(config, tmux_server_env.ServerConfig):
                    effective_env["HOME"] = config.client_env["HOME"]
                cfg_path = _resolve_claude_config_path(effective_env)
                if _seed_claude_trust_file(cfg_path, cwd):
                    _log(
                        f"tmux[{self.agent_name}]: pre-seeded claude trust flags "
                        f"in {cfg_path} for project {cwd}"
                    )
            except Exception as e:
                _log(
                    f"tmux[{self.agent_name}]: claude trust pre-seed failed "
                    f"(non-fatal): {e}"
                )
        else:
            # Container agent: bootstrap Claude credentials into its
            # host-visible CLAUDE_CONFIG_DIR (one-time, best-effort) so the
            # in-container REPL starts authenticated. Host-side file copy —
            # no container required, so it runs before ensure_started.
            self._seed_container_claude_creds()

        # Project policy stays per-agent even when the user config is shared.
        if self._trace_transport_kind == "tmux_claude":
            try:
                await run_settings_worker(
                    _seed_claude_denied_tools,
                    self.agent_name, cwd, self._config.disallowed_tools,
                )
            except Exception as e:
                _log(
                    f"WARN settings deny seed failed for tmux[{self.agent_name}] "
                    f"(non-fatal): {e}"
                )
            self._check_startup_owner()

        # Pulse-v2 idle-prompt gate (task #92) re-arms on every fresh
        # spawn. The new REPL hasn't responded to anything yet, so the
        # next ``_deliver_turn`` must wait for its idle prompt before
        # pasting — even if a prior REPL on this session object had
        # ``_has_completed_turn = True``. force_restart / attempt_reconnect
        # both flow through here, so this is the structural reset point.
        self._has_completed_turn = False
        # The previous pane's Stop hook can still report. Reset before the
        # process starts, so a bind that beats ``_start_tailer`` is kept.
        self._harness_report = None
        self._pane_session_id = ""
        # A deferred live /effort armed against the PREVIOUS REPL is moot:
        # the fresh launch carries the stashed override via --effort, and
        # typing into the new pane's splash phase would get eaten anyway.
        self._pending_live_effort = None

        # Transport-specific state publication belongs after every teardown
        # precondition and immediately before command/env construction. The
        # Claude publishes a missing prompt here; Codex overrides the hook
        # with its own existing publication policy.
        self._prepare_tmux_spawn()

        # Build the in-pane command. ``claude --continue`` resumes the
        # most-recent transcript for ``cwd``; falls back to fresh session
        # if none exists.
        claude_cmd = self._build_claude_cmd()
        env = self._build_repl_env(**policy_args)
        claude_cmd = self._wrap_launch_command(claude_cmd, env, launch_policy)

        launch_env = None

        def _before_dispatch() -> None:
            # Even a cancelled dispatch may have created a child.
            self._preserve_tmux_on_startup_cleanup = False

        def _on_dispatch_result(result: TmuxCommandResult) -> None:
            # A peer can claim the name during staging. Only tmux's
            # explicit refusal proves this dispatch created no child.
            if (
                result.returncode == 1
                and result.stderr.strip() == f"duplicate session: {self._tmux.session_name}"
            ):
                self._preserve_tmux_on_startup_cleanup = True

        async def _spawn():
            nonlocal launch_env
            # Container is up (started above, outside this umbrella): seed its
            # trust file and home-volume credentials (via `podman exec`)
            # before the REPL launches. No-ops for local agents.
            self._check_startup_owner()
            await self._seed_container_trust(cwd)
            self._check_startup_owner()
            await self._seed_container_home_creds()
            self._check_startup_owner()
            # The new process can create its transcript before tailer startup.
            # Snapshot only history that exists before process creation.
            self._prelaunch_transcripts = (
                frozenset(path for path, _ in self._transcript_candidates())
                if not self._last_launch_used_continue
                else frozenset()
            )
            self._transcript_discovery_floor = (
                time.time()
                if self._last_launch_forced_fresh and self._trace_transport_kind == "tmux_claude"
                else 0.0
            )
            if isinstance(self._tailer, TmuxTranscriptTailer):
                if self._last_launch_forced_fresh:
                    self._tailer.retire_binding(
                        _PLACEHOLDER_TRANSCRIPT_PATH,
                        discovery_floor=self._transcript_discovery_floor,
                    )
                else:
                    self._tailer.set_discovery_floor(0.0)
            options = launch_policy.spawn_options(env)
            if self._scrub_codex_headers or self._uses_claude_host_payload(launch_policy):
                options["codex_headers"] = True
            if self._preserve_tmux_on_startup_cleanup:
                options["before_dispatch"] = _before_dispatch
                options["on_dispatch_result"] = _on_dispatch_result
            # Stamp before process creation so even an immediate current-
            # session hook POST is correctly considered fresh.
            session_started_at = time.time()
            result = await self._tmux.new_session(
                cwd=cwd, command=claude_cmd, env=env, **options,
            )
            launch_env = result.launch_env
            if not result.ok:
                raise RuntimeError(
                    f"tmux new-session failed: rc={result.returncode} "
                    f"stderr={result.stderr.strip()!r}"
                )
            self._current_session_started_at = session_started_at
            self._scheduler_paste_session_id = uuid.uuid4().hex
            # The frozen-value tracker is scoped to the CURRENT tmux process.
            # Keep restart pacing on the retained TmuxSession instance, but
            # never compare the replacement process against the old process's
            # observation window.
            self._watchdog_frozen_live_status = None

        current_task = asyncio.current_task()
        cancel_requests_before_spawn = (
            current_task.cancelling() if current_task is not None else 0
        )
        try:
            # Python 3.11's wait_for() can consume an accepted caller
            # cancellation when its inner task has completed but its waiter has
            # not resumed yet (tasks.py's ``if fut.done(): return fut.result()``
            # branch). A task-local timeout context removes that inner-task
            # completion race. The residual cancel-count check also covers a
            # cancellation requested synchronously at the final _spawn await,
            # before the task has another suspension point at which to inject
            # CancelledError.
            async with asyncio.timeout(_COLD_START_TIMEOUT_SEC):
                await _spawn()
                self._check_startup_owner()
            if (
                current_task is not None
                and current_task.cancelling() > cancel_requests_before_spawn
            ):
                raise asyncio.CancelledError
        except asyncio.TimeoutError as exc:
            rollback_failure = await self._rollback_spawned_session(
                site="cold-start timeout", launch_env=launch_env,
            )
            message = (
                f"tmux[{self.agent_name}]: cold-start timed out after "
                f"{_COLD_START_TIMEOUT_SEC}s"
            )
            if rollback_failure is not None:
                message = f"{message}; {rollback_failure}"
            raise RuntimeError(message) from exc
        except asyncio.CancelledError as exc:
            rollback_failure = await self._rollback_spawned_session(
                site="cold-start cancellation", launch_env=launch_env,
            )
            self._annotate_spawn_rollback_failure(exc, rollback_failure)
            raise

        # ``tmux new-session -d`` only proves that tmux launched the in-pane
        # command. The command can then fail fast (bad CLI flag, auth error,
        # rejected model, and so on), causing tmux to auto-reap the detached
        # session after ``new-session`` has already returned 0. Without this
        # delayed check the transport proceeds to CONNECTED against no REPL.
        try:
            await _async_sleep(_POST_SPAWN_LIVENESS_DELAY_SEC)
            if not await self._tmux.has_session():
                raise RuntimeError(
                    f"tmux[{self.agent_name}]: session died immediately after "
                    "spawn; the in-pane command exited before the REPL became "
                    "available (inspect in-pane startup and authentication errors)"
                )
        except BaseException as exc:
            # ``new-session`` already succeeded, so cancellation during the
            # delay or an exception from the liveness probe can otherwise
            # leave a live tmux REPL unmanaged while the caller transitions
            # the Python state machine to DEAD. Strict rollback stays bounded
            # and preserves the original failure (including CancelledError).
            rollback_failure = await self._rollback_spawned_session(
                site="post-spawn liveness", launch_env=launch_env,
            )
            self._annotate_spawn_rollback_failure(exc, rollback_failure)
            raise

        # NOTE: ``force_fresh_context_once`` consumption is deferred to
        # the end of this method (after tailer startup also succeeds),
        # NOT here — see the load-bearing comment at the consume site
        # below for the full rationale (Murzik #545 follow-up round 2).

        # REPL is up — bring up the response capture pipeline (PR8b).
        # Kept OUTSIDE the cold-start timeout so tailer construction
        # (which stats the project dir to guess the transcript path)
        # can't get killed mid-flight and leave a partial state. On
        # tailer-start failure we roll back the spawn — the REPL is
        # unusable without response capture, and callers expect the
        # symmetric "spawn raised → caller transitions DEAD" semantics.
        try:
            self._check_startup_owner()
            await self._start_tailer()
            self._check_startup_owner()
        except BaseException as exc:
            # Murzik's PR #496 round-3 cleanup-hole fix: if _start_tailer
            # raises AFTER constructing self._tailer but before/during
            # the await on start(), we'd otherwise transition DEAD with
            # a live orphan tailer instance. Stop the partial tailer +
            # null the slot before re-raising, so the caller sees a
            # clean state. Symmetric with the tmux kill below.
            try:
                await self._stop_tailer()
            except BaseException:
                pass
            self._tailer = None
            rollback_failure = await self._rollback_spawned_session(
                site="tailer-start failure", launch_env=launch_env,
            )
            self._annotate_spawn_rollback_failure(exc, rollback_failure)
            raise

        self._wake_owner_alerted = False
        if self._wake_launch_history is not None:
            self._wake_launch_history.record_spawn()

        # REPL + tailer are both up as a unit — NOW it's safe to
        # consume the one-shot ``force_fresh_context_once`` flag
        # (Murzik #545 follow-up round 2). Clearing earlier (right
        # after ``_spawn()`` returned) would still lose the fresh-
        # context guarantee on retry if tailer startup then failed
        # and rolled back the whole launch. The invariant pinned here:
        # the flag remains set until launch (REPL + tailer) succeeds
        # as a complete unit.
        if self._last_launch_force_fresh_once:
            self._config.force_fresh_context_once = False
            self._fresh_context_respawn_epoch_seq += 1
            self._fresh_context_respawn_epoch = self._fresh_context_respawn_epoch_seq
            self._fresh_context_respawn_grace_until = (
                time.monotonic() + FRESH_CONTEXT_RESPAWN_GRACE_SEC
            )
            _log(
                f"tmux[{self.agent_name}]: armed post-fresh respawn grace "
                f"for {FRESH_CONTEXT_RESPAWN_GRACE_SEC:.0f}s"
            )

        # A new conversation has no current usage snapshot. Keep cumulative
        # usage intact; resume launches retain their snapshot and latches.
        if self._last_launch_forced_fresh:
            self.usage.last_usage = {}
            self._restart_nudge_fired = False
            self._soft_nudge_fired = False

        # Auth-relay (#205): if enabled + configured, start a flag-gated
        # background watcher that detects the claude OAuth login wall and relays
        # it to the owner. The normal path is byte-identical when off. Cancel a
        # watcher left over from a prior spawn on this reused session object.
        if _auth_relay.enabled() and _auth_relay.configured:
            prev = self._auth_watcher_task
            if prev is not None and not prev.done():
                prev.cancel()
            self._auth_watcher_task = asyncio.create_task(
                self._watch_for_oauth_url()
            )

    async def _watch_for_oauth_url(self) -> None:
        """Watch the pane for the claude OAuth login wall and relay it (#205).

        Flag-gated; started at the end of ``_spawn_tmux_repl`` only when the
        auth relay is enabled + configured. Pure read-only observation
        (``capture_pane``) — it never pastes a turn, so the inflight watchdog
        never sees an aging head and the session stays CONNECTED for as long as
        the owner needs to reply. Bounded to a short window after spawn: the
        wall (if any) appears within seconds; if it never shows, the session
        authenticated normally and the watcher exits.
        """
        deadline = time.monotonic() + _AUTH_WALL_DETECT_WINDOW_SEC
        try:
            while time.monotonic() < deadline:
                if self.state != SessionState.CONNECTED:
                    return
                res = await self._tmux.capture_pane(lines=40, join=True)
                text = res.stdout if res.ok and res.stdout else ""
                url = extract_relay_oauth_url(text)
                if url:
                    await self._relay_login_and_inject(url)
                    return
                await asyncio.sleep(_AUTH_WALL_POLL_SEC)
        except asyncio.CancelledError:
            raise
        except Exception as e:
            _log(
                f"tmux[{self.agent_name}]: auth-relay watcher error "
                f"(non-fatal): {e}"
            )

    async def _relay_login_and_inject(self, url: str) -> None:
        """Relay the OAuth URL to the owner, await the code, inject it (#205).

        Never logs the code. On success notifies the owner the agent is signed
        in; on a rejected code or relay timeout, tells them to restart.
        """
        _log(
            f"tmux[{self.agent_name}]: claude OAuth login wall detected — "
            f"relaying sign-in link to owner"
        )
        try:
            code = await _auth_relay.open(self.agent_name, url)
        except asyncio.TimeoutError:
            _log(f"tmux[{self.agent_name}]: auth relay expired before a code arrived")
            return
        except Exception as e:
            _log(f"tmux[{self.agent_name}]: auth relay failed (non-fatal): {e}")
            return

        # Inject the owner-supplied code via bracketed paste (never logged).
        await self._tmux.paste_text(code, enter=True)
        _log(f"tmux[{self.agent_name}]: injected owner-supplied auth code")

        # Give claude a moment to complete login, then confirm the wall cleared.
        await asyncio.sleep(_AUTH_LOGIN_SETTLE_SEC)
        try:
            res = await self._tmux.capture_pane(lines=40, join=True)
            text = res.stdout if res.ok and res.stdout else ""
        except Exception:
            text = ""
        if looks_like_login_wall(text):
            _log(
                f"tmux[{self.agent_name}]: login wall still present after code "
                f"— likely rejected"
            )
            await _auth_relay.notify_owner(
                self.agent_name,
                f'That code did not complete the sign-in for "{self.agent_name}". '
                f"Restart the session to try again.",
            )
        else:
            _log(f"tmux[{self.agent_name}]: claude sign-in completed")
            await _auth_relay.notify_owner(
                self.agent_name,
                f'Agent "{self.agent_name}" is signed in to Claude.',
            )

    def _build_claude_cmd(self) -> str:
        """Build the in-pane ``claude`` invocation as a single shell string.

        Returned as a string (not a list) because tmux invokes it via the
        user's shell. Components are individually quoted with
        ``shlex.quote`` to defend against agent-name / config injection.

        ``--continue`` is gated on a prior transcript existing for this
        agent's cwd (issue #511). Otherwise the Claude CLI exits 1
        ("no conversation found to continue"), the detached tmux session
        is auto-reaped on command exit, and the Python state machine ends
        up CONNECTED against a dead REPL. Cold-starting a fresh agent
        must fall through to ``claude`` (no ``--continue``) so a new
        transcript is created on the first turn; subsequent reconnects
        will find that transcript and resume normally.

        **Fresh-context suppression** (PR for #543): callers that need
        to force a fresh conversation (e.g. ``/streaming/restart``,
        ``context_restart`` MCP tool) set
        ``config.force_fresh_context_once = True``. This launch will
        skip ``--continue`` even when a prior transcript exists,
        producing a fresh Claude Code session. The flag is one-shot —
        consumed only after the complete REPL + tailer boot succeeds.
        That successful boot also arms a bounded grace period: subsequent
        respawns remain fresh until the replacement's first completed turn
        (or grace expiry), so a delayed warm wake cannot resume the stale
        pre-restart transcript. This is a separate contract from
        ``restart_reason``, which controls the wake-prompt TEXT; coupling
        them was the root cause of #543 (tmux context_restart silently
        resumed the old transcript because we only checked transcript
        existence).
        """
        # Resolve launch mode. The flag is one-shot ("next launch only,"
        # not "every launch from now on") but consumption happens in
        # ``_spawn_tmux_repl`` AFTER ``_spawn()`` returns successfully —
        # NOT here. Why: Murzik's #545 review caught that consuming the
        # flag during command-build means a failed spawn + retry would
        # silently lose the fresh-context guarantee and resume with
        # ``--continue`` while still emitting context_restart wake copy.
        # By deferring the consume, a retry sees the flag still set
        # and honors it again. See ``_spawn_tmux_repl`` for the clear.
        force_fresh_once = bool(
            getattr(self._config, "force_fresh_context_once", False)
        )
        in_fresh_grace = (
            time.monotonic() < self._fresh_context_respawn_grace_until
        )
        force_fresh = force_fresh_once or in_fresh_grace
        has_prior = self._has_prior_transcript()
        use_continue = has_prior and not force_fresh

        # Record launch mode on the session so ``connect()`` can derive
        # the wake reason post-spawn (force_fresh / restart_reason both
        # influence orientation copy). Read-only afterward.
        self._last_launch_used_continue = use_continue
        self._last_launch_forced_fresh = force_fresh
        self._last_launch_had_prior_transcript = has_prior
        self._last_launch_force_fresh_once = force_fresh_once
        self._last_launch_in_fresh_grace = in_fresh_grace

        parts = ["claude"]
        if use_continue:
            parts.append("--continue")
        parts.append("--dangerously-skip-permissions")
        # Optional model override.
        if self._config.model:
            parts.extend(["--model", self._config.model])
        # Answers a turn when the main model is overloaded or unavailable. The
        # next turn, and every launch, goes back to --model.
        fallback_model = resolve_fallback_model(
            self._config.fallback_model, self._config.model, runtime=self._config.runtime,
            provider_url=self._config.provider_url, provider_key=self._config.provider_key,
        )
        if fallback_model:
            parts.extend(["--fallback-model", fallback_model])
        # Thinking effort (#151). tmux historically never passed --effort, so a
        # configured effort was only hook-detected, never actually applied.
        # Pass the flag for EVERY resolved level — including medium. The CLI
        # persists the last interactive /effort choice per project dir, so a
        # flagless launch inherits whatever the previous session ran at; an
        # explicit medium config must not boot at a stale xhigh. ultracode
        # resolves to xhigh because the CLI flag rejects the literal
        # "ultracode" (it's only reachable via interactive /effort); the
        # workflow-orchestration half is carried by ULTRACODE_DIRECTIVE in
        # the system prompt.
        cli_effort = resolve_cli_effort(self.effective_effort)
        if cli_effort and cli_effort != "auto":
            parts.extend(["--effort", cli_effort])

        # Claude Code 2.1.215 does not reliably discover project or local-scope
        # MCP configuration when the daemon launches its tmux REPL. Pass the
        # agent workspace config explicitly when present so both fresh and
        # ``--continue`` launches retain Pinky's MCP tools. Deliberately omit
        # ``--strict-mcp-config``: desktop-provided servers must remain active.
        mcp_config = Path(self._config.working_dir or ".") / ".mcp.json"
        if mcp_config.is_file():
            parts.extend(["--mcp-config", str(mcp_config)])

        # #151 native ultracode activation. ultracode boots at --effort xhigh
        # (above) because the CLI flag rejects the literal "ultracode". The
        # real tier — xhigh + the CLI's own standing dynamic-workflow
        # system-reminder — is reachable ONLY via the interactive
        # ``/effort ultracode``. Arm a one-shot for ``_deliver_turn``. #953
        # applies it before a non-wake first prompt, but defers it until the
        # verified idle boundary when the first prompt is a wake (slash-command
        # state immediately before the live loss is an explicit interferer).
        # FRESH launches only:
        # a ``--continue`` reconnect already carries conversation context,
        # where ``/effort`` trips the mid-session "Change effort level?"
        # confirmation (the prompt-cache full re-read). On a fresh spawn the
        # input area is empty, so the CLI sets effort silently. Re-armed every
        # build so a failed-spawn retry doesn't lose the activation;
        # ULTRACODE_DIRECTIVE remains the fallback if the keystroke send fails
        # or on a CLI predating native ultracode.
        self._native_ultracode_pending = (not use_continue) and is_ultracode(
            self.effective_effort
        )

        cmd = " ".join(shlex.quote(p) for p in parts)

        # Instrumentation: typed launch-mode log so validation tooling
        # can grep for `claude_cmd_mode=fresh` after a context_restart
        # to confirm the suppress-continue contract held.
        _log(
            f"tmux[{self.agent_name}]: claude_cmd_built "
            f"mode={'continue' if use_continue else 'fresh'} "
            f"force_fresh={force_fresh} "
            f"fresh_grace={in_fresh_grace} "
            f"prior_transcript={has_prior} "
            f"fallback_model={fallback_model or 'none'}"
        )
        return cmd

    def _forward_oauth_enabled(self) -> bool:
        """Whether static OAuth-token forwarding is enabled (#780).

        Flag-gated (``PINKY_FORWARD_OAUTH_TOKEN``, default OFF) for staged
        rollout/soak. This is the operator's *intent* signal: when ON, the
        fleet is meant to authenticate via a long-lived static token, so the
        refresh-prone ``.credentials.json`` container seed is suppressed
        REGARDLESS of whether the token is currently set — a misconfig (flag
        on, token missing) must fail CLOSED (a loud login wall) rather than
        silently fall back to the shared refresh-token file (Murzik #781 P2).
        """
        return _claude_forward_oauth_enabled()

    def _static_oauth_token(self) -> str:
        """The long-lived ``CLAUDE_CODE_OAUTH_TOKEN`` to inject into this
        session's env, or ``""`` when forwarding is inactive/withheld (#780).

        A ``claude setup-token`` token (``sk-ant-oat01-…``, ~1yr, NEVER
        refreshed) authenticates without ever touching the single-use OAuth
        refresh token in ``.credentials.json`` — eliminating the shared-creds
        refresh race that de-auths a fleet on concurrent cold-start. The #777
        cold-start serialization only narrows that window; the in-REPL refresh
        still races, so a static token is the durable fix.

        Withheld for custom-provider agents — keyed on ``provider_url`` OR
        ``provider_key`` (Murzik #781 P1): provider resolution can yield
        ``(url, "", model)`` (a non-default base URL with an EMPTY key), and a
        first-party Claude subscription token must NEVER be presented to a
        gateway / custom base URL, even when no key is set.
        """
        if not self._forward_oauth_enabled():
            return ""
        if (self._config.provider_url or "").strip() or self._config.provider_key:
            return ""
        return os.environ.get("CLAUDE_CODE_OAUTH_TOKEN", "").strip()

    def _dedicated_config_dir(self) -> str:
        """The dedicated CLAUDE_CONFIG_DIR for a LOCAL agent that opted into
        its own Claude account via ``dedicated_config_dir``, else ``""``.

        Read from the REGISTRY (mirrors ``_container_agent``): isolation-
        adjacent flags live on the Agent record, not the per-session
        StreamingSessionConfig. A registry hiccup falls back to the shared
        ~/.claude (fail-safe: a read-side error must not wedge a session).

        LOCAL-only (#550/Picard): a container agent already runs with its own
        CLAUDE_CONFIG_DIR (``container_config_dir``), so the flag is a no-op
        there — we gate on ``isolation_mode`` being local/unset. Requires an
        absolute working_dir (the path is ``<working_dir>/.claude-local``); a
        relative/empty cwd can't anchor a stable config dir, so we withhold it
        and fall back to the shared ~/.claude (current behavior)."""
        if not self._registry or not self.agent_name:
            return ""
        try:
            agent = self._registry.get(self.agent_name)
        except Exception:
            return ""
        if not agent or not getattr(agent, "dedicated_config_dir", False):
            return ""
        if getattr(agent, "isolation_mode", "local") not in ("", "local"):
            return ""
        wd = (self._config.working_dir or "").strip()
        if not wd or not Path(wd).is_absolute():
            return ""
        from pinky_daemon.provisioning import local_config_dir

        return local_config_dir(wd)

    def _launch_env_policy(self) -> isolated_launch_env.LaunchPolicy:
        return isolated_launch_env.capture_policy(
            agent_name=self.agent_name, registry=self._registry,
            status_lookup=self._isolation_status, log=_log,
            minimum_shadow=(
                self._trace_transport_kind == "tmux_claude"
                and type(self._tmux._runner) is LocalCommandRunner
            ),
        )

    def _wrap_launch_command(
        self, command: str, env: dict[str, str], policy: isolated_launch_env.LaunchPolicy,
    ) -> str:
        # Only the Claude host payload uses inherited-authority removal here.
        if self._uses_claude_host_payload(policy):
            return _claude_host_command(command, env)
        return command

    def _uses_claude_host_payload(self, policy: isolated_launch_env.LaunchPolicy) -> bool:
        return (
            self._trace_transport_kind == "tmux_claude"
            and type(self._tmux._runner) is LocalCommandRunner
            and not policy.clean
        )

    def _build_repl_env(
        self, *, launch_policy: isolated_launch_env.LaunchPolicy | None = None,
        report_shadow: bool = True,
    ) -> dict[str, str]:
        """Env vars injected into the tmux session.

        Mirrors StreamingSession's ``provider_env`` shape so hook scripts
        (e.g. ``hook_verify_effort.py``) see the same signals on both
        backends.

        Local non-clean hosts receive only their resolved signing identity.
        Hooks without a provisioned per-agent key can no-op; global authority
        is never a fallback on that path. Other runners retain their existing
        identity contract.
        """
        launch_policy = launch_policy or self._launch_env_policy()
        host_payload = self._uses_claude_host_payload(launch_policy)
        env: dict[str, str] = {}
        host_auth = None
        if self._uses_claude_host_payload(launch_policy):
            host_auth = _claude_host_auth_env(
                provider_url=self._config.provider_url or "", provider_key=self._config.provider_key or "",
                forward_oauth=self._forward_oauth_enabled(),
            )
            env = dict(host_auth)
            # These remain controlled by the existing account/forwarding guards.
            env.pop("CLAUDE_CODE_OAUTH_TOKEN", None)
            env.pop("CLAUDE_CONFIG_DIR", None)
            if self._config.provider_url or self._config.provider_key:
                for name in ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_BASE_URL"):
                    env.pop(name, None)
        if self._config.provider_url:
            env["ANTHROPIC_BASE_URL"] = self._config.provider_url
        if self._config.provider_key:
            env["ANTHROPIC_API_KEY"] = self._config.provider_key
            env["ANTHROPIC_AUTH_TOKEN"] = self._config.provider_key
        # Per-agent dedicated Claude account (#550/Picard): a LOCAL agent that
        # opted into ``dedicated_config_dir`` runs with its OWN CLAUDE_CONFIG_DIR
        # (<working_dir>/.claude-local) so it holds its own OAuth login instead
        # of sharing the daemon user's ~/.claude. Empty for every other agent
        # (shared ~/.claude — unchanged). Guarded LOCAL-only inside the helper.
        dedicated_config_dir = self._dedicated_config_dir()
        if dedicated_config_dir:
            env["CLAUDE_CONFIG_DIR"] = dedicated_config_dir
        elif (container_agent := self._container_agent()) is not None:
            from pinky_daemon.provisioning import ContainerNames, container_runtime_config_dir

            names = ContainerNames.for_agent(container_agent.name)
            config_dir = container_runtime_config_dir(
                getattr(container_agent, "working_dir", None), names.config_dir,
            )
            env["CLAUDE_CONFIG_DIR"] = config_dir
            if config_dir == names.config_dir:
                _log(
                    f"tmux[{self.agent_name}]: WARNING working_dir not absolute; "
                    f"using container home config dir: {config_dir}"
                )
        # Static OAuth token forwarding (#780): inject a long-lived, never-
        # refreshed CLAUDE_CODE_OAUTH_TOKEN so claude authenticates with it
        # instead of the single-use refresh token in .credentials.json (no
        # refresh ⇒ no shared-creds de-auth race). ESSENTIAL for container
        # agents — their isolated env does NOT inherit the daemon env, so
        # without explicit delivery the token never reaches them; local tmux agents get
        # it via tmux-server inheritance, but forwarding makes it explicit and
        # uniform. Flag-gated + provider-guarded inside _static_oauth_token.
        #
        # SHADOWED-EMPTY for a dedicated_config_dir agent (#557/Picard, caught in
        # Murzik review): injecting the SHARED fleet token would authenticate it
        # as the shared account regardless of its private config dir, defeating
        # the whole point of the flag. But simply OMITTING the key here is a
        # NO-OP — tmux ``new-session`` inherits the tmux SERVER's global
        # environment, which already carries the daemon user's shared
        # CLAUDE_CODE_OAUTH_TOKEN, so the dedicated session would still see it
        # via inheritance. We must instead pass ``-e CLAUDE_CODE_OAUTH_TOKEN=``
        # (EMPTY) to SHADOW the inherited global with an empty value: empty ⇒
        # claude does not authenticate with it and falls back to the login in
        # this agent's CLAUDE_CONFIG_DIR (.claude-local, populated by a manual
        # `claude /login`). Verified end-to-end on CC 2.1.226 + real tmux.
        oauth_token = self._static_oauth_token()
        if host_auth is not None and "CLAUDE_CODE_OAUTH_TOKEN" not in host_auth:
            oauth_token = ""
        if dedicated_config_dir:
            env["CLAUDE_CODE_OAUTH_TOKEN"] = ""
        elif oauth_token:
            env["CLAUDE_CODE_OAUTH_TOKEN"] = oauth_token
        if launch_policy.clean and not (self._config.provider_url or self._config.provider_key):
            for key in ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_BASE_URL"):
                if key in os.environ:
                    env.setdefault(key, os.environ[key])
            if not dedicated_config_dir and "CLAUDE_CODE_OAUTH_TOKEN" in os.environ:
                env["CLAUDE_CODE_OAUTH_TOKEN"] = os.environ["CLAUDE_CODE_OAUTH_TOKEN"]
        if self.agent_name:
            env["PINKY_AGENT_NAME"] = self.agent_name
        env[_TMUX_TRANSCRIPT_BIND_MARKER_ENV] = _TMUX_TRANSCRIPT_BIND_MARKER_VALUE
        env.update(claude_session_env.build_env(pane=True))
        env["CLAUDE_CODE_ENABLE_PROMPT_SUGGESTION"] = "false"
        # Surface the RESOLVED effort (#151): the drift hook compares this to
        # the runtime $CLAUDE_EFFORT, which reports xhigh under ultracode — so
        # expect xhigh, not the literal "ultracode", to avoid false drift.
        effort = resolve_cli_effort(self.effective_effort)
        policy_mode = os.environ.get("PINKY_TOOL_POLICY", "off")
        try:
            policy_agent = self._registry.get(self.agent_name) if self._registry and self.agent_name else None
            policy_flag = getattr(policy_agent, "tool_policy_enabled", None)
            if policy_flag is False:
                policy_mode = "off"
            elif policy_flag is not True:
                raise ValueError("agent policy flag is unknown")
        except Exception as exc:
            # A cache miss must consult server authority instead of disarming.
            _log(f"WARNING tool policy flag lookup failed for {self.agent_name}: {exc}; "
                 f"exporting armed, server-authoritative (configured mode={policy_mode})")
        env["PINKY_TOOL_POLICY"] = policy_mode
        if effort:
            env["PINKY_EXPECTED_EFFORT"] = effort
        if self._config.strict_effort_enforcement:
            env["PINKY_STRICT_EFFORT"] = "1"
        # PINKY_AGENT_KEY (#623 increment 2) — this agent's per-agent signing
        # key. Provisioned so hook scripts running in this tmux session sign
        # internal requests with a non-forgeable identity. Lookup guarded like
        # _restart_threshold_pct — a registry hiccup must not break session env.
        agent_key = ""
        if launch_policy.mode == "enforce" or host_payload:
            agent_key = launch_policy.agent_key
        elif self._registry and self.agent_name:
            try:
                agent_key = (self._registry.get_signing_key(self.agent_name) or "").strip()
            except Exception:
                agent_key = ""
        if agent_key:
            env["PINKY_AGENT_KEY"] = agent_key

        # Container agents (#638): every PinkyBot hook script POSTs to the
        # daemon at PINKY_DAEMON_URL (default http://localhost:8888) — but
        # inside the container netns, localhost is the CONTAINER, so without
        # this the whole hook fleet (Stop-hook wakes, SessionStart transcript
        # reporting, live status, tool telemetry) silently no-ops and the
        # response pipeline never fires. host.containers.internal is wired
        # via --add-host at container create (ContainerProvisioner).
        if self._container_agent() is not None:
            env["PINKY_DAEMON_URL"] = os.environ.get(
                "PINKY_CONTAINER_DAEMON_URL", "http://host.containers.internal:8888"
            )

        # Local non-clean Claude hosts never receive daemon-wide authority.
        # Other runners retain the legacy isolation-sensitive contract here:
        # proven non-isolated, or unknown without a scoped key, may use the
        # global fallback. Their policy rollout is separate from host cleanup.
        secret = os.environ.get("PINKY_SESSION_SECRET", "").strip()
        status = (
            launch_policy.status if launch_policy.mode == "enforce" or host_payload
            else self._isolation_status()
        )
        if status == "isolated":
            if agent_key:
                _log(
                    f"tmux[{self.agent_name}]: isolated launch identity configured"
                )
            else:
                _log(
                    f"tmux[{self.agent_name}]: ERROR isolated agent has no per-agent "
                    f"signing key; provision a key for scoped signing"
                )
        elif status == "unknown" and agent_key and secret:
            _log(
                f"tmux[{self.agent_name}]: isolation status unknown but per-agent "
                f"key present — scoped identity configured"
            )
        elif secret and not host_payload:
            env["PINKY_SESSION_SECRET"] = secret

        if host_payload:
            controls = _claude_daemon_controls(tmux_launch_env.ambient_env(os.environ.items(), _log))
            env = {**controls, **launch_env_authority.filter_env(env)}
            if not agent_key:
                _log(f"tmux[{self.agent_name}]: launch signing key unavailable; status={status}")
        if report_shadow:
            isolated_launch_env.report_shadow(
                agent_name=self.agent_name, status=status, has_agent_key=bool(agent_key),
                explicit_names=env, log=_log,
                mode=launch_policy.mode if host_payload else None,
            )
        env = isolated_launch_env.with_grants(launch_policy, env)
        if self._uses_claude_host_payload(launch_policy):
            env = _claude_host_payload(env)
        if launch_policy.clean and (self._config.provider_url or self._config.provider_key):
            if not dedicated_config_dir:
                env.pop("CLAUDE_CODE_OAUTH_TOKEN", None)
        return env

    async def disconnect(self, *, kill_tmux: bool = True) -> None:
        """Tear down the worker and optionally kill the tmux session. Idempotent.

        Per the Transport contract: ``disconnect`` is the side-effect
        runner, NOT the intent declarer. Callers establish lifecycle
        intent (idle_sleep / force_restart / explicit DEAD) by driving
        the state machine BEFORE calling disconnect.
        """
        # A wake-escalation recovery task may be between scheduling and its
        # force_restart call.  An independent disconnect owns shutdown and
        # must cancel that task so it cannot revive a deliberately stopped
        # session.  When force_restart itself reaches this method, the
        # recovery task is the current task and must not cancel/await itself.
        recovery_task = self._wake_submission_recovery_task
        if (
            recovery_task is not None
            and recovery_task is not asyncio.current_task()
            and not (
                self._recovery_ownership_enabled()
                and asyncio.current_task() is getattr(self, "_owned_force_restart_task", None)
                and recovery_task is getattr(self, "_force_restart_initiator", None)
            )
        ):
            if not recovery_task.done():
                recovery_task.cancel()
                await asyncio.gather(recovery_task, return_exceptions=True)
            self._wake_submission_recovery_task = None

        # Fail and cancel scheduler delivery before tearing down the ordinary
        # worker/pane. Include turns whose idle recovery transferred ownership
        # to the ordinary queue: pane shutdown is a terminal non-receipt, and a
        # terminal receipt may not leave an executable queue alias behind.
        scheduler_turns = list(self._scheduler_pending_turns)
        if self.state != SessionState.RECONNECTING:
            # A watchdog force-restart deliberately transfers an unaccepted
            # scheduler head into the ordinary queue before entering
            # RECONNECTING (#943). That queue occurrence owns the still-pending
            # receipt across replacement-pane startup. Other disconnect modes
            # are terminal and must retire queued scheduler replay.
            scheduler_turns.extend(
                turn
                for turn in self._message_queue._queue  # type: ignore[attr-defined]
                if turn.scheduler_serialized
            )
        unique_scheduler_turns: dict[int, _QueuedTurn] = {}
        for turn in scheduler_turns:
            unique_scheduler_turns.setdefault(id(turn), turn)
        for turn in unique_scheduler_turns.values():
            turn.scheduler_redelivery_paste = None
            delivery = turn.scheduler_delivery
            if delivery is not None and not delivery.done():
                delivery.set_result(False)
        scheduler_tasks = list(self._scheduler_delivery_tasks)
        for task in scheduler_tasks:
            if not task.done():
                task.cancel()
        if scheduler_tasks:
            await asyncio.gather(*scheduler_tasks, return_exceptions=True)
        self._scheduler_delivery_tasks.clear()
        self._scheduler_pending_turns.clear()
        self._unreceipted_scheduler_pastes.clear()
        removed_scheduler_replays = self._remove_terminal_scheduler_replays()
        if removed_scheduler_replays:
            _log(
                f"tmux[{self.agent_name}]: removed "
                f"{removed_scheduler_replays} terminal scheduler replay "
                f"turn(s) during disconnect"
            )
        self._pane_queue_operations.clear()
        self._pane_dequeued_turns.clear()
        self._pane_fold_attachments.clear()
        self._pane_fold_removes.clear()
        self._pane_fold_attachment_bytes = 0
        self._pane_fold_remove_bytes = 0
        self._pane_fold_next_occurrence_id = 0
        self._pane_fold_ambiguous_keys.clear()
        self._pane_fold_ambiguous_bytes = 0
        self._pane_fold_certification_disabled = False
        self._wake_context_reload_guard = None

        # Cancel worker.
        if self._worker_task and not self._worker_task.done():
            self._worker_task.cancel()
            try:
                await self._worker_task
            except asyncio.CancelledError:
                pass
        self._worker_task = None
        # Cancel watchdog (#560). Mirrors the worker shutdown — must be
        # before the deque drain so it doesn't race a force_restart it
        # may have just scheduled.
        if self._watchdog_task and not self._watchdog_task.done():
            self._watchdog_task.cancel()
            try:
                await self._watchdog_task
            except asyncio.CancelledError:
                pass
        self._watchdog_task = None
        # Cancel the auth-relay watcher (#205) alongside the worker/watchdog.
        if self._auth_watcher_task and not self._auth_watcher_task.done():
            self._auth_watcher_task.cancel()
            try:
                await self._auth_watcher_task
            except asyncio.CancelledError:
                pass
        self._auth_watcher_task = None
        self._processing = False

        # Drain the in-flight metadata deque (#560 replaces PR #496
        # round-2's single-dict clear). Scheduler turns resolve False so
        # their durable owner redelivers; unaccepted plain turns replay after a
        # warm reconnect with completion/submission receipts still pending.
        # Accepted plain turns retain #561's non-replay fence because they may
        # already have performed side effects. Only an accepted disposition or
        # replay-cap drop unblocks a plain turn as definitively abandoned.
        #
        # Also defends #496 round-1 Case 2: a straggler stop_hook_summary
        # read from a stale transcript on reconnect can't route a late
        # response — the deque it would popleft from is empty.
        drained = list(self._inflight_metas)
        self._inflight_metas.clear()
        self._head_started_at = None
        # #731: session is being torn down — drop in-flight tool state so a
        # stale entry can't leak across the disconnect/reconnect boundary.
        self._inflight_tool_calls.clear()
        replay_cap = _inflight_replay_cap()
        replay: list[_QueuedTurn] = []
        drained_turn_ids = {id(entry.turn) for entry in drained}
        for entry in drained:
            turn = entry.turn
            delivery = turn.scheduler_delivery
            if delivery is not None:
                # Scheduler turns retain their existing single-owner contract:
                # resolve False and let the durable scheduler redeliver. Also
                # requeueing here would create two replay paths for one wake.
                if entry.completion_event is not None and not entry.completion_event.is_set():
                    entry.completion_event.set()
                if not delivery.done():
                    delivery.set_result(False)
                self._resolve_submission_receipt(turn, False)
                continue

            # #561 accepted-head fence: exact transport acceptance outranks
            # teardown replay. The pane may have executed side effects even if
            # its Stop metadata never arrived, so replay would be unsafe.
            if turn.transport_accepted:
                if (
                    entry.completion_event is not None
                    and not entry.completion_event.is_set()
                ):
                    entry.completion_event.set()
                continue

            # #1127 parity with the watchdog's #561/#846 replay path. Only
            # unaccepted pasted turns survive a warm disconnect on this
            # retained session object; waiters remain pending until replay.
            turn.replay_count += 1
            if replay_cap and turn.replay_count > replay_cap:
                header = turn.prompt.splitlines()[0] if turn.prompt else ""
                _log(
                    f"tmux[{self.agent_name}]: DROPPING disconnect replay "
                    f"after {turn.replay_count - 1} replay(s) (cap={replay_cap}); "
                    f"prompt_header={header!r}"
                )
                if entry.completion_event is not None and not entry.completion_event.is_set():
                    entry.completion_event.set()
                self._resolve_submission_receipt(turn, False)
                continue

            turn.pane_delivery_recorded = False
            turn.pane_delivery_started = False
            turn.pane_queue_enqueued = False
            turn.transport_accepted = False
            replay.append(turn)
        self._prepend_message_queue(replay)
        if replay:
            _log(
                f"tmux[{self.agent_name}]: requeued {len(replay)} plain "
                f"inflight turn(s) across disconnect (#1127)"
            )

        # Issue #547: also unblock ``_inflight_turn`` — the turn the
        # worker pulled from the queue but had NOT yet pasted (e.g.
        # mid context-lock retry, or worker cancelled before
        # _deliver_turn ran). Its meta isn't in the deque yet, so the
        # drain loop above missed it. Without this, an unbounded
        # ``wait_for_completion=True`` caller hangs forever when its
        # internal turn is interrupted pre-paste.
        if self._inflight_turn is not None:
            in_hand = self._inflight_turn
            if id(in_hand) in drained_turn_ids:
                # Receipt-verified wakes can legitimately remain in-hand while
                # their exact row also owns an inflight meta. The drained-meta
                # disposition above is authoritative: replayed occurrences keep
                # live receipts, while accepted/dropped ones are terminal. Do
                # not terminalize the same object a second time through this
                # pre-paste slot.
                self._inflight_turn = None
            else:
                evt = in_hand.completion_event
                if evt is not None and not evt.is_set():
                    evt.set()
                delivery = in_hand.scheduler_delivery
                if delivery is not None and not delivery.done():
                    delivery.set_result(False)
                self._resolve_submission_receipt(in_hand, False)
                self._inflight_turn = None

        # Stop the response tailer (PR8b). Tailer instance is retained
        # so stats/path persist; only the background task is cancelled.
        await self._stop_tailer()

        # Kill tmux session. ``kill_session`` is idempotent after verifying
        # that a failed kill left no owned session behind.
        try:
            if kill_tmux:
                killed = await self._tmux.kill_session()
                if getattr(self, "_replacement_cleanup_strict", False) and not killed.ok:
                    raise RuntimeError("Owned tmux session cleanup failed")
        except Exception as e:
            _log(f"tmux[{self.agent_name}]: kill_session raised: {e}")
            if getattr(self, "_replacement_cleanup_strict", False):
                raise

        # Default disconnect (no prior intent set) → DEAD. The state
        # machine's existing matrix already handles the CONNECTED → DEAD
        # cell under INTERNAL. If a prior intent already mutated state
        # (IDLE_SLEEPING, RECONNECTING), this is a no-op — we don't drive
        # the transition again.
        if self.state == SessionState.CONNECTED:
            try:
                result = await self._state_machine.request_transition(
                    SessionState.DEAD,
                    Trigger.INTERNAL,
                    reason="disconnect_default",
                )
                if result.owner_token is not None:
                    await self._state_machine.transition_complete(
                        result.owner_token,
                        SessionState.DEAD,
                        trigger=Trigger.INTERNAL,
                    )
            except Exception as e:
                _log(f"tmux[{self.agent_name}]: disconnect→DEAD raised: {e}")

        _log(f"tmux[{self.agent_name}]: disconnected")

    async def send(
        self,
        prompt: str,
        *,
        platform: str = "",
        chat_id: str = "",
        message_id: str = "",
        agent_hint: str = "",
    ) -> bool:
        """Queue a turn for delivery to the in-pane claude REPL.

        Non-blocking. Callers must ensure ``state == CONNECTED`` before
        calling (per Transport contract). Behavior when called while
        non-CONNECTED: drop with a log line (matches StreamingSession's
        legacy behavior).

        Returns the per-call handoff bool of the Transport ``send`` contract
        (#853 P1): ``True`` on successful ENQUEUE, ``False`` on drop. Note
        for this transport an enqueue is still not consumption — the class
        sets ``injection_confirms_consumption = False``, so the broker never
        confirms off this value alone.
        """
        return await self._queue_external_turn(
            prompt,
            platform=platform,
            chat_id=chat_id,
            message_id=message_id,
            agent_hint=agent_hint,
        )

    async def send_scheduler_prompt(
        self, prompt: str, *, on_accept=None, busy_deliver_at: float | None = None
    ) -> asyncio.Future[bool]:
        """Start a scheduler turn and return its exact acceptance receipt.

        Scheduler idle waits run outside the ordinary message worker, so user
        steering and inter-agent sends retain their mid-turn paste latency.
        """
        loop = asyncio.get_running_loop()
        receipt: asyncio.Future[bool] = loop.create_future()
        queued = await self._queue_external_turn(
            prompt,
            scheduler_delivery=receipt,
            scheduler_accept=on_accept,
            scheduler_busy_deliver_at=busy_deliver_at,
            scheduler_serialized=True,
        )
        if not queued and not receipt.done():
            receipt.set_result(False)
        return receipt

    def scheduler_wake_inflight(self, prompt: str) -> bool:
        """True when this prompt is pasted to the pane with an unresolved receipt.

        The scheduler consults this at its receipt-timeout boundary. Once
        ``pane_delivery_started`` is set the prompt is physically in (or
        entering) the pane and cancellation cannot recall it — the REPL will
        execute it regardless — so timing out and re-persisting the wake
        would mint an outbox row whose later replay duplicates the
        execution. Prompt-text matching mirrors ``_match_acceptance_turn``:
        scheduler turns are enqueued without an agent hint, so the queued
        prompt is the schedule's exact wake prompt.

        Scans ``_acceptance_candidates()`` — NOT just
        ``_scheduler_pending_turns`` — because the #943 watchdog
        unaccepted-head path removes a preserved scheduler head from the
        pending list and requeues it through the ordinary worker; after the
        post-restart repaste that turn lives in ``_inflight_turn`` /
        ``_inflight_metas`` only. Scanning the narrow list would report
        False for exactly that pasted-with-open-receipt replay and re-open
        the duplicate path (Murzik review, PR #983). While the replayed
        turn is still queued-unpasted, ``pane_delivery_started`` is False
        (reset by the watchdog) and a cancel remains safe: the shared
        in-lock cancelled-receipt check covers the ordinary worker's paste
        path too.
        """
        for turn in self._acceptance_candidates():
            receipt = turn.scheduler_delivery
            if (
                turn.scheduler_serialized
                and receipt is not None
                and not receipt.done()
                and turn.pane_delivery_started
                and turn.prompt == prompt
            ):
                return True
        return False

    def _scheduler_wake_candidates(self) -> list[_QueuedTurn]:
        """Return every known scheduler turn, including #943 queue replay."""
        candidates = self._acceptance_candidates()
        # The #943 unaccepted-head recovery deliberately removes its turn from
        # ``_scheduler_pending_turns`` before disconnect, then preserves it in
        # the ordinary worker queue across the replacement pane. There is a
        # real queued-unpasted window before the new worker pulls that head.
        # asyncio.Queue has no public snapshot API; this event-loop-local read
        # is non-mutating and the only way to include that load-bearing shape.
        candidates.extend(
            turn
            for turn in self._message_queue._queue  # type: ignore[attr-defined]
            if turn.scheduler_serialized
        )
        unique: dict[int, _QueuedTurn] = {}
        for turn in candidates:
            unique.setdefault(id(turn), turn)
        return sorted(unique.values(), key=lambda turn: turn.queued_at)

    def scheduler_wake_queued(self, prompt: str) -> bool:
        """True when this exact wake is live, queued-unpasted, and recallable."""
        if self.state != SessionState.CONNECTED:
            return False
        for turn in self._scheduler_wake_candidates():
            receipt = turn.scheduler_delivery
            if (
                turn.scheduler_serialized
                and receipt is not None
                and not receipt.done()
                and not turn.pane_delivery_started
                and turn.prompt == prompt
            ):
                return True
        return False

    async def cancel_scheduler_wake(self, prompt: str) -> bool:
        """Recall one exact queued-unpasted wake before its pane paste.

        The shared REPL-control lock makes the outcome authoritative. If this
        coroutine wins the lock, cancelling the receipt fences both scheduler
        and #943 ordinary-worker paste paths. If pane delivery won first,
        ``pane_delivery_started`` is already true and False tells the
        scheduler to fall back to its unrecallable pasted-state handling.
        """
        if self.state != SessionState.CONNECTED:
            return False
        async with self._repl_control_lock:
            for turn in self._scheduler_wake_candidates():
                receipt = turn.scheduler_delivery
                if (
                    turn.scheduler_serialized
                    and receipt is not None
                    and not receipt.done()
                    and turn.prompt == prompt
                ):
                    if turn.pane_delivery_started:
                        return False
                    return receipt.cancel()
        return False

    async def _queue_external_turn(
        self,
        prompt: str,
        *,
        platform: str = "",
        chat_id: str = "",
        message_id: str = "",
        agent_hint: str = "",
        scheduler_delivery: asyncio.Future[bool] | None = None,
        scheduler_accept=None,
        scheduler_busy_deliver_at: float | None = None,
        scheduler_serialized: bool = False,
    ) -> bool:
        """Apply external-send side effects and enqueue one pane turn."""
        if self.state != SessionState.CONNECTED:
            _log(
                f"tmux[{self.agent_name}]: not connected (state={self.state.value}), "
                f"dropping message"
            )
            return False

        # #667: durable inbound idempotency. A message already delivered to
        # this agent in a prior life re-enters here carrying the same durable
        # platform message_id but not the in-memory transport-accepted fence
        # (which a restart wipes) — the realistic source is a platform poller
        # re-fetching the same update after a bounce on an uncommitted offset.
        # It would be re-pasted as a duplicate the user sees (and wasted work
        # re-running the turn). Suppress it before any side effect
        # (conversation log, stats, paste). Only external turns with a stable
        # platform message_id are guarded; internal, wake, scheduler, and
        # approval-drain turns carry no message_id and pass through — their
        # re-delivery stays at-least-once, as the broker already documents.
        # Return True — the message genuinely WAS delivered, so the caller
        # commits its offset instead of retrying — never False, which the
        # approval-drain path treats as a hard handoff failure.
        if (
            message_id
            and not scheduler_serialized
            and self._registry is not None
            and self._registry.is_turn_delivered(
                self.agent_name, platform, chat_id, message_id
            )
        ):
            _log(
                f"tmux[{self.agent_name}]: DROPPING already-delivered inbound "
                f"message (idempotent #667; chat={chat_id}, msg={message_id})"
            )
            return True

        self.last_active = time.time()
        self._stats["messages_sent"] += 1

        # Log to conversation store BEFORE appending agent_hint so chat
        # history doesn't contain the routing hint.
        if self._conversation_store:
            try:
                self._conversation_store.append(
                    self.id, "user", prompt,
                    platform=platform, chat_id=chat_id,
                )
            except Exception as e:
                # Loud, like the assistant-side append handler: a silently
                # swallowed failure here is indistinguishable from a quiet
                # day, which hid a fleet-wide store freeze (#1145).
                _log(
                    f"tmux[{self.agent_name}]: conversation_store.append "
                    f"(user) raised: {e}"
                )

        queued_prompt = prompt + agent_hint if agent_hint else prompt
        turn = _QueuedTurn(
            prompt=queued_prompt,
            queued_at=time.time(),
            platform=platform,
            chat_id=chat_id,
            message_id=message_id,
            scheduler_delivery=scheduler_delivery,
            scheduler_accept=scheduler_accept,
            scheduler_busy_deliver_at=scheduler_busy_deliver_at,
            scheduler_serialized=scheduler_serialized,
        )
        if scheduler_serialized:
            self._scheduler_pending_turns.append(turn)
            if scheduler_delivery is not None:
                scheduler_delivery.add_done_callback(
                    lambda _receipt, _turn=turn: self._scheduler_receipt_done(
                        _turn
                    )
                )
            task = asyncio.create_task(self._deliver_scheduler_turn(turn))
            self._scheduler_delivery_tasks.add(task)
            task.add_done_callback(
                lambda done, _turn=turn: self._scheduler_delivery_done(
                    done, _turn
                )
            )
        else:
            await self._message_queue.put(turn)
        _log(f"tmux[{self.agent_name}]: queued message (chat={chat_id})")
        return True

    def _scheduler_receipt_done(self, turn: _QueuedTurn) -> None:
        """Retire every scheduler ownership path for one terminal receipt."""
        turn.scheduler_redelivery_paste = None
        receipt = turn.scheduler_delivery
        if (
            turn.scheduler_accept is None
            and receipt is not None
            and not self._receipt_accepted(receipt)
        ):
            header = turn.prompt.splitlines()[0] if turn.prompt else ""
            _log(
                f"tmux[{self.agent_name}]: SCHEDULER_UNOWNED_TURN_NOT_ACCEPTED "
                f"pasted={turn.pane_delivery_started} state={self.state.value} "
                f"prompt_header={header!r}"
            )
        self._scheduler_pending_turns[:] = [
            pending
            for pending in self._scheduler_pending_turns
            if pending is not turn
        ]
        self._remove_queued_turn(turn)

    @staticmethod
    def _scheduler_receipt_terminal(turn: _QueuedTurn) -> bool:
        receipt = turn.scheduler_delivery
        return receipt is not None and receipt.done()

    def _transfer_scheduler_replay_ownership(self, turn: _QueuedTurn) -> None:
        """Move one scheduler occurrence exclusively to ordinary replay."""
        if not turn.scheduler_serialized:
            return
        self._scheduler_pending_turns[:] = [
            pending
            for pending in self._scheduler_pending_turns
            if pending is not turn
        ]

    def _remove_queued_turn(self, target: _QueuedTurn) -> int:
        """Remove queued occurrences of ``target`` by identity, preserving FIFO."""
        queued = self._message_queue._queue  # type: ignore[attr-defined]
        retained = [turn for turn in queued if turn is not target]
        removed = len(queued) - len(retained)
        if removed:
            queued.clear()
            queued.extend(retained)
        return removed

    def _remove_terminal_scheduler_replays(self) -> int:
        """Fence queued scheduler turns whose authoritative receipt ended."""
        queued = self._message_queue._queue  # type: ignore[attr-defined]
        retained = [
            turn
            for turn in queued
            if not (
                turn.scheduler_serialized
                and self._scheduler_receipt_terminal(turn)
            )
        ]
        removed = len(queued) - len(retained)
        if removed:
            queued.clear()
            queued.extend(retained)
        return removed

    def _scheduler_delivery_done(
        self, task: asyncio.Task, turn: _QueuedTurn
    ) -> None:
        """Retire an out-of-band scheduler paste task and surface crashes."""
        self._scheduler_delivery_tasks.discard(task)
        if task.cancelled():
            receipt = turn.scheduler_delivery
            if receipt is not None and not receipt.done():
                receipt.set_result(False)
            return
        error = task.exception()
        if error is not None:
            receipt = turn.scheduler_delivery
            if receipt is not None and not receipt.done():
                receipt.set_result(False)
            _log(
                f"tmux[{self.agent_name}]: SCHEDULER DELIVERY TASK CRASHED "
                f"with {type(error).__name__}: {error}"
            )

    async def _deliver_scheduler_turn(self, turn: _QueuedTurn) -> None:
        """Paste one scheduler turn without blocking ordinary sends."""
        receipt = turn.scheduler_delivery
        try:
            async with self._scheduler_delivery_lock:
                while self.state == SessionState.CONNECTED:
                    if receipt is None or receipt.done():
                        return
                    try:
                        self._processing = True
                        await self._deliver_turn(turn)
                        self._stats["turns"] += 1
                        return
                    except _SchedulerDeliveryCancelled:
                        return
                    except _ContextLockDeferral as e:
                        _log(
                            f"tmux[{self.agent_name}]: scheduler turn deferred "
                            f"(context lock); retrying in "
                            f"{_TRANSIENT_RETRY_BACKOFF_SEC}s ({e})"
                        )
                        await asyncio.sleep(_TRANSIENT_RETRY_BACKOFF_SEC)
                    except Exception as e:
                        self._stats["errors"] += 1
                        _log(
                            f"tmux[{self.agent_name}]: scheduler turn "
                            f"delivery raised: {e}"
                        )
                        if receipt is not None and not receipt.done():
                            receipt.set_result(False)
                        return
                    finally:
                        self._processing = False
                if receipt is not None and not receipt.done():
                    receipt.set_result(False)
        except asyncio.CancelledError:
            if receipt is not None and not receipt.done():
                receipt.set_result(False)
            raise

    async def _emit_internal_prompt_marker(self, prompt, reason, wait_for_completion):
        import hashlib

        prompt_hash = hashlib.sha256(prompt.encode("utf-8")).hexdigest()[:12]
        _log(
            f"tmux[{self.agent_name}]: wake_prompt_sent reason={reason} "
            f"prompt_chars={len(prompt)} prompt_hash={prompt_hash} wait={wait_for_completion}"
        )
        await self._emit_stream_event({
            "type": "wake_prompt_sent", "agent_name": self.agent_name, "reason": reason,
            "prompt_chars": len(prompt), "prompt_hash": prompt_hash,
            "wait_for_completion": wait_for_completion,
        })

    async def _enqueue_internal_prompt(
        self,
        prompt: str,
        *,
        reason: str,
        wait_for_completion: bool = False,
        timeout_sec: float | None = None,
        front: bool = False,
        on_delivered: object = None,
        verify_submission: bool = False,
    ) -> None:
        """Queue a daemon-internal prompt with no external-side-effects.

        Differences vs ``send()``:

        - **No conversation_store append** — the prompt is daemon-internal
          (wake orientation, pre-sleep save reminder, etc.), not a user
          message.
        - **No ``messages_sent`` increment** — external-message stats stay
          accurate for analytics / dashboards.
        - **No ``_inflight_meta`` writes** — wake prompts have no chat
          routing, and writing here would clobber a back-to-back external
          turn's routing metadata (regression guard for PR #496 round-1
          Case 1 surfacing through this path).
        - **No ``_response_callback`` invocation** — there's no chat to
          deliver the response back to. The agent's response is captured
          in the transcript JSONL and counted toward ``stats["turns"]``
          like any other turn.

        ``wait_for_completion=False`` (default): fire-and-forget. Returns
        immediately. Used by wake prompts at ``connect()`` time — the
        session is starting and external work can flow behind the wake
        turn in queue order.

        ``wait_for_completion=True``: await the queued turn's completion
        before returning. Used by pre-sleep save prompts where the caller
        must not progress (e.g. disconnect) until the agent has honored
        the instruction. Bounded by ``timeout_sec`` if provided — raises
        ``asyncio.TimeoutError`` on timeout.

        Always returns ``None``. (Earlier drafts suggested returning the
        completion event for lazy observation in fire-and-forget mode,
        but the lazy-observe pattern isn't used by any current caller
        and adds a footgun — the event would only be set when the
        worker reaches that turn, which may be after several other
        turns drain. Callers needing post-hoc completion signal must
        opt into ``wait_for_completion=True`` and accept the inline
        block. Murzik #545 follow-up.)

        Connection state: behaves like ``send()`` — drops with a log line
        if the session is not CONNECTED. Cold-start callers (``connect``)
        invoke this immediately after the state machine reports
        CONNECTED, so the gate passes.

        **Wake-prompt readiness gate (#570) lives at delivery time**, not
        here. ``_deliver_turn`` awaits ``_session_ready_event`` for
        ``turn.internal and turn.reason.startswith("wake_")`` before
        calling ``paste_text``, so the wake ``_QueuedTurn`` is enqueued
        IMMEDIATELY by this method and sits at the queue HEAD while the
        worker blocks. Any external ``send()`` calls during the gate
        wait enqueue BEHIND the wake turn, preserving FIFO across the
        bootstrap window. Gating here at enqueue time would let
        concurrent external messages jump ahead while the wake sits in
        the SessionStart wait (Murzik #571 review catch).

        ``front=True``: prepend the turn at the HEAD of ``_message_queue``
        ahead of any existing contents, instead of the default tail
        ``put()``. Used by ``force_restart``'s wake-prompt re-prime: the
        inflight watchdog requeues replay/backlog at the front of the
        queue *before* scheduling the restart, so a tail-enqueued wake
        prompt would sit behind that backlog and the resumed REPL would
        process user turns before ever seeing orientation (Murzik #589
        review). ``asyncio.Queue`` has no put-front, so we use the same
        drain+repush pattern the watchdog uses; it is synchronous (no
        ``await`` between drain and repush) so it's atomic w.r.t. other
        tasks. Caller is responsible for invoking this BEFORE the worker
        starts draining when strict head placement is required.

        ``verify_submission=True`` attaches an exact transcript-backed
        receipt. Wake prompts use it so successful tmux commands are not
        mistaken for a turn that actually started (#953).
        """
        if self.state != SessionState.CONNECTED:
            _log(
                f"tmux[{self.agent_name}]: not connected (state={self.state.value}), "
                f"dropping internal prompt (reason={reason})"
            )
            return None

        self.last_active = time.time()
        if not isinstance(prompt, DeferredPrompt):
            await self._emit_internal_prompt_marker(prompt, reason, wait_for_completion)

        completion = asyncio.Event() if wait_for_completion else None
        submission_receipt = (
            asyncio.get_running_loop().create_future()
            if verify_submission
            else None
        )
        turn = _QueuedTurn(
            prompt=prompt,
            platform="",
            chat_id="",
            message_id="",
            internal=True,
            reason=reason,
            completion_event=completion,
            on_delivered=on_delivered,
            submission_receipt=submission_receipt,
        )
        if front:
            # Prepend ahead of existing queue contents. Synchronous
            # drain+repush (no await between) so it's atomic w.r.t. the
            # worker and any concurrent enqueues. Mirrors the watchdog's
            # replay-requeue pattern (asyncio.Queue has no put-front).
            backlog: list[_QueuedTurn] = []
            while not self._message_queue.empty():
                try:
                    backlog.append(self._message_queue.get_nowait())
                except asyncio.QueueEmpty:
                    break
            self._message_queue.put_nowait(turn)
            for t in backlog:
                self._message_queue.put_nowait(t)
        else:
            await self._message_queue.put(turn)

        if wait_for_completion and completion is not None:
            if timeout_sec is not None:
                await asyncio.wait_for(completion.wait(), timeout=timeout_sec)
            else:
                await completion.wait()
        return None

    # ── Response capture pipeline (PR8b) ────────────────────────────────

    def notify_tail(self) -> None:
        """Wake the transcript tailer — called from the Stop hook handler.

        Idempotent + no-op if the tailer hasn't started yet (e.g. wake
        arrives during cold-start before the spawn completes). The
        tailer's own ``wake()`` is safe before ``start()``.
        """
        if self._tailer is not None:
            self._tailer.wake()

    def record_harness_report(
        self, *, session_id: str, model: object, window: object, agent_id: str = "",
    ) -> None:
        """Keep the model and window Claude Code (2.1.345+) reported for this pane.

        Only a complete report from the main thread of the conversation bound
        since this pane was launched counts; anything else changes nothing.
        """
        size = _coerce_window(window)
        if (
            self._trace_transport_kind != "tmux_claude"
            or self._config.provider_url
            or self._config.provider_key
            or agent_id.strip()
            or not session_id.strip()
            or session_id.strip() != self._pane_session_id
            or not isinstance(model, str)
            or not model.strip()
            or not size
        ):
            return
        self._harness_report = (model, size, self._config.model_changes)

    def _reported_model_and_window(self) -> tuple[str, int]:
        """The last report, or ``("", 0)`` once the configured model changed."""
        if self._harness_report is None:
            return "", 0
        model, window, model_changes = self._harness_report
        return (model, window) if model_changes == self._config.model_changes else ("", 0)

    def set_transcript_ownership(self, projects: set[Path]) -> None:
        """Apply caller-derived ownership to current and future Claude tailers."""
        self._transcript_ownership = frozenset(projects)
        if isinstance(self._tailer, TmuxTranscriptTailer):
            self._tailer.set_owned_projects(self._transcript_ownership)

    def set_transcript_path(
        self,
        path: Path | str,
        *,
        session_id: str,
    ) -> bool:
        """Update the watched transcript path — called when SessionStart
        hook reports the actual path Claude Code is writing to.

        #1148 session-lineage perimeter: external callers must provide a
        non-empty ``session_id``. A new id is accepted during the
        daemon-opened per-spawn first-bind window or when trusted recovery
        consumed that window without establishing lineage. Once lineage is
        established, only its repeat reports may update the path outside a
        new window. Returns ``False`` on rejection so the HTTP boundary can
        return a loud conflict.

        Trusted filesystem discovery never calls this method. It uses the
        separate ``_set_transcript_path_internal`` call site below, so no HTTP
        payload shape can turn a missing session id into an internal bypass.

        Cleaner than guessing the path via mtime glob: the SessionStart
        hook fires before the first model call, so the tailer is
        repointed at the right file before any response data arrives.

        **First bind for a fresh launch reads from byte 0** (issue
        #563, with Murzik review on PR #564 commit 1 extending the
        invariant beyond the cold-start placeholder case).

        The hook's "fires before the first model call" claim is
        empirically false: the wake-action turn can complete in <1s
        (final text + ``stop_hook_summary`` written to the JSONL)
        while the hook arrival is 50-200ms after. If we let the
        tailer seek to current-EOF on the first real path bind (the
        default behavior designed for compact-resume to defend
        against #496 round-1 Case 3 reply-spam), we skip past the
        first turn's ``stop_hook_summary`` forever — the deque head
        meta stays unresolved, subsequent turns pile up behind it
        as tail entries, and the watchdog fires at 600s. Observed
        4 times on Dymok across the log history.

        Two flavors of this race:
          1. **Cold-start placeholder→real:** ``_start_tailer`` found
             no prior transcript and used the placeholder; SessionStart
             hook reports the fresh JSONL after CC's first turn lands.
          2. **Forced-fresh old-real→new-real:** ``force_fresh_context_once``
             made this launch fresh despite prior history;
             ``_start_tailer`` discovered the OLD JSONL via mtime scan;
             SessionStart hook reports the NEW JSONL that CC just
             created — same late-hook race against CC's first turn.

        Both share the invariant: **the first ``set_transcript_path``
        call after ``_start_tailer`` for a fresh launch should seek
        to byte 0**. The ``_tailer_first_bind_pending`` flag (set in
        ``_start_tailer``, consumed here) tracks "first call since
        spawn"; ``not self._last_launch_used_continue`` qualifies
        "fresh launch."

        For continue launches, the seek-to-EOF default is preserved
        — the JSONL has prior history and we must not replay it
        (#496 reply-spam defense unchanged for the live-session case).
        Even if a continue launch races and ends up on a placeholder
        in ``_start_tailer`` (unlikely but possible if
        ``_has_prior_transcript`` and ``_discover_transcript_path``
        disagree under a project-dir mutation race), the predicate
        evaluates ``True AND not True = False`` → seek to EOF, safe.

        The flag is consumed regardless of whether the path actually
        changed (the tailer's own equality guard handles no-ops). This
        prevents repeated SessionStart posts later in the session from
        accidentally being treated as a "first bind" again.

        **Issue #570 — wake-prompt readiness signal.** This method also
        opens ``_session_ready_event`` on first call after spawn (the
        SessionStart hook is our most reliable "claude is past splash
        + MCP bootstrap, input area is live" signal). ``_deliver_turn``
        awaits this event for any in-flight turn with ``internal=True
        and reason.startswith("wake_")`` before calling ``paste_text``,
        so the wake-action paste doesn't land while CC is still in a
        transition state that would consume its Enter instead of
        submitting the turn. See ``_deliver_turn`` for the gate logic;
        reset semantics live in ``_start_tailer``. Gate lives at
        delivery (not enqueue) so the wake turn stays at queue head
        and external sends queue behind — FIFO preserved (Murzik #571
        review).
        """
        requested_session_id = (session_id or "").strip()
        # #1150 SF-1: the trust window suppresses the foreign-session lineage
        # check, so it must open only for a genuine fresh spawn where a
        # legitimately new id is expected. A --continue relaunch re-arms the
        # pending flag, but its resumed id is already known and must match.
        bind_window_open = (
            self._tailer_first_bind_pending
            and not self._last_launch_used_continue
        )
        bound_session_id = self._bound_transcript_session_id
        rejection_reason = ""
        if not requested_session_id:
            rejection_reason = "missing_session_id"
        elif (
            bound_session_id
            and not bind_window_open
            and requested_session_id != bound_session_id
        ):
            rejection_reason = "foreign_session_id"

        if rejection_reason:
            self._stats["transcript_bind_rejections"] += 1
            _log(
                f"{_TRANSCRIPT_BIND_REJECTED_LOG_PREFIX} "
                f"agent={self.agent_name} reason={rejection_reason} "
                f"requested_session_id={requested_session_id[:12] or '<missing>'} "
                f"bound_session_id={bound_session_id[:12] or '<none>'} "
                f"bind_window_open={str(bind_window_open).lower()}"
            )
            return False

        if self._set_transcript_path_internal(path) is False:
            return False
        if (
            not bound_session_id
            and self._low_auto_compaction_session == self.id
            and self._low_auto_compaction_transcript_id == requested_session_id
        ):
            self._low_auto_compaction_session = requested_session_id
        self._bound_transcript_session_id = requested_session_id
        if self._pane_session_id != requested_session_id:
            self._pane_session_id = requested_session_id
            self._harness_report = None
        if not self._session_ready_event.is_set():
            self._session_ready_event.set()
            _log(f"tmux[{self.agent_name}]: session-ready gate opened (SessionStart hook)")
        return True

    def _set_transcript_path_internal(self, path: Path | str) -> bool | None:
        """Trusted call-site-only transcript rebind for daemon discovery.

        This is intentionally a separate method rather than a flag on the
        public hook path. Only in-process first-bind recovery calls it; the API
        endpoint exposes ``set_transcript_path`` and cannot select this path.
        """
        if self._tailer is None:
            return None
        seek_to_start = (
            self._tailer_first_bind_pending
            and not self._last_launch_used_continue
        )
        accepted = self._tailer.set_transcript_path(
            Path(path), seek_to_start=seek_to_start,
        )
        if accepted is False:
            return False
        self._clear_fold_history()
        if isinstance(self._tailer, TmuxTranscriptTailer):
            self._transcript_discovery_floor = 0.0
        # Consume the first-bind flag only after an accepted attempt, including
        # a path equality no-op. A refusal must leave the window available.
        self._tailer_first_bind_pending = False
        _log(
            f"tmux[{self.agent_name}]: transcript path updated to {path}"
            + (" (first-bind — seek_to_start)" if seek_to_start else "")
        )
        return None

    async def get_pane_snapshot(self, *, lines: int = 200) -> str:
        """Return the last ``lines`` lines of the tmux pane, with ANSI
        escape sequences preserved.

        Used by the read-only pane-view SSE endpoint to stream live
        terminal output to the chat UI's xterm.js modal. ANSI escapes
        carry color + cursor positioning so xterm renders the pane the
        way a human sees it.

        Returns an empty string if the tmux subprocess fails — caller
        decides whether to retry or surface to the UI. Mirrors the
        defensive posture of ``_handle_turn_complete``: a transient
        tmux blip never raises out of this layer.
        """
        try:
            result = await self._tmux.capture_pane(
                lines=lines, escapes=True,
            )
        except Exception as e:
            _log(
                f"tmux[{self.agent_name}]: get_pane_snapshot raised: {e}"
            )
            return ""
        if not result.ok:
            return ""
        return result.stdout

    async def resize_pane(self, *, cols: int, rows: int) -> bool:
        """Resize the tmux window (and therefore its single pane) to
        ``cols`` × ``rows`` characters.

        Called by the read-only pane-view endpoint so the agent's
        terminal reflows to match the viewer's xterm grid — without
        this, a detached session stays at tmux's 80×24 default and the
        captured snapshot looks tiny inside a larger modal.

        Returns ``True`` on success. Failures are swallowed (logged
        only): the viewer would rather display a slightly-misfit
        snapshot than abort the whole stream over a transient tmux
        error. Dim clamping happens in ``TmuxRunner.resize_window``.
        """
        try:
            result = await self._tmux.resize_window(cols=cols, rows=rows)
        except Exception as e:
            _log(
                f"tmux[{self.agent_name}]: resize_pane raised: {e}"
            )
            return False
        if not result.ok:
            _log(
                f"tmux[{self.agent_name}]: resize_pane failed "
                f"(rc={result.returncode}): {result.stderr.strip()}"
            )
            return False
        return True

    # Named keys the typeable pane view may send. Bounded on purpose:
    # enough to drive Claude Code's dialogs/menus and edit a prompt line,
    # without exposing tmux's full keyname surface. C-c is included —
    # interrupting a runaway turn is half the point of operator input.
    PANE_KEY_WHITELIST = frozenset({
        "Enter", "Escape", "Tab", "BTab", "Space", "BSpace", "DC",
        "Up", "Down", "Left", "Right", "Home", "End", "PPage", "NPage",
        "C-c", "C-u",
    })
    _PANE_INPUT_CLIENT_LIMIT = 1024

    async def send_pane_keys(self, *, text: str = "", key: str = "") -> bool:
        """Operator keystrokes from the pane-view modal (typeable terminal).

        Exactly one of ``text`` / ``key`` per call:

        - ``text`` — literal characters, sent with ``send-keys -l`` so tmux
          performs NO keyname interpretation ("Enter" types five letters).
          C0/DEL control characters are rejected — a literal "\\x04" would
          be C-d in the pane, bypassing the named-key whitelist.
        - ``key`` — one named key from ``PANE_KEY_WHITELIST`` (tmux keyname
          semantics: Enter submits, Up/Down navigate dialogs, C-c interrupts).

        This is the interactive counterpart of ``get_pane_snapshot`` — same
        pane, same defensive posture (log + False, never raise). It exists so
        an operator can resolve first-run dialogs / wedged prompts from the
        web UI without SSH + ``tmux attach``.
        """
        async with self._pane_input_lock:
            return await self._send_pane_keys_unlocked(text=text, key=key)

    async def _send_pane_keys_unlocked(
        self, *, text: str = "", key: str = ""
    ) -> bool:
        """Validated single-event implementation; caller holds pane-input lock."""
        if bool(text) == bool(key):
            return False  # exactly one input mode per call
        if key and key not in self.PANE_KEY_WHITELIST:
            _log(
                f"tmux[{self.agent_name}]: send_pane_keys rejected "
                f"non-whitelisted key {key!r}"
            )
            return False
        if text and any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in text):
            # Control bytes in the literal channel would bypass the key
            # whitelist ("\x04" is C-d regardless of which door it came
            # through) — control sequences are only reachable as named keys.
            _log(
                f"tmux[{self.agent_name}]: send_pane_keys rejected "
                f"control characters in literal text"
            )
            return False
        try:
            if text:
                result = await self._tmux.send_literal(text)
            else:
                result = await self._tmux.send_keys(key, enter=False)
        except Exception as e:
            _log(f"tmux[{self.agent_name}]: send_pane_keys raised: {e}")
            return False
        if not result.ok:
            _log(
                f"tmux[{self.agent_name}]: send_pane_keys failed "
                f"(rc={result.returncode}): {result.stderr.strip()}"
            )
            return False
        return True

    async def send_pane_key_events(
        self,
        *,
        client_id: str,
        events: list[tuple[int, str, str]],
    ) -> int:
        """Apply a cumulative sequenced input batch exactly once.

        Concurrent dashboard fetches can complete in any order. Each request
        repeats its unacknowledged prefix, so whichever request reaches this
        lock first can fill every sequence through its final event. Later
        requests skip the already-applied prefix and return the same receipt.
        """
        if not client_id or not events:
            return 0
        seqs = [seq for seq, _, _ in events]
        if any(seq < 1 for seq in seqs) or seqs != sorted(set(seqs)):
            return 0

        async with self._pane_input_lock:
            if (
                client_id not in self._pane_input_acked
                and len(self._pane_input_acked) >= self._PANE_INPUT_CLIENT_LIMIT
            ):
                self._pane_input_acked.popitem(last=False)
            acked = self._pane_input_acked.get(client_id, 0)
            for seq, text, key in events:
                if seq <= acked:
                    continue
                if seq != acked + 1:
                    _log(
                        f"tmux[{self.agent_name}]: pane-input gap for "
                        f"client={client_id!r} (acked={acked}, got={seq})"
                    )
                    return acked
                if not await self._send_pane_keys_unlocked(text=text, key=key):
                    return acked
                acked = seq
                # Persist partial progress before the next tmux operation: if
                # Enter fails after text lands, its cumulative retry must not
                # type that text a second time.
                self._pane_input_acked[client_id] = acked

            self._pane_input_acked[client_id] = acked
            self._pane_input_acked.move_to_end(client_id)
            while len(self._pane_input_acked) > self._PANE_INPUT_CLIENT_LIMIT:
                self._pane_input_acked.popitem(last=False)
            return acked

    # Claude Code reserves a buffer below the raw model cap so the
    # ``/compact`` autocompact step fires before the API rejects the
    # next turn for context exhaustion. Empirically 33K on the 200K
    # window (≈16.5%); per the GH discussion thread (anthropics/
    # claude-code#27189) and the SDK's ``ContextUsageResponse``
    # docstring this is a fixed constant — not a percentage — so 1M-
    # window models reserve the same 33K, not a proportionally larger
    # buffer.
    _AUTOCOMPACT_BUFFER_TOKENS = 33_000

    # Absolute token ceiling for the restart-for-sanity nudge on
    # 1M-context models. Brad's preference (2026-05-29): on a 1M window,
    # restart around 400k tokens for a clean slate rather than riding the
    # context up toward the autocompact buffer. Expressed as an absolute
    # token count (not a %) because "restart around 400k" is how the
    # budget is reasoned about, and 40-ish % means very different real
    # headroom on a 1M vs a 200k window. Only bites when it is *below*
    # the percentage-based threshold (always true on 1M, never on 200k
    # since 400k exceeds that window entirely).
    # Default ceiling; restart_tokens_cap overrides it per agent.
    _RESTART_TOKENS_CAP_1M = 400_000

    def _raw_max_tokens_for_model(self) -> int:
        """A delayed Stop report must never raise the built-in window estimate."""
        guess = self._guessed_raw_max_tokens()
        _, window = self._reported_model_and_window()
        return min(guess, window) if window else guess

    def _guessed_raw_max_tokens(self) -> int:
        """Return the model's **raw** context-window cap (no buffer) by name.

        Mirrors ``api._streaming_context_info``'s 1M-model logic: models
        listed in ``_1M_MODELS`` cap at 1M tokens; everything else 200k.
        Lazy import dodges the streaming_session ↔ tmux_session circle.

        Use this for parity with the SDK's ``rawMaxTokens`` field;
        callers measuring real headroom should use
        ``_max_tokens_for_model`` (the effective cap with the
        autocompact buffer subtracted).
        """
        try:
            from pinky_daemon.streaming_session import is_1m_model
            big = is_1m_model(self._config.model or "")
        except Exception:
            big = False
        if big:
            from pinky_daemon.context_window import CLAUDE_1M_WINDOW_TOKENS

            return CLAUDE_1M_WINDOW_TOKENS
        # #531: non-1M models default to 200k UNLESS listed in
        # MODEL_CONTEXT_SIZES (single source of truth, shared with the
        # legacy Session gauge). Codex models have no harness-reported
        # window here, so e.g. gpt-5.6-luna (real cap 272k) must be in
        # that table or it under-counts headroom and restarts early.
        # Substring match mirrors the Session lookup.
        try:
            from pinky_daemon.sessions import MODEL_CONTEXT_SIZES
            model = (self._config.model or "").lower()
            for key, size in MODEL_CONTEXT_SIZES.items():
                if key != "default" and key in model:
                    return size
        except Exception:
            pass
        return 200_000

    def _max_tokens_for_model(self) -> int:
        """Return the model's **effective** context-window cap.

        Effective = raw cap minus Claude Code's autocompact buffer.
        Without this subtraction our percentage gauge under-reports by
        ~16 points on the 200K window (gauge shows 50% at 100K real
        tokens; ``/context`` shows ~60%), and the restart-nudge fires
        ~16% later than it should.

        Honours ``CLAUDE_AUTOCOMPACT_PCT_OVERRIDE`` (Claude Code's own
        env var) as the **effective-cap percentage of raw** — e.g.
        ``85`` means autocompact triggers at 85% so effective = 85% of
        raw. Setting it to ``100`` disables the buffer entirely
        (effective == raw); malformed values fall back to the default.
        """
        raw = self._raw_max_tokens_for_model()
        override = os.environ.get("CLAUDE_AUTOCOMPACT_PCT_OVERRIDE", "").strip()
        if override:
            try:
                pct = float(override)
                if pct > 0:
                    return max(1, int(raw * pct / 100.0))
            except (TypeError, ValueError):
                # Bad env value — log and fall through to default.
                _log(
                    f"tmux[{self.agent_name}]: ignoring malformed "
                    f"CLAUDE_AUTOCOMPACT_PCT_OVERRIDE={override!r}"
                )
        return max(1, raw - self._AUTOCOMPACT_BUFFER_TOKENS)

    def _isolation_status(self) -> str:
        """Shared tri-state lookup for explicit payload omission and shadowing.

        Unknown isolation plus a signing key uses the isolated policy; a
        non-local mode also implies isolation regardless of the isolated flag.
        """
        return isolated_launch_env.isolation_status(self._registry, self.agent_name)

    def _restart_threshold_pct(self) -> float:
        """Pull the agent's restart threshold from the registry.

        Defaults to 80% if the registry isn't wired or doesn't carry
        a value — matches AgentRegistry's default and StreamingSession's
        behavior.
        """
        if not self._registry:
            return 80.0
        try:
            agent = self._registry.get(self.agent_name)
            if agent and getattr(agent, "restart_threshold_pct", None):
                return float(agent.restart_threshold_pct)
        except Exception:
            pass
        return 80.0

    def _effective_restart_threshold_pct(self) -> float:
        """Combine the percentage threshold with the agent's absolute ceiling.

        A positive restart_tokens_cap overrides the default absolute ceiling.
        Express the ceiling against effective max tokens to match the gauge;
        the lower threshold wins. Caps above the window leave the configured
        percentage unchanged. Registry failures use the default ceiling.
        """
        pct_threshold = self._restart_threshold_pct()
        max_tokens = self._max_tokens_for_model()
        if max_tokens <= 0:
            return pct_threshold
        cap = self._RESTART_TOKENS_CAP_1M
        try:
            agent = self._registry.get(self.agent_name) if self._registry else None
            override = getattr(agent, "restart_tokens_cap", 0) if agent else 0
            try:
                override = validate_restart_tokens_cap(override)
            except ValueError:
                if not getattr(self, "_restart_tokens_cap_warned", False):
                    self._restart_tokens_cap_warned = True
                    _log(
                        f"tmux[{self.agent_name}]: WARNING invalid restart_tokens_cap; "
                        "using the default restart ceiling"
                    )
            else:
                if override > 0:
                    cap = override
        except Exception:
            pass
        cap_pct = cap / max_tokens * 100.0
        return min(pct_threshold, cap_pct)

    def _soft_nudge_threshold_pct(self) -> float:
        """Pull the agent's soft context-watermark from the registry (#614).

        Returns the per-agent ``context_nudge_threshold_pct`` when set to a
        positive value; otherwise falls back to the global
        ``DEFAULT_CONTEXT_NUDGE_THRESHOLD_PCT`` (35%). A value of 0 means
        "unset → use global default", matching AgentRegistry's column default.
        """
        if not self._registry:
            return DEFAULT_CONTEXT_NUDGE_THRESHOLD_PCT
        try:
            agent = self._registry.get(self.agent_name)
            raw = getattr(agent, "context_nudge_threshold_pct", 0.0) if agent else 0.0
            if raw and float(raw) > 0:
                return float(raw)
        except Exception:
            pass
        return DEFAULT_CONTEXT_NUDGE_THRESHOLD_PCT

    # Provider recorded on analytics_turn_usage rows (#860). Class-level so
    # transport subclasses that ride this same cost/analytics path attribute
    # their turns truthfully — CodexTmuxSession overrides with "codex_cli"
    # (analytics_store._provider_alias maps it to the openai rate rows).
    _ANALYTICS_PROVIDER: str = "anthropic"

    @staticmethod
    def _normalize_turn_usage(u: dict) -> dict:
        """Transport-specific usage normalization hook (#860).

        The base (Claude) transport already emits the daemon's disjoint
        convention, so this is the identity. CodexTmuxSession overrides it to
        convert the codex schema (``input_tokens`` INCLUSIVE of the cached
        prefix, cached span under ``cached_input_tokens``) before any
        consumer — usage accumulation, pricing, analytics, context gauge —
        reads the dict. ONE conversion point by design: a partial conversion
        spread across consumers is how the cached split got silently dropped
        in the first place.
        """
        return u

    def _record_turn_usage(self, response: TurnResponse) -> None:
        """Fold a turn's usage block into ``self.usage`` (SessionUsage).

        ``SessionUsage.record`` expects a RunResult-shape object with
        cost / duration / model_usage fields the tmux path doesn't
        produce — so we accumulate the token fields directly here.
        Defensive: a malformed usage dict (schema drift) is treated as
        zero contributions rather than crashing the tailer.
        """
        u = response.usage if isinstance(response.usage, dict) else {}
        try:
            self.usage.input_tokens += int(u.get("input_tokens", 0) or 0)
            self.usage.output_tokens += int(u.get("output_tokens", 0) or 0)
            # Claude transcripts use ``cache_creation_input_tokens`` /
            # ``cache_read_input_tokens``; SDK uses ``cache_write_tokens`` /
            # ``cache_read_tokens``. Accept either.
            self.usage.cache_read_tokens += int(
                u.get("cache_read_input_tokens", 0)
                or u.get("cache_read_tokens", 0)
                or 0
            )
            self.usage.cache_write_tokens += int(
                u.get("cache_creation_input_tokens", 0)
                or u.get("cache_write_tokens", 0)
                or 0
            )
        except (TypeError, ValueError) as e:
            _log(
                f"tmux[{self.agent_name}]: usage parse drifted, "
                f"skipping turn ({type(e).__name__}: {e})"
            )

        self.usage.total_turns += 1
        self.usage.total_duration_ms += max(0, int(response.duration_ms or 0))
        self.usage.last_stop_reason = response.stop_reason or ""
        if u:
            self.usage.last_usage = dict(u)

    def _log_turn_cost_and_analytics(self, response: TurnResponse) -> None:
        """Forward a completed turn's usage to analytics + cost tracking.

        The SDK path (``StreamingSession``) gets ``total_cost_usd`` on
        every ``ResultMessage`` and fires ``cost_callback`` +
        ``analytics_store.log_turn_usage`` per turn — that's what powers
        the live Analytics page and lifetime-cost rollups. The tmux path
        runs Claude Code under a subscription, so the transcript carries
        only token *counts*, never a dollar figure. Without this, tmux
        agents are dark on live Analytics and lifetime cost; only the
        post-hoc ``burn_snapshot`` scrape catches them (#648).

        We close that gap here: compute the per-turn cost from the token
        counts via the in-tree rate table (``pricing.py``, the live twin
        of ``burn_cost_report``'s rate file) and fire both callbacks with
        the SDK's signatures.

        Must run AFTER ``_record_turn_usage`` so ``self.usage.total_turns``
        is the current turn's 1-based sequence — the tmux analog of the
        SDK's ``self._turn_seq``. Both reset to 0 per session and share a
        stable ``self.id``, so the ``log_turn_usage`` upsert
        (``ON CONFLICT(session_id, turn_seq)``) behaves identically across
        the two transports.

        Defensive throughout: pricing/analytics are side telemetry, never
        a correctness dependency of the turn pipeline. A failure here must
        not crash the tailer or break reply delivery.
        """
        if not self._analytics_store and not self._cost_callback:
            return
        turn_seq = self.usage.total_turns
        if turn_seq <= 0:
            return

        u = response.usage if isinstance(response.usage, dict) else {}
        # Prefer the transcript's own model field (authoritative for the
        # turn that actually ran); fall back to the configured model.
        model = (response.model or self._config.model or "").strip()

        try:
            input_tokens = int(u.get("input_tokens", 0) or 0)
            output_tokens = int(u.get("output_tokens", 0) or 0)
            # Analytics ``cached_input_tokens`` is cache-READ only (matches
            # the SDK path + the column's meaning).
            cached_input_tokens = int(
                u.get("cache_read_input_tokens", 0)
                or u.get("cache_read_tokens", 0)
                or 0
            )
        except (TypeError, ValueError):
            input_tokens = output_tokens = cached_input_tokens = 0

        cost_usd: float | None = 0.0
        pricing_error = ""
        try:
            cost_usd = compute_cost_from_usage(model, u)
        except ModelCatalogError as exc:
            cost_usd = None
            pricing_error = str(exc)
            _log(
                f"ERROR tmux[{self.agent_name}]: model pricing unavailable: "
                f"{pricing_error}"
            )
        except Exception as e:  # pragma: no cover - defensive
            _log(f"tmux[{self.agent_name}]: turn cost compute failed: {e}")
        if (
            not pricing_error
            and model
            and cost_usd == 0.0
            and (input_tokens or output_tokens)
        ):
            # Non-empty turn but zero cost ⇒ no rate row for this model.
            # Surface once so a new model id gets added to the table.
            _log(
                f"tmux[{self.agent_name}]: no pricing rate for model "
                f"{model!r}; turn cost recorded as $0"
            )

        if cost_usd:
            self.usage.total_cost_usd += cost_usd
        if self._cost_callback:
            try:
                callback_args = (
                    self.agent_name,
                    cost_usd,
                    input_tokens,
                    output_tokens,
                    self.resume_handle or "",
                )
                if pricing_error:
                    self._cost_callback(
                        *callback_args,
                        pricing_error=pricing_error,
                    )
                else:
                    self._cost_callback(*callback_args)
            except Exception as e:
                _log(f"tmux[{self.agent_name}]: cost callback error: {e}")

        if self._analytics_store and (
            input_tokens or output_tokens or cached_input_tokens
        ):
            try:
                self._analytics_store.log_turn_usage(
                    session_id=self.id,
                    agent_name=self.agent_name,
                    turn_seq=turn_seq,
                    # #860: was hardcoded "anthropic", which mispriced every
                    # CodexTmuxSession turn to $0 (anthropic/gpt-* never
                    # matches the openai rate rows).
                    provider=self._ANALYTICS_PROVIDER,
                    model=model,
                    input_tokens=input_tokens,
                    output_tokens=output_tokens,
                    cached_input_tokens=cached_input_tokens,
                    error=False,
                    pricing_error=pricing_error,
                )
            except Exception as e:
                _log(f"tmux[{self.agent_name}]: analytics usage failed: {e}")

    def _current_total_tokens(self) -> int:
        """Token count for the current *context window* (not cumulative).

        Subtle: ``SessionUsage`` accumulates across turns for cost +
        lifetime-usage tracking, but context-window size is a
        per-API-call number — each Claude Code turn re-sends the full
        prior conversation, so the LAST turn's ``input_tokens`` already
        captures everything currently in context. Summing across turns
        would multi-count.

        Mirrors how the SDK reports context: its
        ``client.get_context_usage()`` returns the live window state,
        not a lifetime sum. We approximate that from ``last_usage`` —
        the most recent assistant entry's usage block (captured by
        ``_TurnBuffer._last_usage`` in the tailer, then folded into
        ``SessionUsage.last_usage`` by ``_record_turn_usage``).

        Formula: ``input_tokens + output_tokens + cache_read +
        cache_write`` — Anthropic's prompt-cached tokens count toward
        the window separately from the inline ``input_tokens``, so all
        four kinds must be summed for parity with the SDK's reported
        total.
        """
        last = self.usage.last_usage if isinstance(self.usage.last_usage, dict) else {}
        try:
            return (
                int(last.get("input_tokens", 0) or 0)
                + int(last.get("output_tokens", 0) or 0)
                + int(
                    last.get("cache_read_input_tokens", 0)
                    or last.get("cache_read_tokens", 0)
                    or 0
                )
                + int(
                    last.get("cache_creation_input_tokens", 0)
                    or last.get("cache_write_tokens", 0)
                    or 0
                )
            )
        except (TypeError, ValueError):
            return 0

    @property
    def context_used_pct(self) -> float:
        """Context-window usage as a percentage (#745).

        ``StreamingSession`` and ``CodexSession`` both expose this
        property, and callers that don't know the transport — the
        scheduler's heartbeat reconciler in particular — read it via
        ``getattr(session, "context_used_pct", 0.0)``. Without it every
        reconciled heartbeat for a tmux agent recorded 0.0% while the
        real number sat one call away in ``get_context_info()``.
        """
        max_tokens = self._max_tokens_for_model()
        if max_tokens <= 0:
            return 0.0
        return round(self._current_total_tokens() / max_tokens * 100.0, 1)

    def get_context_info(self) -> dict:
        """Return SDK-compatible context-window snapshot.

        Consumed by ``api._streaming_context_info`` (which checks for
        this method when ``ss._client`` is absent — the tmux case). The
        return shape matches what the SDK's ``get_context_usage`` would
        emit, so the existing ``/agents/{name}/streaming/status``
        endpoint serves tmux sessions with zero downstream changes.
        Frontend Chat.svelte already renders ``streamingStats.totalTokens``
        / ``maxTokens`` / ``categories`` from that endpoint.

        Categories are coarse-grained for tmux — we don't have the SDK's
        per-tool / per-mcp breakdown, just the cumulative token rollups.
        """
        total = self._current_total_tokens()
        max_tokens = self._max_tokens_for_model()
        raw_max_tokens = self._raw_max_tokens_for_model()
        reported_model, reported_window = self._reported_model_and_window()
        pct = (total / max_tokens * 100.0) if max_tokens > 0 else 0.0

        # Categories breakdown reflects the *current* context window
        # (same source as ``total``: ``last_usage``), so the chat UI's
        # stacked bar adds up to ``total``. Pulling from cumulative
        # SessionUsage counters would make the bar show lifetime
        # totals and disagree with the percentage gauge.
        last = self.usage.last_usage if isinstance(self.usage.last_usage, dict) else {}

        def _int(d: dict, *keys: str) -> int:
            for k in keys:
                v = d.get(k)
                if v:
                    try:
                        return int(v)
                    except (TypeError, ValueError):
                        return 0
            return 0

        categories = [
            {"name": "Input", "tokens": _int(last, "input_tokens")},
            {"name": "Output", "tokens": _int(last, "output_tokens")},
            {"name": "Cache read",
             "tokens": _int(last, "cache_read_input_tokens", "cache_read_tokens")},
            {"name": "Cache write",
             "tokens": _int(last, "cache_creation_input_tokens", "cache_write_tokens")},
        ]
        return {
            "totalTokens": total,
            "maxTokens": max_tokens,
            "rawMaxTokens": raw_max_tokens,
            # Snake-case alias for ``_streaming_context_info`` which
            # also reads these (different code paths normalize via
            # camelCase or snake_case depending on the caller).
            "total_tokens": total,
            "max_tokens": max_tokens,
            "raw_max_tokens": raw_max_tokens,
            "percentage": round(pct, 1),
            "categories": categories,
            "mcpTools": [],
            "mcp_tools": [],
            "auto_compact_degraded": self._low_auto_compaction_session
            == (self._bound_transcript_session_id or self.id),
            "reported_model": reported_model,
            "reported_context_window": reported_window,
        }

    def _on_transcript_usage(self, usage: dict) -> None:
        """Tailer ``on_usage`` hook: an assistant entry carried a fresh
        usage block — fold it into the live context snapshot NOW.

        Fires once per API call while a turn is in flight. This is what
        makes the context gauge real-time: before this hook, usage sat in
        the tailer's turn buffer until the closing ``stop_hook_summary``,
        so a long tool-loop turn showed the PREVIOUS turn's context for
        its entire duration — the gauge lagged by a whole turn.

        Sync on purpose (the tailer calls it between entries in its read
        loop, where an await would reopen the mid-chunk transcript-swap
        race). The state update lands immediately — pull-based readers
        (the heartbeat reconciler's ``context_used_pct``, the
        streaming-status endpoint's ``get_context_info``) see it on
        their next read — while the push side (``context_usage`` SSE +
        nudge evaluation) rides a fire-and-forget task.

        Coalescing: if an emit task is already in flight we skip
        scheduling another — the in-flight one reads current state at
        each step, and the turn-complete emit always runs and carries
        the final value, so nothing is lost. This also serializes
        ``_emit_context_usage_event`` bodies, keeping the nudge latch
        check-and-set free of concurrent interleavings.
        """
        if not isinstance(usage, dict) or not usage:
            return
        self.usage.last_usage = dict(usage)
        if (
            self._ctx_usage_emit_task is not None
            and not self._ctx_usage_emit_task.done()
        ):
            return
        self._ctx_usage_emit_task = asyncio.create_task(
            self._guarded_context_usage_emit(),
            name=f"tmux_ctx_emit:{self.agent_name}",
        )

    async def _guarded_context_usage_emit(self) -> None:
        """Exception fence for the fire-and-forget mid-turn emit task.

        ``_emit_stream_event`` swallows its own errors, but the nudge
        paths (``_enqueue_autorestart_nudge`` / ``_enqueue_internal_prompt``)
        can raise — an unobserved task exception would just splat into
        the loop's default handler. Telemetry must never look like a
        crash.
        """
        try:
            await self._emit_context_usage_event()
        except Exception as e:
            _log(
                f"tmux[{self.agent_name}]: mid-turn context emit raised "
                f"({type(e).__name__}: {e})"
            )

    async def _emit_context_usage_event(self) -> None:
        """Emit a ``context_usage`` SSE event and a ``restart_nudge``
        when the cumulative token total crosses the agent's
        ``restart_threshold_pct``.

        The nudge is one-shot per crossing: once we've fired above the
        threshold, we don't fire again until the total drops below it
        (e.g. after a /compact). This protects against a cascade of
        nudges every turn at high context.
        """
        info = self.get_context_info()
        await self._emit_stream_event(
            {
                "type": "context_usage",
                "agent_name": self.agent_name,
                **info,
            }
        )

        threshold = self._effective_restart_threshold_pct()
        pct = info.get("percentage", 0.0) or 0.0
        if pct >= threshold and not self._restart_nudge_fired:
            self._restart_nudge_fired = True
            await self._emit_stream_event(
                {
                    "type": "restart_nudge",
                    "agent_name": self.agent_name,
                    "percentage": pct,
                    "threshold_pct": threshold,
                    "total_tokens": info["totalTokens"],
                    "max_tokens": info["maxTokens"],
                }
            )
            # Drive the action, not just the notification. The SSE event
            # above informs the UI / observers; this delivers the restart
            # directive INTO the agent's own next turn so something
            # actually happens. Gated by PINKY_CONTEXT_AUTORESTART_NUDGE
            # (default on; set "0" to fall back to notify-only for soak /
            # kill-switch). Latch above guarantees one nudge per crossing.
            if os.environ.get("PINKY_CONTEXT_AUTORESTART_NUDGE", "1") != "0":
                await self._enqueue_autorestart_nudge(
                    total=info["totalTokens"],
                    max_tokens=info["maxTokens"],
                    pct=pct,
                )
        elif pct < threshold and self._restart_nudge_fired:
            # Re-arm the latch once context drops back below threshold
            # (e.g. /compact ran). Next crossing will fire a fresh nudge.
            self._restart_nudge_fired = False

        # Soft context-watermark nudge (#614). Unlike the restart_nudge
        # above (SSE-to-UI only), this injects a one-time reminder INTO the
        # agent's REPL telling it to checkpoint + context_restart at a
        # natural break. It sits strictly below the hard threshold: if usage
        # is already at/above the hard line, that path owns the response and
        # we don't double-act (issue #614 "hard wins"). Fires once per
        # crossing; re-arms when usage drops back below the soft line.
        #
        # ``threshold`` here is the EFFECTIVE hard threshold
        # (``_effective_restart_threshold_pct``, post-#618), not the raw 80%.
        # That matters on 1M-context models where the hard line drops to
        # ~41% (the 400k cap): the soft band must follow it down to
        # [soft, ~41%) so the nudge never fires ABOVE the real restart point
        # (which would invert the escalation — soft after hard). Gating on
        # the effective threshold keeps "soft strictly below hard" true on
        # both 200k and 1M windows. (Dymok #614/#618 integration.)
        soft_threshold = self._soft_nudge_threshold_pct()
        if 0 < soft_threshold < threshold:
            if soft_threshold <= pct < threshold and not self._soft_nudge_fired:
                self._soft_nudge_fired = True
                await self._emit_stream_event(
                    {
                        "type": "context_nudge_soft",
                        "agent_name": self.agent_name,
                        "percentage": pct,
                        "threshold_pct": soft_threshold,
                        "total_tokens": info["totalTokens"],
                        "max_tokens": info["maxTokens"],
                    }
                )
                await self._enqueue_internal_prompt(
                    build_context_nudge_prompt(pct, soft_threshold),
                    reason="context_nudge_soft",
                    wait_for_completion=False,
                )
            elif pct < soft_threshold and self._soft_nudge_fired:
                self._soft_nudge_fired = False

    async def _enqueue_autorestart_nudge(
        self, *, total: int, max_tokens: int, pct: float
    ) -> None:
        """Deliver the restart-for-sanity directive into the agent's own turn.

        The companion ``restart_nudge`` SSE event tells the UI / observers;
        this tells the *agent*. Routed through ``_enqueue_internal_prompt``
        so it rides the normal turn queue without polluting the
        user-visible conversation (no conversation_store append, no chat
        routing). The agent is asked to author its own continuation via
        ``save_my_context`` *before* ``context_restart`` — the daemon
        can't write a meaningful wake_action, which is exactly why a clean
        restart (fresh slate + agent-authored handoff) beats an in-place
        ``/compact`` at this depth.

        Tail-enqueued (not ``front``): any user turns already queued are
        answered first, then the restart. The alternative — jumping the
        restart ahead of pending user work — trades responsiveness for a
        slightly tighter context bound; left as a follow-up call for
        review. One nudge per crossing (caller latched).
        """
        prompt = build_context_autorestart_prompt(total, max_tokens, pct)
        # MUST stay fire-and-forget (wait_for_completion=False). This runs
        # inside the tailer's _handle_turn_complete callback — the very code
        # that SETS turn completion events. Waiting here for THIS nudge's
        # completion would block the single tailer task on an event only a
        # future stop-hook (drained by that same task) can set: a self-
        # deadlock, bounded only by timeout_sec. Do not "improve" this to
        # wait_for_completion=True. (Dymok #618 review.)
        await self._enqueue_internal_prompt(prompt, reason="context_autorestart_nudge")

    def _take_scheduler_turn_ends(self) -> list[Callable[[], bool]]:
        """Keep receipts on their own turn if a late Codex terminal marker arrives."""
        stop_id, self._scheduler_stop_id = self._scheduler_stop_id, None
        if stop_id and self._scheduler_turn_id and stop_id != self._scheduler_turn_id:
            return []
        self._scheduler_turn_id = None
        ends, self._scheduler_turn_ends = self._scheduler_turn_ends, []
        return ends

    async def _handle_turn_complete(self, response: TurnResponse) -> None:
        """Tailer callback — fired once per ``stop_hook_summary`` entry.

        Mirrors StreamingSession's per-turn dispatch: feed the
        conversation store, fire response_callback, fire stream_event
        for analytics. cost_callback is a no-op for tmux (subscription
        billing, no per-turn cost) but we still fire stream_event so
        usage telemetry is visible.

        **#560 — concurrent dispatch.** Each stop hook pops the OLDEST
        in-flight meta from ``_inflight_metas`` (FIFO). Internal-vs-
        external + per-turn completion event come from the popped
        entry's own fields — NOT from ``_inflight_turn`` (which under
        concurrent dispatch may already point at a later turn that's
        also pasted). This is the deque equivalent of PR #543's
        internal-prompt branch.

        Critical-section discipline (Murzik review point #6): the
        synchronous block at the top — popleft, set ``completion_event``,
        advance ``_head_started_at``, set back-compat ``_turn_done`` —
        runs without ``await`` so concurrent stop hooks (in practice
        serialized by the tailer's single-task read loop, but defended
        here too) can't interleave with deque mutation. The async
        callback chain (``conversation_store.append`` is sync, but
        ``_emit_stream_event`` / ``_response_callback`` / context-budget
        emission ARE awaited) runs AFTER, against local copies of the
        popped state. By the time we await anything, the deque is
        consistent.

        Empty-on-pop defense (Murzik review point #7): if a stop hook
        arrives with an empty deque (race, stale tailer, double-fire,
        force_restart in-flight), log and bail. Do NOT synthesize routing
        metadata — that would resurrect the #496 Case 1 defect with a
        twist (route to wrong chat from an empty/zero state).
        """
        # ── Critical section: synchronous deque mutation + signals ────
        # Commit before callbacks can trigger a restart, including when an
        # earlier Stop already popped the routing entry before dequeue.
        # Detach even on failure so an unrelated successful turn cannot close it.
        turn_ends = self._take_scheduler_turn_ends()
        if turn_ends and not response.prevented_continuation and response.stop_reason in (
            "", "end_turn", "stop_sequence", "stop_hook_summary", "task_complete",
        ):
            for record_end in turn_ends:
                if not record_end():
                    # Don't wait out another busy timeout for each folded wake.
                    break
        # #731: a Stop hook means the model yielded — no foreground tool is
        # executing, so any remaining in-flight tool entries are leaked (a lost
        # PostToolUse finish-POST). Clear them here so the next turn's wedge
        # verdict can't be spuriously extended by a stale entry.
        self._inflight_tool_calls.clear()
        if not self._inflight_metas:
            # No meta to pop. Stop hook arrived without a dispatch
            # behind it — most commonly an AUTONOMOUS turn (background-
            # task notification, harness re-invocation) that never had a
            # daemon dispatch; also race/stale tailer. Bail on the
            # callback chain; routing must NOT be synthesized. But the
            # turn DID end: clear per-turn live-activity state and tell
            # the UI, or Chat.svelte shows stale thinking dots + frozen
            # activity log until the next dispatched turn completes.
            _log(
                f"tmux[{self.agent_name}]: stop hook with empty inflight_metas "
                f"(autonomous turn / race) — skipping callback chain"
            )
            self._current_activity = ""
            self._current_thinking = ""
            self._activity_log = []
            await self._emit_stream_event(
                {
                    "type": "turn_completed",
                    "agent_name": self.agent_name,
                    "stop_reason": response.stop_reason,
                    "usage": response.usage,
                    "duration_ms": response.duration_ms,
                    "assistant_entry_count": response.assistant_entry_count,
                    "tool_use_count": len(response.tool_uses),
                    "autonomous": True,
                }
            )
            self._notify_scheduler_idle_if_ready()
            return

        entry = self._inflight_metas.popleft()
        self._record_unreceipted_scheduler_paste(entry)
        # A racing prompt can make this Stop retire a turn's local FIFO meta
        # before Claude emits that prompt's contentless dequeue row. Preserve
        # every native occurrence until dequeue: unresolved receipt owners stay
        # live, while ordinary/already-accepted owners become tombstones. Deleting
        # either kind here shifts every later occurrence and can make an equal
        # scheduler prompt consume the wrong ticket.
        if not self._turn_has_unresolved_acceptance(entry.turn):
            self._retire_acceptance_evidence(entry.turn)
        if (
            self._fresh_context_respawn_grace_until
            and self._fresh_context_respawn_epoch
            and entry.fresh_context_epoch
            == self._fresh_context_respawn_epoch
        ):
            grace_was_active = (
                time.monotonic() < self._fresh_context_respawn_grace_until
            )
            self._fresh_context_respawn_grace_until = 0.0
            self._fresh_context_respawn_epoch = 0
            if grace_was_active:
                _log(
                    f"tmux[{self.agent_name}]: first correlated post-fresh "
                    f"turn completed; respawn grace ended"
                )
        # Unblock any wait_for_completion caller for THIS entry's turn
        # before the awaitable callbacks run — keeps the caller's wakeup
        # tight (no waiting on conversation_store / response_callback /
        # stream_event latency). Idempotent: ``.set()`` on a set Event
        # is a no-op.
        if entry.completion_event is not None and not entry.completion_event.is_set():
            entry.completion_event.set()
        # Advance the head-age watchdog (Murzik review point #1). If
        # entries remain, the NEW head's clock starts NOW so it gets
        # its own ``_TURN_DONE_TIMEOUT_SEC`` window. If the deque is
        # empty, the watchdog has nothing to age.
        if self._inflight_metas:
            self._head_started_at = time.time()
        else:
            self._head_started_at = None
        # Back-compat advisory signal. Worker no longer gates on this
        # (#560), but tests + external observers still listen.
        self._turn_done.set()
        # ``_has_completed_turn`` gates the restart_guard: once ANY
        # turn has completed in this session's lifetime, force_restart
        # asks the guard whether unsaved state should block teardown.
        # Pre-#560 the worker set this after observing ``_turn_done``;
        # under concurrent dispatch the worker no longer waits between
        # turns, so the canonical "first completion" signal moves here.
        self._has_completed_turn = True
        # ── End critical section ──────────────────────────────────────

        is_internal = entry.internal
        thinking_text = (response.thinking or "").strip()
        thinking_blocks = [thinking_text] if thinking_text else []
        thinking_chars = len(thinking_text)

        # Surface the latest completed thinking block briefly during turn
        # finalization. Live streaming of tmux thinking requires tailer-side
        # incremental events; this mirrors SDK state shape without leaving stale
        # thinking in status after the turn completes.
        if thinking_text:
            self._current_thinking = thinking_text

        # Log to conversation store. role=assistant. Skip for internal
        # turns so wake-prompt responses don't pollute the user-visible
        # conversation history (the response is still in the JSONL
        # transcript for audit).
        if not is_internal and self._conversation_store and response.text:
            try:
                if thinking_blocks:
                    self._conversation_store.append(
                        self.id,
                        "assistant",
                        response.text,
                        metadata={"thinking": thinking_blocks},
                    )
                else:
                    self._conversation_store.append(
                        self.id, "assistant", response.text,
                    )
            except Exception as e:
                _log(
                    f"tmux[{self.agent_name}]: conversation_store.append "
                    f"raised: {e}"
                )

        # Context-budget watchdog (task #95): accumulate per-turn usage
        # into ``self.usage`` so ``stats`` + ``get_context_info`` surface
        # cumulative + last-turn numbers. Tmux agents have been blind to
        # their own context window forever — without this they can't
        # make their own /compact / restart / sleep calls. The transcript
        # tailer already pulled the usage dict out of each assistant
        # entry's ``usage`` block; we just need to fold it into the
        # session-level dataclass and emit it.
        # #860: normalize transport-specific usage schemas ONCE, before any
        # consumer (accumulation, pricing, analytics, context gauge) reads it.
        if isinstance(response.usage, dict):
            response.usage = self._normalize_turn_usage(response.usage)
        self._record_turn_usage(response)
        # #648 — forward per-turn usage to analytics + cost tracking so
        # tmux agents reach live Analytics / lifetime-cost parity with the
        # SDK path. Must follow ``_record_turn_usage`` (it bumps
        # ``total_turns``, used as the analytics turn_seq).
        self._log_turn_cost_and_analytics(response)
        await self._emit_context_usage_event()

        # Stream event for analytics (usage / duration). Named
        # ``turn_completed`` to match StreamingSession + CodexSession
        # (see ``streaming_session.py:942`` and ``codex_session.py:753``)
        # — Chat.svelte's SSE handler listens for ``turn_completed`` so
        # the UI clears pending-assistant-stream state at turn end.
        await self._emit_stream_event(
            {
                "type": "turn_completed",
                "agent_name": self.agent_name,
                "stop_reason": response.stop_reason,
                "usage": response.usage,
                "duration_ms": response.duration_ms,
                "assistant_entry_count": response.assistant_entry_count,
                "tool_use_count": len(response.tool_uses),
                "thinking_chars": thinking_chars,
                "thinking_block_count": len(thinking_blocks),
            }
        )

        # Response callback — the broker-routing payload. Includes the
        # captured inbound metadata (from the popped deque entry, NOT
        # the legacy single-dict cell) so the broker can route the reply.
        # Skip for internal turns: no chat target, and the metadata is
        # intentionally empty (see ``_deliver_turn``).
        if (
            not is_internal
            and self._response_callback
            and (response.text or response.tool_uses)
        ):
            try:
                meta = entry.meta
                turn_result = replace(
                    response,
                    agent_name=self.agent_name,
                    session_id=self.id,
                    platform=meta.get("platform", ""),
                    chat_id=meta.get("chat_id", ""),
                    message_id=meta.get("message_id", ""),
                    used_outreach_tools=any(
                        _is_outreach_tool(
                            tool_use.get("tool", "") or tool_use.get("name", "")
                        )
                        for tool_use in response.tool_uses
                    ),
                )
                result = self._response_callback(turn_result)
                if asyncio.iscoroutine(result):
                    await result
            except Exception as e:
                _log(
                    f"tmux[{self.agent_name}]: response_callback raised: {e}"
                )

        # NOTE: deque pop + completion_event + ``_turn_done`` + head-age
        # advance all happened in the critical section at the top.
        # Don't re-emit them here — that would (a) double-fire events
        # on a now-stale ``entry``, and (b) defeat the "fire before
        # awaits so waiters wake promptly" discipline. This block used
        # to clear ``_inflight_meta = {}`` and set ``_turn_done`` /
        # ``completion_event``; under #560 the deque carries the state.

        # Reset per-turn live-activity state so the next turn starts
        # clean. Without this the polling endpoint ``/streaming/status``
        # keeps returning the previous turn's accumulated activity log
        # and Chat.svelte's thinking-bubble shows stale tool calls
        # blending across turns. ``_current_activity`` clears the
        # "Bash — ..." chip in the UI; ``_current_thinking`` clears the
        # reasoning preview; ``_activity_log`` clears the scrollback. The
        # chip-strip from PR #528 has its own per-turn lifetime on the client
        # and is unaffected.
        self._current_activity = ""
        self._current_thinking = ""
        self._activity_log = []

        # Deferred live effort (model/effort selector): an
        # ``apply_effort_live`` call that arrived mid-turn armed
        # ``_pending_live_effort``. The work just drained — type it into
        # the now-idle REPL. Fire-and-forget task: the apply sequence
        # sleeps between sends, and this callback runs on the tailer's
        # read loop, which must not stall.
        self._schedule_pending_effort_if_idle()
        self._notify_scheduler_idle_if_ready()

    def _notify_scheduler_idle_if_ready(self) -> None:
        """Report an idle pane after transport-specific reconciliation."""
        if getattr(self, "_defer_scheduler_idle_notify", False):
            return
        if (
            self.state == SessionState.CONNECTED
            and not self._inflight_metas
            and self._inflight_turn is None
            and self._message_queue.empty()
        ):
            _notify_turn_idle(self._config, self.agent_name)

    async def handle_stop_failure(
        self,
        error_type: str,
        message: str = "",
        session_id: str = "",
    ) -> bool:
        """Resolve the in-flight turn when Claude Code reports a StopFailure.

        Issue #108 — close the turn-end-detection gap. The transcript
        tailer detects turn-end ONLY via ``system/stop_hook_summary``
        entries, which terminal API-error / StopFailure turns don't
        reliably emit. Without this, a failed turn wedges at the HEAD of
        ``_inflight_metas`` until the 10-minute ``_inflight_watchdog``
        force-restarts the session — the caller's ``completion_event``
        never fires, the chat gets no reply, and the deque ages for the
        full timeout.

        The ``StopFailure`` hook (#584) already POSTs a typed, explicitly
        terminal signal; this makes that POST the authoritative turn-end
        marker for failed turns (avoids the ``type==user``/``tool_result``
        ambiguity a transcript-scan heuristic would hit). Called by the
        ``/transport/stop-failure`` endpoint AFTER its existing logging +
        auth-alert routing, so #584's behavior is fully preserved.

        Behavior:

        - **Empty ``_inflight_metas``** → idempotent no-op. The turn
          already resolved (a real ``stop_hook_summary`` landed first, or
          a prior StopFailure POST cleared it). Log + return ``False``.
          Deliberately does NOT drain or synthesize: there is no in-flight
          turn to fail, and draining here could discard a legitimately
          accumulating *next* turn's partial buffer.
        - **Non-empty** → synthesize a ``TurnResponse`` carrying
          ``stop_reason="stop_failure:<error_type>"`` and feed it through
          ``_handle_turn_complete``. That reuses the full FIFO machinery:
          popleft the oldest meta, fire its ``completion_event``, advance
          ``_head_started_at`` so the next entry (FIFO advance: A fails →
          B becomes head) gets its own fresh timeout window, set the
          back-compat ``_turn_done``, and — for external turns — fire
          ``response_callback`` so the waiting caller learns the turn
          ended. Internal-turn suppression (no conversation_store append,
          no response_callback) is honored by ``_handle_turn_complete``
          unchanged. The tailer's in-progress buffer is drained FIRST — in
          the same no-await span as the synchronous pop — so (a) partial
          failed-turn text can't bleed into the next real
          ``stop_hook_summary``, and (b) a late ``stop_hook_summary``
          arriving while a queued turn (B) is the new head is absorbed
          silently (empty buffer → the tailer's ``is_empty`` branch never
          fires the callback) instead of falsely completing B. On the
          single-inflight path a late stop hook likewise finds an empty
          buffer / empty deque and is a harmless no-op (no double callback).
          See the drain-ordering note at the call site for why
          drain-after-await reopens the FIFO window.

        ``session_id`` is **log context only** — never a routing/match
        gate. A mismatch or empty value must NOT block unwedging the only
        live in-flight turn: the hook's ``session_id`` and the tailer's
        notion of the current turn can legitimately differ across a
        ``--continue`` resume.

        Returns ``True`` if an in-flight turn was resolved, ``False`` on
        the idempotent empty-deque path.
        """
        error_type = (error_type or "unknown").strip() or "unknown"
        sid_ctx = f" [session_id={session_id}]" if session_id else ""

        if not self._inflight_metas:
            self._scheduler_turn_ends.clear()
            _log(
                f"tmux[{self.agent_name}]: StopFailure ({error_type}) with no "
                f"in-flight turn — idempotent no-op{sid_ctx}"
            )
            return False

        _log(
            f"tmux[{self.agent_name}]: StopFailure ({error_type}) resolving "
            f"in-flight turn (deque depth={len(self._inflight_metas)}){sid_ctx}"
        )

        # Synthesize a terminal turn payload to route through the normal
        # completion path. ``_handle_turn_complete`` reads ``response.text``
        # (not the tailer buffer), so the synthesized text is what reaches
        # the caller — a human-legible failure note.
        synthesized = TurnResponse(
            text=message or f"Claude Code turn failed: {error_type}",
            stop_reason=f"stop_failure:{error_type}",
            usage={},
        )

        # Drain the tailer's in-progress turn buffer BEFORE resolving — in
        # the same no-await span as the synchronous deque pop at the top of
        # ``_handle_turn_complete`` (no event-loop yield occurs between this
        # drain and that pop). This ordering is load-bearing for the FIFO
        # case (Murzik review, PR #585): when A fails while B is queued
        # behind it, ``_handle_turn_complete`` pops A synchronously but then
        # awaits its stream/context/response_callback chain while B is the
        # NEW head. If the failed turn's partial assistant text were still
        # buffered, a late ``stop_hook_summary`` read by the tailer DURING
        # those awaits would fire ``_handle_turn_complete`` again and falsely
        # pop/complete B — the tailer fires its callback only when the buffer
        # is non-empty (``_read_and_dispatch``: ``closes_turn and not
        # is_empty``); an empty buffer takes the silent ``is_empty`` drain
        # branch and never fires. Draining first guarantees that late stop
        # hook finds an empty buffer and is absorbed silently, so B stays in
        # flight. Draining AFTER the await reopens exactly this window.
        # Guarded + best-effort: a drain hiccup must not block the resolve.
        # Mirrors the drain discipline in ``_stop_tailer`` /
        # ``set_transcript_path``.
        if self._tailer is not None:
            try:
                self._tailer.drain_buffer()
            except Exception as e:
                _log(
                    f"tmux[{self.agent_name}]: StopFailure drain_buffer "
                    f"raised: {e}"
                )

        await self._handle_turn_complete(synthesized)
        return True

    async def _start_tailer(self) -> None:
        """Construct (if needed) + start the transcript tailer, then arm
        the per-spawn first-bind state.

        Called from ``_spawn_tmux_repl`` after every REPL boot —
        including ``force_restart`` / ``attempt_reconnect`` paths where
        ``_stop_tailer`` previously ran but the tailer **instance** is
        intentionally retained so stats and last-known path survive.

        Two responsibilities, split clearly:

        1. **Construction (first call only):** discover an initial
           transcript path, build the ``TmuxTranscriptTailer``, seek
           to EOF on an existing file (or accept the placeholder for
           cold start). Subsequent calls re-use the instance.
        2. **Per-spawn arming (every call):** arm
           ``_tailer_first_bind_pending = True`` and (re)schedule the
           ``#565`` delayed recovery task. This MUST run on every
           ``_start_tailer`` invocation, not just the first one —
           Murzik's PR #566 round-1 review pointed out that the
           retained-instance respawn path skipped both pieces of
           setup, silently breaking ``#564``'s first-bind seek and
           ``#565``'s recovery for any second-and-later spawn.

        See ``set_transcript_path`` for what consumes the flag and
        ``_attempt_first_bind_recovery`` for what the scheduled task
        does on the deadline.
        """
        self._clear_fold_history()
        if self._tailer is None:
            # ── Construction (first call only) ──────────────────────
            # Reused names need SessionStart; a lost hook leaves them pending.
            guessed = (
                self._discover_post_launch_transcript_path()
                if self._last_launch_forced_fresh else self._discover_transcript_path()
            )
            # Even if guessed is None (cold start, no transcript yet)
            # we still construct the tailer so ``notify_tail()`` works
            # as soon as the SessionStart hook reports a path. Use a
            # placeholder path that ``.exists()`` returns False for —
            # the tailer's read_once handles that gracefully.
            path = guessed or _PLACEHOLDER_TRANSCRIPT_PATH
            self._tailer = TmuxTranscriptTailer(
                transcript_path=path,
                on_turn_complete=self._handle_turn_complete,
                agent_name=self.agent_name,
                # #515 self-heal excludes pre-launch history, even if the
                # previous session's shutdown write lands after a new bind.
                # This bound method reads the current launch's snapshot on
                # each poll, including when this tailer survives a respawn.
                # The tailer's #291 mtime floor remains a second guard.
                path_discovery=self._discover_post_launch_transcript_path,
                # Mid-turn context gauge: surface each assistant
                # entry's usage block as it lands so context% tracks
                # the live window instead of freezing at the previous
                # turn's value for the whole in-flight turn.
                on_usage=self._on_transcript_usage,
                # Scheduler receipts require an exact user/dequeue transcript
                # observation; successful external-pane keystrokes are weaker.
                on_entry=self._on_transcript_entry,
                # #984: a real bind that never appears on disk means Claude
                # Code has never taken its first turn. Force one harmless
                # internal turn instead of waiting unboundedly for a receipt
                # source that cannot exist yet.
                on_bound_path_wedge=self._on_bound_path_wedge,
                owned_projects=self._transcript_ownership,
                discovery_floor=(
                    self._transcript_discovery_floor if self._last_launch_forced_fresh else 0.0
                ),
            )
            await self._tailer.start()
            if guessed is None:
                _log(
                    f"tmux[{self.agent_name}]: tailer started with placeholder "
                    f"path — awaiting SessionStart hook to report actual transcript"
                )
            else:
                # Fresh discovery reads from byte zero; resume keeps the
                # EOF defense against replaying historical turns.
                try:
                    self._tailer.set_offset(
                        0 if self._last_launch_forced_fresh else guessed.stat().st_size
                    )
                except OSError:
                    # File disappeared between exists() check and
                    # stat() — race with Claude Code rotating /
                    # clearing the project dir. Fall through with
                    # offset=0; the hook will reset us shortly.
                    pass
                _log(
                    f"tmux[{self.agent_name}]: tailer started at {guessed} "
                    f"(offset={self._tailer.offset})"
                )
        else:
            # ── Re-spawn (force_restart, attempt_reconnect) ─────────
            # Tailer instance retained across ``_stop_tailer``;
            # restart its background task. Path + offset are
            # intentionally preserved so a same-path resume sees its
            # own EOF (Murzik's PR #496 round-3 Case 2'' relies on
            # the path-equality guard in ``set_transcript_path``).
            # The new REPL's path may differ (force_fresh_context_once
            # creates a new JSONL); the per-spawn arming below lets
            # the upcoming ``set_transcript_path`` or the delayed
            # recovery handle that rebind correctly.
            await self._tailer.start()

        # ── Per-spawn arming (every call) ───────────────────────────
        # Issue #563/#564: arm the first-bind flag so the next
        # ``set_transcript_path`` call (or the #565 delayed recovery)
        # can seek to byte 0 on fresh launches. Pre-PR-#566-round-2
        # this lived inside the construction branch — Murzik's review
        # caught that ``force_restart()`` → ``_stop_tailer`` →
        # ``_start_tailer`` (retained instance) skipped the arming.
        # Result was that any second-or-later fresh-launch spawn
        # silently lost the #564 first-bind seek AND the #565
        # delayed recovery for the rest of its lifetime.
        self._tailer_first_bind_pending = True
        # Preserve the candidate snapshot taken before process creation.
        self._first_bind_wait_logged = False

        # Issue #570: reset the wake-prompt readiness gate to a fresh
        # unset Event on every spawn. The previous spawn's event may
        # have been set (SessionStart hook fired) or pending (hook
        # never arrived) — either way it's stale for the new REPL.
        # Reassigning the binding is safe under asyncio's
        # single-threaded model: no awaiter can hold a reference to
        # the old Event between this line and the next paste because
        # the worker that would await it is started AFTER
        # ``_start_tailer`` returns (see ``_spawn_tmux_repl`` order).
        # Plan/Murzik review note: don't try to ``.clear()`` the
        # existing event — a stale waiter from the old spawn could
        # race-reset it back to unset while the new spawn's hook is
        # firing. Fresh binding is unambiguous.
        self._session_ready_event = asyncio.Event()

        # Issue #565: schedule a fresh delayed recovery for this
        # spawn. Cancel any leftover task from a previous spawn
        # defensively — ``_stop_tailer`` also cancels, but a future
        # caller might skip ``_stop_tailer``, and double-scheduling
        # would race two recoveries against one spawn.
        if (
            self._first_bind_recovery_task is not None
            and not self._first_bind_recovery_task.done()
        ):
            self._first_bind_recovery_task.cancel()
        self._first_bind_recovery_task = asyncio.create_task(
            self._delayed_first_bind_recovery()
        )

    def _on_bound_path_wedge(self, path: Path, bind_age: float) -> None:
        """Force one harmless turn so Claude Code creates its bound JSONL."""
        if self.state != SessionState.CONNECTED:
            _log(
                f"tmux[{self.agent_name}]: ignoring bound-path wedge while "
                f"state={self.state.value} path={path}"
            )
            return
        existing = self._transcript_materialize_task
        if existing is not None and not existing.done():
            return
        _log(
            f"tmux[{self.agent_name}]: forcing transcript-initialization "
            f"turn after bound path stayed absent {bind_age:.1f}s"
        )
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            _log(
                f"tmux[{self.agent_name}]: cannot force transcript "
                "initialization without a running event loop"
            )
            return
        task = loop.create_task(
            self._enqueue_internal_prompt(
                _TRANSCRIPT_MATERIALIZE_PROMPT,
                reason="wake_transcript_materialize",
                front=True,
                verify_submission=True,
            )
        )
        self._transcript_materialize_task = task

        def _done(done: asyncio.Task[None]) -> None:
            if self._transcript_materialize_task is done:
                self._transcript_materialize_task = None
            if not done.cancelled() and done.exception() is not None:
                error = done.exception()
                _log(
                    f"tmux[{self.agent_name}]: transcript-initialization "
                    f"enqueue failed ({type(error).__name__}: {error})"
                )

        task.add_done_callback(_done)

    async def _delayed_first_bind_recovery(self) -> None:
        """Poll for a late transcript; teardown cancellation propagates."""
        if self._last_launch_used_continue:
            return
        deadline = time.monotonic() + _FIRST_BIND_RECOVERY_CAP_SEC
        while self._tailer is not None and self._tailer_first_bind_pending:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                _log(
                    f"TRANSCRIPT_FIRST_BIND_MISSING agent={self.agent_name} "
                    f"waited_s={_FIRST_BIND_RECOVERY_CAP_SEC:g} "
                    f"prelaunch={len(self._prelaunch_transcripts)} "
                    f"current={Path(self._tailer.transcript_path).name}"
                )
                return
            await asyncio.sleep(min(_FIRST_BIND_RECOVERY_DELAY_SEC, remaining))
            try:
                self._attempt_first_bind_recovery()
            except Exception as e:  # defensive — must never crash a task
                _log(
                    f"tmux[{self.agent_name}]: #565 first-bind recovery raised "
                    f"({type(e).__name__}: {e})"
                )

    def _attempt_first_bind_recovery(self) -> None:
        """Issue #565 — recover from the bind-never-arrives case on a
        fresh launch with prior history.

        The pre-#565 self-heal in ``TmuxTranscriptTailer`` only fires
        when the current watched path is **missing**. That covers the
        cold-start placeholder flavor (the placeholder path doesn't
        exist on disk). It does **not** cover the fresh-launch-with-
        prior-history flavor: ``_start_tailer`` discovers an OLD real
        JSONL via mtime scan, seeks the tailer to its EOF, and waits
        for the SessionStart hook. If the hook never arrives, the
        tailer remains bound to the stale path forever — the existing
        self-heal's ``self._path.exists()`` early-return blocks it.

        Recovery decision needs ``_tailer_first_bind_pending`` and
        ``_last_launch_used_continue``, which the tailer doesn't know
        about — keep it here at ``TmuxSession``. Route the rebind through
        the call-site-only ``_set_transcript_path_internal`` method so the
        existing first-bind seek-to-start path (PR #564) handles the seek +
        flag-consume without making a missing external session id a trust
        discriminator. The #496 continue-launch reply-spam defense remains
        intact for the predicate-evaluates-False branch.

        No-op when:
          - Continue launch (predicate-False, EOF defense preserved).
          - First-bind flag already consumed by the explicit hook.
          - Tailer has been torn down (``_stop_tailer`` ran).
          - Discovery returns None (no real transcript on disk yet).

        An eligible path already found by the tailer's self-heal consumes
        the pending flag without seeking or opening the readiness gate.
        """
        # Guard: only fresh launches need recovery — continue launches
        # already seek EOF for #496 reply-spam defense.
        if self._last_launch_used_continue:
            return
        # Guard: explicit hook bind already arrived → flag consumed →
        # nothing to recover.
        if not self._tailer_first_bind_pending:
            return
        # Guard: tailer was torn down before the deadline (e.g.
        # ``_stop_tailer`` was called between sleep completion and the
        # recovery firing). Cancellation usually catches this, but
        # the gap between sleep return and ``_attempt`` is non-zero.
        if self._tailer is None:
            return
        try:
            discovered = self._discover_post_launch_transcript_path()
        except Exception as e:
            _log(
                f"tmux[{self.agent_name}]: #565 recovery discovery raised ({type(e).__name__}: {e})"
            )
            return
        if discovered is None:
            if not self._first_bind_wait_logged:
                self._first_bind_wait_logged = True
                _log(
                    f"tmux[{self.agent_name}]: #565 recovery: "
                    "no post-launch transcript yet — polling"
                )
            return
        # Discovery can be satisfied by the tailer's independent self-heal.
        # Acknowledge it without rewinding bytes already consumed.
        if Path(discovered) == Path(self._tailer.transcript_path):
            if isinstance(self._tailer, TmuxTranscriptTailer):
                self._tailer.set_transcript_path(discovered)
                self._transcript_discovery_floor = 0.0
            self._tailer_first_bind_pending = False
            _log(
                f"tmux[{self.agent_name}]: #565 recovery: first bind already satisfied by self-heal"
            )
            return
        _log(
            f"tmux[{self.agent_name}]: #565 first-bind recovery — no "
            f"explicit bind in {_FIRST_BIND_RECOVERY_DELAY_SEC}s, "
            f"rebinding {self._tailer.transcript_path} → {discovered}"
        )
        # Routes through the standard first-bind path → seeks to byte 0
        # and consumes the ``_tailer_first_bind_pending`` flag (PR #564).
        self._set_transcript_path_internal(discovered)

    async def _stop_tailer(self) -> None:
        """Stop the tailer if running. Idempotent.

        Murzik's PR #496 round-3 Case 2'' fix: ALSO drain the tailer's
        in-progress turn buffer. The round-2 drain inside
        ``set_transcript_path`` only fires when the path actually
        changes — but ``claude --continue`` after ``force_restart``
        resumes the same JSONL path, so the path-equality guard skips
        the drain and partial assistant text from the killed session
        would survive into the next session's first turn.

        ``_stop_tailer`` is the single semantic "session ended"
        boundary that covers both the new-path and same-path cases —
        drain here unconditionally and the path-equality guard in
        ``set_transcript_path`` becomes belt-and-suspenders rather
        than the sole defense.

        Issue #565: cancel any pending first-bind recovery task before
        the tailer goes away — otherwise the task can wake after
        ``_stop_tailer`` and call ``set_transcript_path`` against a
        stopped tailer. The ``_attempt_first_bind_recovery`` method
        also re-checks ``self._tailer is None`` defensively.
        """
        self._clear_fold_history()
        if (
            self._first_bind_recovery_task is not None
            and not self._first_bind_recovery_task.done()
        ):
            self._first_bind_recovery_task.cancel()
        self._first_bind_recovery_task = None
        if (
            self._transcript_materialize_task is not None
            and not self._transcript_materialize_task.done()
        ):
            self._transcript_materialize_task.cancel()
        self._transcript_materialize_task = None
        # Cancel any in-flight mid-turn context emit — it belongs to the
        # session that just ended; the next spawn re-emits fresh state.
        if (
            self._ctx_usage_emit_task is not None
            and not self._ctx_usage_emit_task.done()
        ):
            self._ctx_usage_emit_task.cancel()
        self._ctx_usage_emit_task = None
        if self._tailer is not None:
            try:
                await self._tailer.stop()
            except Exception as e:
                _log(f"tmux[{self.agent_name}]: tailer.stop raised: {e}")
            # Discard any partial turn state. Doing this AFTER stop()
            # means we don't race the tail loop's _read_and_dispatch
            # (the loop is cancelled by stop()).
            try:
                self._tailer.drain_buffer()
            except Exception as e:
                _log(
                    f"tmux[{self.agent_name}]: tailer.drain_buffer raised: {e}"
                )
            # Keep the instance — notify_tail() before next spawn is a no-op
            # but reusing the instance preserves stats across reconnects.
        # A replacement pane's first Stop cannot finish the interrupted turn.
        self._scheduler_turn_ends.clear()
        self._scheduler_turn_id = self._scheduler_stop_id = None

    def _project_dir(self) -> Path:
        """Return Claude Code's ``~/.claude/projects/<encoded-cwd>`` path
        for this agent's working_dir. The directory may not exist yet —
        callers must handle that case.

        ``encoded-cwd``: Claude Code slugs the absolute cwd by replacing
        every non-alphanumeric character with ``-`` (the JS encoder is
        ``cwd.replace(/[^a-zA-Z0-9]/g, '-')``). For an absolute path the
        leading ``/`` therefore becomes the leading ``-`` — e.g.
        ``/Users/oleg/foo`` → ``-Users-oleg-foo`` and
        ``/Users/oleg/.pulse-v2/x`` → ``-Users-oleg--pulse-v2-x`` (the
        dot collapses to a dash too). Mirroring that exactly is what
        lets the glob target the real directory.

        **History (this is a real bug fix, not cosmetics):** the prior
        implementation was ``"-" + str(cwd).replace("/", "-")``. Because
        ``str(cwd)`` already starts with ``/`` (which the replace turns
        into a leading ``-``), prepending another ``-`` produced a
        *double-dash* path (``--Users-oleg-...``) that never exists on
        disk. ``_has_prior_transcript()`` then always returned False, so
        ``_build_claude_cmd`` never passed ``--continue`` — every tmux
        restart silently cold-started a fresh conversation, dropping all
        prior context. It also dropped dot-containing paths
        (``.pulse-v2``). Using Claude Code's actual slug algorithm fixes
        both. See ``test_project_dir_matches_claude_code_encoding``.
        """
        cwd = Path(self._config.working_dir or ".").resolve()
        # Match Claude Code's encoder exactly: every non-alphanumeric char
        # → '-'. For an absolute path the leading '/' yields the leading
        # '-' on its own; do NOT prepend an extra dash (that was the bug).
        encoded = claude_project_slug(cwd)
        # Container agents (#638): claude runs with CLAUDE_CONFIG_DIR set to
        # <working_dir>/.claude-container INSIDE the container — and because
        # the working_dir is bind-mounted at the SAME absolute path, that
        # config dir (and the transcripts under its projects/) is visible to
        # this host-side daemon at the identical path. Without this branch
        # the tailer looks in the daemon user's ~/.claude, finds nothing,
        # and the whole response pipeline is dead for container agents.
        # NOTE: the slug still encodes the agent's cwd — identical in- and
        # out-of-container because of the same-path mount.
        if self._container_agent() is not None:
            wd = (self._config.working_dir or "").strip()
            if wd and Path(wd).is_absolute():
                from pinky_daemon.provisioning import container_config_dir

                return Path(container_config_dir(wd)) / "projects" / encoded
        # Dedicated-config-dir LOCAL agent (#550/Picard): claude runs with
        # CLAUDE_CONFIG_DIR=<working_dir>/.claude-local, so its transcripts live
        # under that config dir's projects/, not the shared ~/.claude. Without
        # this branch the tailer watches ~/.claude and never sees the agent's
        # conversation. Helper returns "" for every non-dedicated/non-local
        # agent, so the shared path below is unchanged for them.
        dedicated_config_dir = self._dedicated_config_dir()
        if dedicated_config_dir:
            return Path(dedicated_config_dir) / "projects" / encoded
        return Path.home() / ".claude" / "projects" / encoded

    def _has_prior_transcript(self) -> bool:
        """True iff at least one ``*.jsonl`` transcript exists for this
        agent's cwd. Used by ``_build_claude_cmd`` to decide whether
        ``claude --continue`` is safe (issue #511).

        ``claude --continue`` exits with code 1 when no prior transcript
        exists for cwd. On detached tmux that exit silently reaps the
        session (the command ran and exited, no remain-on-exit) while
        ``tmux new-session`` itself returned 0 — leaving the Python
        state machine in CONNECTED against a dead REPL. Gate
        ``--continue`` on this check to avoid that wedge.
        """
        project_dir = self._project_dir()
        if not project_dir.exists():
            return False
        try:
            return any(project_dir.glob("*.jsonl"))
        except OSError:
            return False

    def _discover_transcript_path(self) -> Path | None:
        """Best-effort guess at the transcript path before SessionStart
        hook reports it.

        Claude Code stores transcripts at
        ``~/.claude/projects/<encoded-cwd>/<session-id>.jsonl``. We glob
        the project dir (see ``_project_dir``) and return the newest
        .jsonl. If none exist yet (cold start before claude writes
        anything) returns None; the SessionStart hook will repoint us
        once it fires.

        Assumption: each PinkyBot agent has a unique working_dir
        (``data/agents/<name>/`` by convention). If two agents ever
        share a cwd, this mtime-glob would cross-talk and the wrong
        agent's tailer might be repointed at another's transcript. The
        SessionStart hook's path-update is the authoritative correction
        either way; this is a startup race window only.
        """
        project_dir = self._project_dir()
        if not project_dir.exists():
            return None
        try:
            jsonls = sorted(
                project_dir.glob("*.jsonl"),
                key=lambda p: p.stat().st_mtime,
                reverse=True,
            )
        except OSError:
            return None
        return jsonls[0] if jsonls else None

    def _transcript_candidates(self) -> Iterator[tuple[Path, float]]:
        """Enumerate eligible transcripts for snapshots and recovery discovery."""
        yield from _regular_transcript_candidates(self._project_dir().glob("*.jsonl"))

    def _is_own_transcript(self, path: Path) -> bool:
        """The default runtime has a dedicated transcript directory per workspace."""
        return True

    def _discover_post_launch_transcript_path(self) -> Path | None:
        """Find a new transcript path, excluding history modified at shutdown."""
        discovery_floor = (
            self._tailer.discovery_floor
            if isinstance(self._tailer, TmuxTranscriptTailer)
            else self._transcript_discovery_floor
        )
        candidates = sorted(
            (
                (path, mtime)
                for path, mtime in self._transcript_candidates()
                if path not in self._prelaunch_transcripts
                and (self._trace_transport_kind != "tmux_claude"
                     or not self._last_launch_forced_fresh
                     or discovery_floor <= 0.0
                     or mtime >= discovery_floor - _RETIRE_DISCOVERY_ALLOWANCE_SEC)
            ),
            key=lambda candidate: candidate[1],
            reverse=True,
        )
        for path, _ in candidates[:_DISCOVERY_SCAN_LIMIT]:
            if self._is_own_transcript(path):
                return path
        return None

    def _prepend_message_queue(self, turns: list[_QueuedTurn]) -> None:
        """Put ``turns`` ahead of the existing backlog without changing FIFO."""
        if not turns:
            return
        backlog: list[_QueuedTurn] = []
        while not self._message_queue.empty():
            try:
                backlog.append(self._message_queue.get_nowait())
            except asyncio.QueueEmpty:
                break
        for turn in turns:
            self._message_queue.put_nowait(turn)
        for turn in backlog:
            self._message_queue.put_nowait(turn)

    async def _message_worker(self) -> None:
        """Drain ``_message_queue``, pasting each turn into the tmux pane.

        **#560 — concurrent dispatch.** Pre-#560 the worker dispatched
        each turn and then awaited ``_turn_done`` before pulling the
        next one. That serialization protected the single
        ``_inflight_meta`` cell from being clobbered (Pushok's PR #496
        round-2 fix), at the cost of making mid-turn steering impossible
        — a second ``send()`` while a turn ran sat invisibly in the
        queue until the first turn's stop_hook_summary landed.

        Under the deque-based design the worker no longer awaits
        between dispatches. ``_deliver_turn`` appends each successful
        paste's meta to ``_inflight_metas``; ``_handle_turn_complete``
        pops them FIFO. The watchdog (``_inflight_watchdog``) handles
        the "stop hook never fires" failure mode by aging the deque
        head and force_restarting if it exceeds ``_TURN_DONE_TIMEOUT_SEC``
        — replacing the pre-#560 per-iter timeout.

        Murzik #522 round-1 (data-loss fix), preserved: the worker keeps
        the current turn IN-HAND across transient failures via
        ``self._inflight_turn``. The previous shape — ``get()`` a turn,
        run ``_deliver_turn``, let any exception fall through the
        catch-all — silently dropped messages when the context-lock
        gate raised: the queue had already coughed up the message,
        and the except handler logged-but-didn't-requeue. The new
        shape:

        - Only ``get()`` from the queue when ``_inflight_turn is None``.
        - ``_ContextLockDeferral`` is TRANSIENT — sleep
          ``_TRANSIENT_RETRY_BACKOFF_SEC`` and loop without touching
          ``_inflight_turn``, so the next iteration retries the SAME
          turn against the SAME REPL.
        - Any other exception (paste-fail, dead-pane, etc.) is treated
          as PERMANENT — clear ``_inflight_turn`` and follow the
          existing handler semantics (disconnect on dead-pane).

        Note: prior to #525, there was a pre-paste idle-prompt readiness
        gate (#522) and a rate-limit-wait band-aid (#524). Both were
        removed: the gate waited for a pane signal (bare ``❯``) that
        Claude Code's splash never produces, so it killed every cold-
        start. ``paste_text`` is designed to handle splash-state paste
        (splash dismisses on input focus); we trust that path.
        """
        _log(f"tmux[{self.agent_name}]: message worker started")
        delivery_timeouts = 0
        try:
            while self.state == SessionState.CONNECTED:
                # Only pull a new turn when nothing is inflight. After
                # a transient failure or a force_restart, ``_inflight_turn``
                # carries the previous turn so it gets retried instead of
                # silently dropped (Murzik #522 round-1).
                if self._inflight_turn is None:
                    self._inflight_turn = await self._message_queue.get()
                    delivery_timeouts = 0
                turn = self._inflight_turn
                reload_guard = self._wake_context_reload_guard_for(turn)
                if reload_guard is not None and reload_guard.original_seen:
                    await self._emit_wake_submission_escalation(
                        reload_guard.original_turn,
                        rung="broker_context_reload_drain",
                        outcome="LATE_SUBMISSION_DETECTED",
                        detail="fallback_aborted_before_paste",
                    )
                    self._clear_wake_context_reload_guard(reload_guard)
                    self._inflight_turn = None
                    continue
                try:
                    self._processing = True
                    if await self._deliver_turn(turn) is False:
                        self._inflight_turn = None
                        continue
                    self._stats["turns"] += 1
                    if reload_guard is not None:
                        detail = (
                            "conditional_guard_covers_post_check_late_original"
                            if reload_guard.original_seen
                            else "conditional_context_reload_pasted"
                        )
                        await self._emit_wake_submission_escalation(
                            reload_guard.original_turn,
                            rung="broker_context_reload_drain",
                            outcome="succeeded",
                            detail=detail,
                        )
                        self._clear_wake_context_reload_guard(reload_guard)
                    # Success — paste landed, meta appended to the
                    # deque. ``_has_completed_turn`` advances when the
                    # first stop_hook_summary pops anything (see
                    # ``_handle_turn_complete``). Worker clears its
                    # in-hand turn and immediately iterates to the
                    # next queued message — no _turn_done wait under
                    # #560. CC's native queued-prompt feature absorbs
                    # the second/third/Nth pasted turn while the first
                    # is still running.
                    self._inflight_turn = None
                except _SchedulerDeliveryCancelled:
                    _log(
                        f"tmux[{self.agent_name}]: scheduler delivery "
                        f"cancelled before paste"
                    )
                    self._inflight_turn = None
                    continue
                except _ContextLockDeferral as e:
                    # Transient: lock file present. Don't touch
                    # _inflight_turn or any deque state — _deliver_turn
                    # raised BEFORE pasting, so no meta was appended.
                    _log(
                        f"tmux[{self.agent_name}]: turn deferred "
                        f"(context lock); retrying in "
                        f"{_TRANSIENT_RETRY_BACKOFF_SEC}s ({e})"
                    )
                    await asyncio.sleep(_TRANSIENT_RETRY_BACKOFF_SEC)
                    continue
                except _WakeSubmissionFallbackQueued:
                    # The original wake is terminal-False and its distinct
                    # CONTEXT-RELOAD instruction now sits in the broker queue.
                    # Do not count the failed wake as a turn or an error; clear
                    # it so the worker advances to the fallback handoff.
                    self._inflight_turn = None
                    continue
                except _WakeSubmissionLateDetected:
                    # A transcript row proved the original wake started after
                    # its receipt froze False.  Accounting remains negative,
                    # but recovery must stop instead of adding a second
                    # semantically equivalent continuation.
                    self._inflight_turn = None
                    continue
                except _WakeSubmissionRecoveryScheduled:
                    # The recovery task owns teardown/re-spawn.  Exit this old
                    # worker immediately so no backlog can overtake recovery.
                    self._inflight_turn = None
                    return
                except Exception as e:
                    # For an ordinary turn, a tmux command timeout (``_run``'s
                    # 5s subprocess ceiling) is transient: keep the turn in
                    # hand and retry with a bounded budget. That retry is
                    # state-clean only for ordinary turns. Once a verified
                    # wake's initial paste_text has timed out, no pane snapshot
                    # or pre-paste boolean can prove a retry safe: an exact row
                    # can arrive while the retry is suspended between
                    # load-buffer and paste-buffer. Enter the wake's one-way
                    # receipt/Enter-only/fail-closed verifier instead. This
                    # branch can never return to worker re-paste.
                    if (
                        isinstance(e, TimeoutError)
                        and self._wake_requires_submission_receipt(turn)
                    ):
                        try:
                            await self._finish_submitted_turn(turn)
                        except Exception as finish_e:
                            e = finish_e
                        else:
                            self._stats["turns"] += 1
                            self._inflight_turn = None
                            continue
                    if (
                        isinstance(e, TimeoutError)
                        and not self._wake_requires_submission_receipt(turn)
                        and delivery_timeouts + 1 < _DELIVERY_TIMEOUT_RETRY_LIMIT
                    ):
                        delivery_timeouts += 1
                        # DUPLICATE-SUBMIT WINDOW: a timeout on the final
                        # send-keys Enter can expire after tmux already
                        # processed the paste+submit; re-pasting would
                        # then run a side-effecting turn twice. Check the
                        # pane for the pasted prompt first -- if it is
                        # there, finish bookkeeping instead of re-pasting
                        # (an extra Enter submits a parked prompt and is
                        # a no-op on an empty input box).
                        if await self._timed_out_turn_landed(turn):
                            _log(
                                f"tmux[{self.agent_name}]: delivery timed "
                                f"out but the prompt reached the pane; "
                                f"recording delivery instead of re-pasting"
                            )
                            # A verified wake must still wait for its exact
                            # transcript receipt. Its verifier owns bounded
                            # Enter-only retries; the legacy blind Enter is
                            # retained only for ordinary turns.
                            if not self._wake_requires_submission_receipt(turn):
                                try:
                                    await self._tmux.send_keys("", enter=True)
                                except Exception as enter_e:
                                    _log(
                                        f"tmux[{self.agent_name}]: post-timeout "
                                        f"submit Enter failed: {enter_e}"
                                    )
                            try:
                                await self._finish_submitted_turn(turn)
                            except Exception as finish_e:
                                # Fall through to the permanent-failure cleanup
                                # below. In particular, never turn an exhausted
                                # wake receipt into a worker success.
                                e = finish_e
                            else:
                                self._stats["turns"] += 1
                                if reload_guard is not None:
                                    detail = (
                                        "conditional_guard_covers_post_check_"
                                        "late_original"
                                        if reload_guard.original_seen
                                        else "conditional_context_reload_pasted"
                                    )
                                    await self._emit_wake_submission_escalation(
                                        reload_guard.original_turn,
                                        rung="broker_context_reload_drain",
                                        outcome="succeeded",
                                        detail=detail,
                                    )
                                    self._clear_wake_context_reload_guard(
                                        reload_guard
                                    )
                                self._inflight_turn = None
                                continue
                        else:
                            _log(
                                f"tmux[{self.agent_name}]: turn delivery timed "
                                f"out (attempt {delivery_timeouts}/"
                                f"{_DELIVERY_TIMEOUT_RETRY_LIMIT}); retrying in "
                                f"{_TRANSIENT_RETRY_BACKOFF_SEC}s"
                            )
                            await asyncio.sleep(_TRANSIENT_RETRY_BACKOFF_SEC)
                            continue
                    # Permanent failure (paste-buffer/send-keys failed,
                    # dead-pane, tailer-state corruption, etc.). Drop
                    # the inflight turn so we don't redeliver into a
                    # broken pane on the next iteration.
                    if reload_guard is not None:
                        await self._emit_wake_submission_escalation(
                            reload_guard.original_turn,
                            rung="broker_context_reload_drain",
                            outcome="failed",
                            detail=f"fallback_delivery_raised_{type(e).__name__}",
                        )
                        self._clear_wake_context_reload_guard(reload_guard)
                    self._stats["errors"] += 1
                    _log(f"tmux[{self.agent_name}]: turn delivery raised: {e}")
                    # _deliver_turn already re-armed _turn_done and
                    # fired the per-turn completion_event on the explicit
                    # !ok branch (Murzik review point #2); defensively
                    # re-arm _turn_done here in case some other path
                    # raised (e.g. tailer state corruption, paste_text
                    # itself raising before the !ok handler ran).
                    self._turn_done.set()
                    # Issue #547: a wait_for_completion=True caller for
                    # THIS turn must unblock even when delivery raised
                    # before _deliver_turn's own completion_event branch.
                    # Idempotent — .set() on an already-set Event is a
                    # no-op.
                    if (
                        turn.completion_event is not None
                        and not turn.completion_event.is_set()
                    ):
                        turn.completion_event.set()
                    if (
                        turn.scheduler_delivery is not None
                        and not turn.scheduler_delivery.done()
                    ):
                        turn.scheduler_delivery.set_result(False)
                    self._resolve_submission_receipt(turn, False)
                    # The message is being dropped; tell the chat that
                    # sent it instead of leaving the user with dead
                    # silence (daemon-log-only failures are invisible
                    # from Telegram/Discord).
                    await self._notify_delivery_failure(turn)
                    self._inflight_turn = None
                    # Task #90: dead-pane/dead-container already scheduled
                    # disconnect from inside _deliver_turn. Exit the worker
                    # cleanly so we don't retry into the now-being-torn-down
                    # pane. The watchdog also exits when CONNECTED → DEAD.
                    if isinstance(e, _DeadRuntimeError) or _is_dead_runtime_stderr(str(e)):
                        return
                finally:
                    self._processing = False
        except asyncio.CancelledError:
            _log(f"tmux[{self.agent_name}]: worker cancelled")
        except Exception as e:
            _log(f"tmux[{self.agent_name}]: worker error: {e}")

    async def _notify_delivery_failure(self, turn: _QueuedTurn) -> None:
        """Route a delivery-failure notice back to the chat that sent
        ``turn``.

        Called when the worker gives up on an external turn (permanent
        paste failure or exhausted timeout retries). The message was
        already popped from ``_message_queue`` and will not be
        redelivered; without this the sender gets no signal at all.
        Terminal wake turns notify the owner once per actual session spawn.
        Other internal turns have no chat target, so they are skipped.
        Failure-tolerant: a broken callback must not take the worker
        down with it.
        """
        if turn.internal and turn.reason.startswith("wake_"):
            await self._report_terminal_wake_failure(turn)
            return
        if turn.internal or not self._response_callback:
            return
        notice = TurnResponse(
            agent_name=self.agent_name,
            session_id=self.id,
            platform=turn.platform,
            chat_id=turn.chat_id,
            message_id=turn.message_id,
            text=(
                "[delivery error] Your message could not be delivered to "
                "the agent's session and was dropped. Please resend it."
            ),
            stop_reason="delivery_error",
        )
        try:
            result = self._response_callback(notice)
            if asyncio.iscoroutine(result):
                await result
        except Exception as e:
            _log(
                f"tmux[{self.agent_name}]: delivery-failure notice "
                f"callback raised: {e}"
            )

    async def _report_terminal_wake_failure(self, turn: _QueuedTurn) -> None:
        if not turn.internal or not turn.reason.startswith("wake_"):
            return
        if not turn.wake_terminal_reported:
            turn.wake_terminal_reported = True
            await self._emit_stream_event({
                "type": "wake_prompt_submission_unverified", "agent_name": self.agent_name,
                "reason": turn.reason, "submit_attempts": turn.wake_submit_attempts,
                "latency_ms": turn.wake_submission_latency_ms, "terminal": True,
            })
        if self._wake_owner_alerted or turn.wake_owner_alerted:
            return
        self._wake_owner_alerted = True
        turn.wake_owner_alerted = True
        callback = self._config.wake_failure_callback
        if callback is not None:
            try:
                result = callback(
                    self.agent_name,
                    f"Wake submission unverified: agent={self.agent_name} reason={turn.reason} "
                    f"submit_attempts={turn.wake_submit_attempts} "
                    f"latency_ms={turn.wake_submission_latency_ms}",
                )
                if asyncio.iscoroutine(result):
                    await result
            except Exception as exc:
                _log(f"tmux[{self.agent_name}]: wake failure alert callback failed ({type(exc).__name__})")

    async def _timed_out_turn_landed(self, turn: _QueuedTurn) -> bool:
        """Capture-pane check: did a timed-out delivery actually land?

        A tmux command timeout can expire AFTER tmux processed the
        command -- notably ``paste_text``'s final send-keys Enter -- so
        blindly re-pasting would submit the turn a second time and
        side-effecting instructions would run twice. Look for the head
        of the prompt's first line in the pane: if it is visible, the
        paste reached the pane (parked in the input area or already
        submitted into the scrollback) and the worker must NOT re-paste.

        Returns False when the probe fails or the marker is too short
        to be unambiguous -- the worker then falls back to a plain
        retry, accepting the narrow duplicate window over the certainty
        of a dropped message. Best-effort by design: a capture-pane
        that itself times out yields False, never an exception.
        """
        return await self._probe_prompt_landed(turn) == "landed"

    async def _probe_prompt_landed(
        self, turn: _QueuedTurn,
    ) -> Literal["landed", "absent", "unknown"]:
        """Keep failed pane observations distinct from a confirmed missing marker."""
        marker = ""
        for line in turn.prompt.splitlines():
            line = line.strip()
            if line:
                marker = line[:_PANE_MARKER_CHARS]
                break
        if len(marker) < _PANE_MARKER_MIN_CHARS:
            return "unknown"
        try:
            result = await self._tmux.capture_pane()
        except Exception:
            return "unknown"
        if not result.ok:
            return "unknown"
        return "landed" if marker in (result.stdout or "") else "absent"

    async def _probe_wake_prompt_landed(self, turn: _QueuedTurn) -> str:
        try:
            async with asyncio.timeout(_WAKE_PROMPT_PROBE_BUDGET_SEC):
                for index in range(len(_WAKE_PROMPT_PROBE_RETRY_DELAYS) + 1):
                    result = await self._probe_prompt_landed(turn)
                    if result != "unknown" or self._receipt_accepted(turn.submission_receipt):
                        return result
                    if index < len(_WAKE_PROMPT_PROBE_RETRY_DELAYS):
                        await _async_sleep(_WAKE_PROMPT_PROBE_RETRY_DELAYS[index])
                        if self._receipt_accepted(turn.submission_receipt):
                            return "unknown"
        except TimeoutError:
            pass
        return "unknown"

    def _wake_receipt_timeout_sec(self) -> float:
        timeout = _WAKE_SUBMISSION_RECEIPT_TIMEOUT_SEC
        if self._wake_launch_history is not None and self._wake_launch_history.in_launch_storm():
            timeout = _WAKE_SUBMISSION_STORM_RECEIPT_TIMEOUT_SEC
        return min(timeout, _WAKE_SUBMISSION_MAX_RECEIPT_TIMEOUT_SEC)

    def _main_transcript_age(self, now: float) -> float | None:
        """Seconds since the main transcript was last written, or None.

        None when the path is the cold-start placeholder, missing, or
        unstattable — absence of evidence (callers treat None as "no growth"
        so a real stall isn't masked). Single source of truth for both
        ``_transcript_recently_grew`` (bool) and ``_watchdog_liveness`` (age).
        """
        tailer = self._tailer
        path = getattr(tailer, "transcript_path", None) if tailer else None
        if not path:
            return None
        try:
            mtime = Path(path).stat().st_mtime
        except OSError:
            return None
        return now - mtime

    def _transcript_recently_grew(self, now: float, window: float) -> bool:
        """True if the transcript file was written within ``window`` seconds.

        A growing transcript means the REPL is actively emitting output (a
        long or streaming turn), so it is NOT wedged. Returns False when the
        path is the cold-start placeholder, missing, or unstattable —
        absence of evidence is treated as "not growing" so the caller falls
        through to the idle/wedged checks rather than masking a real stall.
        """
        age = self._main_transcript_age(now)
        return age is not None and age < window

    def _capture_transcript_occurrence_ticket(
        self,
    ) -> _TranscriptOccurrenceTicket:
        """Snapshot the active transcript identity and EOF before one paste.

        The transcript user row can be written before ``paste_text`` returns,
        so the boundary must be sampled immediately before the physical paste,
        not during post-paste metadata recording. A missing-but-bound path is a
        cold-start allocation ticket at byte zero; the first materialized file
        may reserve rows from its beginning but cannot positively certify them
        without independent occurrence-bound evidence.
        """
        tailer = self._tailer
        raw_path = getattr(tailer, "transcript_path", None) if tailer else None
        if not raw_path:
            return _TranscriptOccurrenceTicket(None, None, None)
        try:
            path = Path(raw_path)
        except (TypeError, ValueError):
            return _TranscriptOccurrenceTicket(None, None, None)
        if path == _PLACEHOLDER_TRANSCRIPT_PATH:
            # Before first bind, a fresh launch materializes its file after
            # paste. On --continue, first bind does not seek_to_start, so old
            # identical rows are not emitted as new acceptance evidence.
            return _TranscriptOccurrenceTicket(
                path, None, 0, anchor_start=0, anchor=b"", captured_at_ns=time.time_ns(),
            )
        try:
            # Preserve the fail-safe distinction between a missing path and an
            # inaccessible bound path. Identity never comes from this lookup;
            # the opened descriptor below is the sole identity authority.
            path.stat()
        except FileNotFoundError:
            return _TranscriptOccurrenceTicket(
                path,
                None,
                0,
                anchor_start=0,
                anchor=b"",
                captured_at_ns=time.time_ns(),
            )
        except OSError:
            return _TranscriptOccurrenceTicket(path, None, None)

        snapshot = _snapshot_transcript_boundary(
            path, owned_predicate=self._transcript_predicate(),
            expected_identity=self._transcript_expected_identity(path),
        )
        if snapshot is None:
            return _TranscriptOccurrenceTicket(path, None, None)
        identity, offset, anchor_start, anchor, captured_at_ns = snapshot
        return _TranscriptOccurrenceTicket(
            path,
            identity,
            offset,
            anchor_start=anchor_start,
            anchor=anchor,
            captured_at_ns=captured_at_ns,
        )

    def _transcript_predicate(self):
        projects = self._transcript_ownership
        return (lambda opened: opened.parent in projects) if projects is not None else None

    def _transcript_expected_identity(self, path: Path):
        return None

    def _open_transcript(self, path: Path, identity=None):
        predicate = self._transcript_predicate()
        return open_owned_transcript(path, predicate) if predicate else path.open("rb")

    def _clear_fold_history(self) -> None:
        history = getattr(self, "_fold_history", None)
        if history is None:
            self._fold_history = FoldHistoryIndex(anchor_bytes=_TRANSCRIPT_BOUNDARY_ANCHOR_BYTES)
        else:
            history.clear()
        self._fold_history_bound_path = None

    def _observe_fold_history_path(self) -> None:
        raw_path = getattr(self._tailer, "transcript_path", None) if self._tailer else None
        try:
            path = Path(raw_path) if raw_path is not None else None
        except (TypeError, ValueError):
            path = None
        if not hasattr(self, "_fold_history") or path != self._fold_history_bound_path:
            self._clear_fold_history()
            self._fold_history_bound_path = path

    def _warm_fold_history(self, budget: int | None = None, *, skip_paths=()) -> int:
        available = _FOLD_HISTORY_WARMUP_BYTES if budget is None else budget
        limit = min(available, _FOLD_HISTORY_WARMUP_BYTES, _PHANTOM_TRANSCRIPT_SCAN_BYTES)
        if limit <= 0 or not isinstance(self._tailer, TmuxTranscriptTailer):
            return available
        self._observe_fold_history_path()
        path = self._fold_history_bound_path
        if path is None or path == _PLACEHOLDER_TRANSCRIPT_PATH or path in skip_paths:
            return available
        try:
            opened = self._open_transcript(path)
            if opened is None:
                self._fold_history.discard(path)
                return available
            with opened as handle:
                current = handle
                for _ in range(4):
                    if hasattr(current, "fileno"):
                        break
                    current = current._wrapped
                stat = os.fstat(current.fileno())
                result = self._fold_history.read(
                    handle, path, (stat.st_dev, stat.st_ino), limit,
                )
                return available - (limit - result.remaining)
        except Exception:
            self._fold_history.discard(path)
            return available

    def _phantom_consumption_verdicts(
        self, candidates: list[_InflightMeta]
    ) -> list[bool | None]:
        """Certify paste-bound user rows, folded spans, and exact fold chains.

        ``True`` proves this exact occurrence was accepted, ``False`` means
        no paste-bound occurrence was proved (including allocation-only rows
        from a lost epoch), and ``None`` means the transcript evidence was
        unavailable (the historical fail-safe drain remains in force).

        Already accepted candidates still participate in FIFO row allocation:
        acceptance outranks a missing fallback row, but an earlier accepted
        duplicate must claim its own row so that row cannot falsely certify a
        later unaccepted duplicate.
        """
        # Per candidate: opened physical source, allocation boundary, whether
        # row-local post-ticket proof is available, and the conservative result
        # when no paste-bound row can be proved.
        self._observe_fold_history_path()
        sources: list[_TranscriptCandidateSource | None] = []
        handles: dict[_TranscriptSourceKey, object] = {}
        source_paths: dict[_TranscriptSourceKey, Path] = {}
        scan_starts: dict[_TranscriptSourceKey, int] = {}
        # One reconciliation gets one bounded synchronous-read budget across
        # every physical transcript source, including boundary-anchor reads.
        budget_remaining = _PHANTOM_TRANSCRIPT_SCAN_BYTES
        anchor_checks: dict[
            tuple[_TranscriptSourceKey, int, int, bytes],
            bool,
        ] = {}

        def _descriptor(handle: object) -> int:
            """Reach the real descriptor through transparent test wrappers."""
            current = handle
            for _ in range(4):
                fileno = getattr(current, "fileno", None)
                if fileno is not None:
                    return int(fileno())
                current = getattr(current, "_wrapped")
            raise AttributeError("opened transcript has no file descriptor")

        with ExitStack() as stack:
            for entry in candidates:
                ticket_had_path = entry.transcript_path_at_paste is not None
                path = entry.transcript_path_at_paste
                if path is None:
                    tailer = self._tailer
                    path = (
                        getattr(tailer, "transcript_path", None)
                        if tailer
                        else None
                    )
                try:
                    transcript = Path(path) if path is not None else None
                except (TypeError, ValueError):
                    transcript = None
                if transcript is None:
                    sources.append(None)
                    continue

                try:
                    opened_handle = self._open_transcript(
                        transcript, entry.transcript_file_identity_at_paste,
                    )
                    if opened_handle is None:
                        sources.append(None)
                        continue
                    handle = stack.enter_context(opened_handle)
                    descriptor = _descriptor(handle)
                    opened = os.fstat(descriptor)
                except (AttributeError, OSError, TypeError, ValueError):
                    sources.append(None)
                    continue

                key = (opened.st_dev, opened.st_ino)
                source_paths.setdefault(key, transcript)
                handles.setdefault(key, handle)
                ticket_identity = entry.transcript_file_identity_at_paste
                offset = entry.transcript_offset_at_paste

                # Allocation is broader than proof. A candidate whose ticket
                # capture failed still claims an equal physical row in FIFO
                # order, but that row cannot turn its unavailable verdict into
                # positive acceptance.
                if ticket_identity is None or offset is None:
                    allocation_start = 0
                    proof_available = False
                    # A bound path whose descriptor ticket failed is
                    # unavailable. A legacy/pathless entry inspected through
                    # the current tailer is provenance-lost and non-positive.
                    fallback: bool | None = None if ticket_had_path else False
                elif ticket_identity == key:
                    start = max(0, offset)
                    anchor_start = entry.transcript_anchor_start_at_paste
                    anchor = entry.transcript_anchor_at_paste
                    guard_valid = (
                        entry.transcript_ticket_captured_at_ns is not None
                        and anchor_start is not None
                        and anchor is not None
                        and anchor_start >= 0
                        and len(anchor) <= _TRANSCRIPT_BOUNDARY_ANCHOR_BYTES
                        and anchor_start + len(anchor) == start
                    )
                    epoch_stable = False
                    if guard_valid:
                        check_key = (key, start, anchor_start, anchor)
                        cached = anchor_checks.get(check_key)
                        if cached is not None:
                            epoch_stable = cached
                        elif len(anchor) <= budget_remaining:
                            try:
                                current_anchor = os.pread(
                                    descriptor,
                                    len(anchor),
                                    anchor_start,
                                )
                            except OSError:
                                guard_valid = False
                            else:
                                budget_remaining -= len(current_anchor)
                                epoch_stable = (
                                    len(current_anchor) == len(anchor)
                                    and current_anchor == anchor
                                    and opened.st_size >= start
                                )
                                anchor_checks[check_key] = epoch_stable
                        else:
                            guard_valid = False

                    proof_available = guard_valid
                    if epoch_stable:
                        allocation_start = start
                    else:
                        # Same-inode epoch loss scans from byte zero for FIFO
                        # reservation. Positive proof, if any, is decided per
                        # row against the captured suffix below.
                        allocation_start = 0
                    fallback = False
                else:
                    # A different opened inode is allocation-only regardless
                    # of pathname timing, timestamps, or matching content.
                    allocation_start = 0
                    proof_available = False
                    fallback = False

                source = (
                    key,
                    allocation_start,
                    proof_available,
                    fallback,
                )
                sources.append(source)
                scan_starts[key] = min(
                    scan_starts.get(key, allocation_start),
                    allocation_start,
                )

            def _allocation_complete(
                key: _TranscriptSourceKey,
                found: list[tuple[int, int, str, bytes]],
            ) -> bool:
                """Whether every candidate on one source owns a distinct row."""
                reserved: set[int] = set()
                for entry, source in zip(candidates, sources, strict=True):
                    if source is None or source[0] != key:
                        continue
                    allocation_start = source[1]
                    for row_offset, _row_end, prompt, _raw in found:
                        if (
                            row_offset >= allocation_start
                            and row_offset not in reserved
                            and self._transcript_prompt_matches(entry.turn.prompt, prompt)
                        ):
                            reserved.add(row_offset)
                            break
                    else:
                        return False
                return True

            rows: dict[
                _TranscriptSourceKey,
                list[tuple[int, int, str, bytes]],
            ] = {}
            incomplete: set[_TranscriptSourceKey] = set()
            parsed_rows: set[_TranscriptSourceKey] = set()
            budget_exhausted: set[_TranscriptSourceKey] = set()
            for key, start in scan_starts.items():
                found: list[tuple[int, int, str, bytes]] = []
                handle = handles[key]
                try:
                    handle.seek(start)
                    while budget_remaining > 0:
                        row_offset = handle.tell()
                        read_budget = budget_remaining
                        raw = handle.readline(read_budget)
                        if not raw:
                            break
                        budget_remaining -= len(raw)
                        if not raw.endswith(b"\n"):
                            incomplete.add(key)
                            if (
                                len(raw) == read_budget
                                and os.fstat(_descriptor(handle)).st_size > handle.tell()
                            ):
                                budget_exhausted.add(key)
                            break
                        try:
                            parsed = json.loads(raw)
                        except (json.JSONDecodeError, UnicodeDecodeError):
                            continue
                        if not isinstance(parsed, dict):
                            continue
                        parsed_rows.add(key)
                        row_end = row_offset + len(raw)
                        if parsed.get("type") != "user":
                            continue
                        prompt = self._transcript_user_text(parsed)
                        if prompt is None:
                            continue
                        found.append((row_offset, row_end, prompt, raw))
                        if _allocation_complete(key, found):
                            break
                    else:
                        incomplete.add(key)
                        budget_exhausted.add(key)
                except (AttributeError, OSError, TypeError, ValueError):
                    incomplete.add(key)
                rows[key] = found

            # Phase 1 allocates exact prompt identities (bare or one strict
            # TUI envelope): each candidate claims its oldest row, including an
            # already accepted candidate whose row must not be donated to a
            # later duplicate. Exact-reserved rows are wholly unavailable to
            # containment, even for a different nested prompt.
            exact_rows: set[tuple[_TranscriptSourceKey, int]] = set()
            claims: list[_TranscriptProbeRow | None] = [None] * len(candidates)
            for index, (entry, source) in enumerate(
                zip(candidates, sources, strict=True)
            ):
                if source is None:
                    continue
                key, allocation_start, _proof_available, _fallback = source
                for row_offset, row_end, prompt, raw in rows.get(key, []):
                    occurrence = (key, row_offset)
                    if (
                        row_offset >= allocation_start
                        and occurrence not in exact_rows
                        and self._transcript_prompt_matches(entry.turn.prompt, prompt)
                    ):
                        exact_rows.add(occurrence)
                        claims[index] = _TranscriptProbeRow(
                            row_offset,
                            row_end,
                            raw,
                        )
                        break

            # Phase 2 allocates full-prompt occurrences inside folded rows to
            # candidates still lacking an exact row. One folded row may prove
            # several turns, but every character span is globally owned by at
            # most one candidate. Candidate order remains the existing FIFO.
            occupied_spans: dict[
                tuple[_TranscriptSourceKey, int],
                list[tuple[int, int]],
            ] = {}
            for index, (entry, source) in enumerate(
                zip(candidates, sources, strict=True)
            ):
                candidate_prompt = entry.turn.prompt
                if (
                    claims[index] is not None
                    or source is None
                    or not candidate_prompt
                ):
                    continue
                key, allocation_start, _proof_available, _fallback = source
                for row_offset, row_end, prompt, raw in rows.get(key, []):
                    row_key = (key, row_offset)
                    if row_offset < allocation_start or row_key in exact_rows:
                        continue
                    spans = occupied_spans.setdefault(row_key, [])
                    claimed_span = self._first_unoccupied_prompt_span(
                        prompt,
                        candidate_prompt,
                        spans,
                    )
                    if claimed_span is None:
                        continue
                    spans.append(claimed_span)
                    claims[index] = _TranscriptProbeRow(
                        row_offset,
                        row_end,
                        raw,
                    )
                    break

            # An uncertain source retains the original shared-budget scan order.
            # Cache savings must not change a later source's capped fallback.
            legacy_only = bool(incomplete) or any(source is None for source in sources)
            phase3_keys = {
                source[0]
                for index, source in enumerate(sources)
                if claims[index] is None and source is not None and bool(candidates[index].turn.prompt)
            }
            chains: dict[_TranscriptSourceKey, list[_TranscriptProbeFoldChain]] = {}
            fold_history_incomplete: set[_TranscriptSourceKey] = set()
            for key in phase3_keys:
                result = self._fold_history.read(
                    handles[key], source_paths[key], key, budget_remaining,
                    use_cache=not legacy_only,
                )
                budget_remaining = result.remaining
                chains[key] = result.chains
                if not result.complete:
                    fold_history_incomplete.add(key)
            if not legacy_only:
                budget_remaining = self._warm_fold_history(
                    budget_remaining, skip_paths={source_paths[key] for key in phase3_keys},
                )

            # Phase 3 allocates exact three-leg fold chains to candidates that
            # own no user-row claim. A chain is reserved before provenance is
            # evaluated: an unavailable or pre-ticket occurrence may cause
            # conservative under-acceptance, but it can never be donated to a
            # later equal prompt and turned into a false positive.
            chain_claims: list[list[_TranscriptProbeFoldChain]] = [
                [] for _candidate in candidates
            ]
            reserved_chains: set[tuple[_TranscriptSourceKey, int]] = set()
            for index, (entry, source) in enumerate(
                zip(candidates, sources, strict=True)
            ):
                candidate_prompt = entry.turn.prompt
                if (
                    claims[index] is not None
                    or source is None
                    or not candidate_prompt
                ):
                    continue
                key = source[0]
                # Greedily reserve every equal-prompt chain for this candidate
                # before any ticket is evaluated. Candidate FIFO plus the
                # global reservation prevents a stale/unavailable occurrence
                # from being donated forward, while any independently fresh
                # chain can still prove consumption. An equal-prompt twin may
                # conservatively starve here, which is duplicate-at-worst.
                for chain_index, chain in enumerate(chains.get(key, [])):
                    occurrence = (key, chain_index)
                    if (
                        occurrence in reserved_chains
                        or not self._transcript_prompt_matches(candidate_prompt, chain.prompt)
                    ):
                        continue
                    reserved_chains.add(occurrence)
                    chain_claims[index].append(chain)

            def _probe_row_is_paste_bound(
                entry: _InflightMeta,
                row: _TranscriptProbeRow,
                *,
                proof_available: bool,
            ) -> bool:
                """Apply the existing #1169 boundary proof to one row."""
                if not proof_available:
                    return False
                offset = entry.transcript_offset_at_paste
                anchor_start = entry.transcript_anchor_start_at_paste
                anchor = entry.transcript_anchor_at_paste
                if offset is not None and row.end > offset:
                    return True
                if (
                    offset is None
                    or anchor_start is None
                    or anchor is None
                    or row.end > offset
                ):
                    return False
                overlap_start = max(row.offset, anchor_start)
                overlap_end = min(row.end, offset)
                if overlap_start >= overlap_end:
                    return False
                prior_start = overlap_start - anchor_start
                prior_end = overlap_end - anchor_start
                current_start = overlap_start - row.offset - row.raw_start
                current_end = overlap_end - row.offset - row.raw_start
                if current_start < 0 or current_end > len(row.raw):
                    return False
                prior = anchor[prior_start:prior_end]
                current = row.raw[current_start:current_end]
                # JSONL rows are atomic: any changed byte in the captured
                # extent proves a post-ticket rewrite. An identical partial
                # overlap remains non-positive because its prefix is unknown.
                return len(prior) == len(current) and prior != current

            verdicts: list[bool | None] = []
            for index, (entry, source) in enumerate(
                zip(candidates, sources, strict=True)
            ):
                claimed = claims[index]
                claimed_chains = chain_claims[index]
                if source is not None:
                    key, _allocation_start, proof_available, fallback = source
                else:
                    key = None
                    proof_available = False
                    fallback = None

                paste_bound = (
                    claimed is not None
                    and _probe_row_is_paste_bound(
                        entry,
                        claimed,
                        proof_available=proof_available,
                    )
                )
                if claimed_chains:
                    paste_bound = key is not None and any(
                        self._fold_pair_rows_share_occurrence(
                            enqueue_offset=claimed_chain.enqueue.offset,
                            enqueue_identity=key,
                            remove_offset=claimed_chain.remove.offset,
                            remove_identity=key,
                            attachment_offset=claimed_chain.attachment.offset,
                            attachment_identity=key,
                        )
                        and all(
                            _probe_row_is_paste_bound(
                                entry,
                                row,
                                proof_available=proof_available,
                            )
                            for row in (
                                claimed_chain.enqueue,
                                claimed_chain.remove,
                                claimed_chain.attachment,
                            )
                        )
                        for claimed_chain in claimed_chains
                    )

                if entry.turn.transport_accepted:
                    verdicts.append(True)
                elif paste_bound:
                    verdicts.append(True)
                elif (
                    claimed is None
                    and key is not None
                    and bool(entry.turn.prompt)
                    and key in fold_history_incomplete
                    and (
                        key in budget_exhausted
                        or key not in incomplete
                        or key in parsed_rows
                    )
                ):
                    # A partial byte-zero reconstruction cannot classify an
                    # orphan safely. This fold-candidate verdict takes
                    # precedence over the legacy unavailable-source branch:
                    # a complete row or a budget-caused phase-1 end made the
                    # opened source available, but its fold history is
                    # ambiguous, so recovery is replay (False), not drain
                    # (None). Exceptions and genuine first-row partials
                    # retain the legacy unavailable verdict.
                    verdicts.append(False)
                elif (
                    key is not None
                    and key in incomplete
                    and (proof_available or fallback is None)
                ):
                    verdicts.append(None)
                else:
                    verdicts.append(fallback)
            return verdicts

    def _background_task_recent_age(self, now: float, window: float) -> float | None:
        """Seconds since a background task last wrote a transcript, or None.

        A blocking turn can be legitimately busy with NO main-transcript output:
        the REPL is parked on a long-running background task (a Dynamic
        Workflow, or an ``Agent`` / background tool call) whose subagents stream
        to their OWN transcript files, not the main one.
        ``_transcript_recently_grew`` only watches the main transcript, so such
        a turn looks "quiet" and the watchdog would force_restart it — killing
        the in-flight background work — ~``_TURN_DONE_TIMEOUT_SEC`` in (#692).
        This extends the "still producing output" evidence to background-task
        transcripts.

        Layout: Claude Code writes the main transcript at ``<session>.jsonl``
        and puts subagent/workflow transcripts under the sibling ``<session>/``
        directory (``subagents/`` and ``workflows/``). We derive that directory
        from the tailer's transcript path and look for any entry modified within
        the window, short-circuiting on (and returning the age of) the FIRST hit.
        None when there is no recent background write (same convention as
        ``_main_transcript_age``: absence of evidence, so the caller falls
        through to the idle/wedged checks rather than masking a real stall).
        Single source of truth for ``_background_tasks_recently_active`` (bool)
        and ``_watchdog_liveness`` (age).
        """
        tailer = self._tailer
        path = getattr(tailer, "transcript_path", None) if tailer else None
        if not path:
            return None
        try:
            path = Path(path)
        except (TypeError, ValueError):
            return None
        name = path.name
        if not name.endswith(".jsonl"):
            return None
        # ``<session>.jsonl`` → sibling ``<session>/`` dir holding background work.
        session_dir = path.with_name(name[: -len(".jsonl")])
        cutoff = now - window
        for sub in ("subagents", "workflows"):
            root = session_dir / sub
            try:
                if not root.is_dir():
                    continue
                for entry in root.rglob("*"):
                    try:
                        mtime = entry.stat().st_mtime
                    except OSError:
                        continue
                    if mtime >= cutoff:
                        return now - mtime
            except OSError:
                continue
        return None

    def _background_tasks_recently_active(self, now: float, window: float) -> bool:
        """True if a background task wrote a transcript within ``window`` seconds.

        Thin bool wrapper over ``_background_task_recent_age`` (single source of
        truth). See that method for the layout/convention rationale (#692).
        """
        return self._background_task_recent_age(now, window) is not None

    def _foreground_tool_in_flight(self, now: float) -> bool:
        """True if a FOREGROUND tool call is still running (#731).

        A single long blocking foreground tool call (e.g. a deliberate
        ``gh run watch`` up to ~10 min, or a slow build) writes nothing to the
        main transcript until it returns and — unlike a Workflow/Agent — spawns
        no subagent transcript, so both ``_transcript_recently_grew`` and
        ``_background_tasks_recently_active`` read it as "quiet". With the REPL
        legitimately ``working`` that is indistinguishable from a wedge, and the
        watchdog force_restarts a healthy turn, SIGKILLing the tool child (#731).

        The PreToolUse/PostToolUse hooks (task #93) already POST tool-start and
        tool-finish to the daemon, so ``_inflight_tool_calls`` holds the
        ``tool_use_id``s that have started but not finished — an authoritative
        "a tool is genuinely running" signal. We credit that as liveness, the
        same carve-out background tasks get.

        Bounded by ``_FOREGROUND_TOOL_ACTIVE_CEILING_SEC``: an entry older than
        the ceiling is a lost finish-POST or a genuinely hung child, so it is
        NOT credited and is pruned here (keeping the set bounded). A real stuck
        REPL therefore still recovers — just one ceiling-window later.
        """
        if not self._inflight_tool_calls:
            return False
        alive = False
        for tool_use_id, started_at in list(self._inflight_tool_calls.items()):
            if (now - started_at) >= _FOREGROUND_TOOL_ACTIVE_CEILING_SEC:
                # Suspected lost finish / hung child — stop crediting + prune.
                del self._inflight_tool_calls[tool_use_id]
                continue
            alive = True
        return alive

    async def _pane_is_animating(self) -> bool:
        """True if the tmux pane's visible content changed across two samples
        ~``_PANE_LIVENESS_SAMPLE_GAP_SEC`` apart — positive evidence the REPL is
        actively rendering/generating (#832).

        The Claude Code TUI animates a spinner + token counter + elapsed timer
        every ~1s while a turn is in flight, INCLUDING a long pure-reasoning block
        that has not yet written anything to the JSONL transcript. So a changing
        pane means "alive, just quiet" while a frozen pane means a genuinely
        wedged REPL. Self-contained (two captures, no persisted state): the
        inflight watchdog calls this only on an otherwise-"wedged" verdict, so the
        two extra ``capture-pane`` subprocesses run rarely. Any tmux failure (or a
        non-ok capture) returns False — no liveness evidence, so the caller falls
        through to the pre-#832 wedged/force_restart behavior."""
        try:
            first = await self._tmux.capture_pane(lines=_PANE_LIVENESS_CAPTURE_LINES)
            await asyncio.sleep(_PANE_LIVENESS_SAMPLE_GAP_SEC)
            second = await self._tmux.capture_pane(lines=_PANE_LIVENESS_CAPTURE_LINES)
        except Exception:
            return False
        if not (first.ok and second.ok):
            return False
        return (first.stdout or "") != (second.stdout or "")

    def _watchdog_liveness(self, now: float) -> dict:
        """Live carve-out signal for the OUTER watchdogs (#230).

        Answers "is this session's in-flight turn genuinely busy *right now*?"
        for the daemon ``SessionWatchdog`` (warn/recover) and the scheduler
        idle-sleep — the two teardown paths that, unlike the per-session
        ``_inflight_watchdog`` (#692/#731), had no background/foreground
        liveness awareness and would tear a session down mid-Workflow.

        Returns ``{"active": bool, "reason": str, "age_s": float | None}``.
        ``active`` is True ONLY when BOTH hold:

          * there is an in-flight turn (``_inflight_metas`` non-empty), AND
          * positive liveness evidence — a foreground tool in flight (#731), a
            recently-written main transcript, or a recently-written subagent/
            workflow transcript (#692), within
            ``_BACKGROUND_TASK_ACTIVE_WINDOW_SEC``.

        Computed LIVE on every call — never latched/persisted — so the carve-out
        RELEASES the instant liveness stops (a finished workflow sleeps normally;
        a turn that goes quiet is no longer exempt). Distinct from
        ``_inflight_stall_verdict``, which is age-gated on
        ``_TURN_DONE_TIMEOUT_SEC`` before it even looks: this answers "live now",
        so B/C can act the moment liveness stops while their OWN stale clocks keep
        aging behind the exemption (we never reset their timers — Murzik review).

        A bare "recent subagent dir exists" is NOT credited without an in-flight
        turn. Cheapest→costliest evidence order; first positive wins (``reason``
        is diagnostic only — ``active`` is the same regardless of which fired).
        """
        if not self._inflight_metas:
            return {"active": False, "reason": "no_inflight_turn", "age_s": None}
        # (1) Foreground tool in flight — authoritative (hook-tracked), cheapest.
        if self._foreground_tool_in_flight(now):
            ages = [now - t for t in self._inflight_tool_calls.values()]
            return {
                "active": True,
                "reason": "foreground_tool_in_flight",
                "age_s": min(ages) if ages else None,
            }
        # (2) Main transcript recently written — one stat.
        main_age = self._main_transcript_age(now)
        if main_age is not None and main_age < _BACKGROUND_TASK_ACTIVE_WINDOW_SEC:
            return {
                "active": True,
                "reason": "main_transcript_recent",
                "age_s": main_age,
            }
        # (3) Background (subagent/workflow) transcript recently written — rglob,
        # last because it's the costliest; the common long-Workflow case.
        bg_age = self._background_task_recent_age(
            now, _BACKGROUND_TASK_ACTIVE_WINDOW_SEC
        )
        if bg_age is not None:
            return {
                "active": True,
                "reason": "background_transcript_recent",
                "age_s": bg_age,
            }
        return {"active": False, "reason": "quiet", "age_s": None}

    def _read_live_status(self) -> dict | None:
        """Read the process-local live-status signal once, fail-closed."""
        fn = getattr(self._config, "live_status_fn", None)
        if fn is None:
            return None
        try:
            live = fn()
        except Exception:
            return None
        return live if isinstance(live, dict) else None

    def _observe_frozen_live_status(
        self, now: float, live: dict | None
    ) -> tuple[float, float, int] | None:
        """Track one unchanged numeric ``last_updated`` value (#984).

        A changed value — including one that still predates the current tmux
        process — starts a fresh window with a single observation.  Missing or
        malformed evidence breaks continuity entirely.
        """
        last_updated = live.get("last_updated") if live else None
        if (
            not isinstance(last_updated, (int, float))
            or isinstance(last_updated, bool)
        ):
            self._watchdog_frozen_live_status = None
            return None
        value = float(last_updated)
        observed = self._watchdog_frozen_live_status
        if observed is None or observed[0] != value:
            observed = (value, now, 1)
        else:
            observed = (value, observed[1], observed[2] + 1)
        self._watchdog_frozen_live_status = observed
        return observed

    def _frozen_liveness_restart_reason(
        self, now: float, live: dict | None
    ) -> str | None:
        """Return the bounded recovery reason for a stale-veto sample."""
        if not _watchdog_frozen_liveness_trigger_enabled():
            return None
        observed = self._watchdog_frozen_live_status
        last_updated = live.get("last_updated") if live else None
        if (
            observed is None
            or observed[2] < 2
            or not isinstance(last_updated, (int, float))
            or isinstance(last_updated, bool)
            or observed[0] != float(last_updated)
        ):
            return None
        session_started_at = self._current_session_started_at
        if (
            session_started_at > 0
            and float(last_updated) <= session_started_at
            and (now - session_started_at) > _watchdog_never_started_grace_sec()
        ):
            return "never_started_signature"
        if (now - observed[1]) > _watchdog_stale_veto_cap_sec():
            return "stale_live_status_age_cap"
        return None

    def _frozen_liveness_restart_is_paced(self, now: float) -> bool:
        last_attempt = self._watchdog_last_frozen_restart_at
        return (
            last_attempt is not None
            and (now - last_attempt) < _watchdog_frozen_restart_interval_sec()
        )

    def _inflight_stall_verdict(
        self, now: float, live_status_sample: dict | None = None
    ) -> str:
        """Classify a possibly-stalled inflight head for the watchdog (#118).

        Returns one of:
          - ``"ok"``      — head not (yet) aged past ``_TURN_DONE_TIMEOUT_SEC``.
          - ``"growing"`` — aged out BUT the main transcript is still being
                            written, OR a background task (a Workflow / Agent
                            tool call) is still writing its own subagent
                            transcript (#692), OR a foreground tool call is
                            still in flight (#731) → a long/streaming,
                            background-busy, or foreground-tool-busy turn, not
                            wedged.
          - ``"idle"``    — aged out, transcript quiet, and Claude Code last
                            reported *idle* (Stop hook) at-or-after this head
                            started → the REPL finished and is waiting for
                            input, so the lingering meta(s) are phantom (a
                            paste with no matching stop_hook). Reconcile, don't
                            restart.
          - ``"unknown"`` — live_status predates this tmux process or the
                            current head and cannot yet prove either idle or
                            wedged; veto restart pending bounded frozen-signal
                            recovery.
          - ``"wedged"``  — aged out, transcript quiet, REPL not idle →
                            genuinely stuck; force_restart.

        Brad's directive (#118): never tear a session down unless it is
        *actually* wedged. ``growing`` and ``idle`` are the two "positive
        evidence it's fine" carve-outs that stop the watchdog from
        force-restarting a healthy session just because the deque count
        drifted (paste-vs-stop_hook) or a turn ran long. When the liveness
        signals are unavailable (e.g. no ``live_status_fn`` wired in tests),
        the verdict falls through to ``"wedged"`` — preserving the original
        stuck-REPL recovery behavior.
        """
        if not self._inflight_metas or self._head_started_at is None:
            return "ok"
        if (now - self._head_started_at) <= _TURN_DONE_TIMEOUT_SEC:
            return "ok"
        # (a) Still producing output? Long/streaming turn — not wedged.
        if self._transcript_recently_grew(now, _TURN_DONE_TIMEOUT_SEC):
            return "growing"
        # (a2) Parked on a long-running BACKGROUND task (Workflow / Agent tool)?
        # Its subagents stream to their own transcripts, leaving the MAIN one
        # quiet, but the REPL is legitimately busy — not wedged (#692). Checked
        # BEFORE the idle reconcile so an actively-working background turn is
        # never drained as a phantom.
        if self._background_tasks_recently_active(
            now, _BACKGROUND_TASK_ACTIVE_WINDOW_SEC
        ):
            return "growing"
        # (a3) Parked on a long-running FOREGROUND tool call (#731)? The
        # PreToolUse/PostToolUse hooks (task #93) track in-flight tool_use_ids;
        # a tool that has started but not finished (within the ceiling) is
        # genuine liveness — extend, don't restart. Checked before the idle
        # reconcile for the same reason as (a2): an actively-working foreground
        # turn must never be drained as a phantom.
        if self._foreground_tool_in_flight(now):
            return "growing"
        # (b) REPL reported idle? Consult Claude Code's working/idle hook
        # signal (Stop hook → "idle"; PreToolUse/etc → "working"). An idle
        # REPL has nothing in flight. Require the idle to be at-least-as-recent
        # as when the CURRENT head was pasted — otherwise a turn was pasted
        # that the REPL never came alive for (hang-on-paste), which IS a wedge.
        live = live_status_sample
        if live is None:
            live = self._read_live_status()
        live_last_updated = live.get("last_updated") if live else None
        head = self._inflight_metas[0]
        live_timestamp_is_numeric = (
            isinstance(live_last_updated, (int, float))
            and not isinstance(live_last_updated, bool)
        )
        live_sample_predates_session = (
            live is not None
            and self._current_session_started_at > 0
            and (
                not live_timestamp_is_numeric
                or live_last_updated <= self._current_session_started_at
            )
        )

        def transcript_proves_completed_after_paste() -> bool:
            """Whether #592 proves this head ran after its paste boundary."""
            baseline = head.paste_succeeded_at
            mtime_at = head.transcript_mtime_at_paste
            if mtime_at is not None and (
                baseline is None or mtime_at > baseline
            ):
                baseline = mtime_at
            if baseline is None:
                return False
            tailer = self._tailer
            transcript_path = (
                getattr(tailer, "transcript_path", None) if tailer else None
            )
            if not transcript_path:
                return False
            try:
                return (
                    Path(transcript_path).stat().st_mtime
                    > baseline + _TRANSCRIPT_PASTE_SLACK
                )
            except OSError:
                return False

        if live and live.get("status") == "idle":
            last_updated = live.get("last_updated") or 0.0
            # Floor the idle-freshness check at when the current head was
            # actually pasted (#118 / Murzik round-2). The earlier of:
            #   - ``head.dispatched_at`` — this turn's paste+Enter time, and
            #   - ``_head_started_at``    — the deque-head transition clock.
            # For a queued turn that inherited the head spot, dispatched_at
            # (paste time, while the prior head was still running) predates
            # the head re-base, so ``min`` picks it and still tolerates
            # tailer/status ordering jitter for queued turns. For a fresh
            # first turn into an empty deque the two are equal, so a STALE
            # idle left over from the PREVIOUS turn (reported BEFORE this turn
            # was pasted) is correctly rejected → wedged. No fixed slack
            # window: both timestamps come from the same daemon clock (no
            # skew), and a turn's own idle always postdates its own paste, so
            # an idle that predates the paste cannot belong to this turn.
            idle_floor = min(self._head_started_at, head.dispatched_at)
            if live_timestamp_is_numeric and last_updated >= idle_floor:
                return "idle"
            # (#592) Secondary: the Stop hook may have fired for this turn
            # but failed to advance live_status.last_updated (concurrent-
            # dispatch phantom — e.g. two turns complete close together and
            # the second hook's write is lost). Transcript evidence is more
            # reliable: if the transcript grew meaningfully AFTER this head's
            # paste, the REPL was active on this turn and has since gone idle,
            # so the lingering meta is phantom. _TRANSCRIPT_PASTE_SLACK guards
            # against the paste echo itself (~0–1 s) triggering the check —
            # a hang-on-paste (REPL never processed the turn) stays at the
            # paste-echo level and is still classified ``"wedged"``.
            # Baseline = max(file mtime at paste, daemon-clock paste time). The
            # daemon stamp anchors the floor to THIS turn even when the JSONL
            # write lags the tmux paste; without it a stale previous-turn mtime
            # could let a real hang-on-paste's echo clear the slack (#595 review).
            if transcript_proves_completed_after_paste():
                return "idle"
        elif (
            live_sample_predates_session
            and transcript_proves_completed_after_paste()
        ):
            # A status value from before this process is not evidence about
            # the current turn. Apply the same post-paste transcript proof
            # regardless of whether that fossil says "idle" or "working".
            return "idle"
        # Positive idle evidence above is authoritative (#118/#592), even if
        # the numeric live-status timestamp itself predates this head. Only a
        # sample that failed both idle proofs may become an unknown/stale veto
        # and accrue toward #984's bounded frozen-signal recovery.
        live_floor = min(self._head_started_at, head.dispatched_at)
        if live_sample_predates_session or (
            self._current_session_started_at > 0
            and live_timestamp_is_numeric
            and live_last_updated < live_floor
        ):
            return "unknown"
        self._log_wedged_inputs(now, live)
        return "wedged"

    def _log_wedged_inputs(self, now: float, live: dict | None) -> None:
        """Dump verdict inputs at the wedged decision point (#592).

        Why: distinguishes (A) stale-idle from (B) stuck-working false-positives
        in production logs without changing classifier behavior. Read alongside
        the existing "REPL stuck; scheduling force_restart" line to confirm
        which case fired.
        """
        head_dispatched_at: float | None = None
        if self._inflight_metas:
            head_dispatched_at = getattr(
                self._inflight_metas[0], "dispatched_at", None
            )
        live_status = live.get("status") if live else None
        live_last_updated = live.get("last_updated") if live else None
        idle_floor: float | None = None
        if self._head_started_at is not None and head_dispatched_at is not None:
            idle_floor = min(self._head_started_at, head_dispatched_at)
        transcript_mtime: float | None = None
        tailer = self._tailer
        transcript_path = (
            getattr(tailer, "transcript_path", None) if tailer else None
        )
        if transcript_path:
            try:
                transcript_mtime = Path(transcript_path).stat().st_mtime
            except OSError:
                pass
        age = (
            (now - self._head_started_at)
            if self._head_started_at is not None
            else None
        )
        age_str = f"{age:.1f}" if age is not None else "None"
        _log(
            f"tmux[{self.agent_name}]: verdict_wedged_inputs "
            f"live_status={live_status!r} "
            f"live_last_updated={live_last_updated} "
            f"idle_floor={idle_floor} "
            f"head_dispatched_at={head_dispatched_at} "
            f"head_started_at={self._head_started_at} "
            f"transcript_mtime={transcript_mtime} "
            f"age_s={age_str} "
            f"depth={len(self._inflight_metas)} "
            f"inflight_tools={len(self._inflight_tool_calls)}"
        )

    def _watchdog_enabled(self) -> bool:
        """Whether this session's inflight watchdog is allowed to act (#846).

        Reads ``self._config.watchdog_enabled_fn`` (wired in api.py to the
        agent's ``watchdog_config.enabled``, evaluated per tick so a live
        ``PUT /agents/{name}`` toggle takes effect without a respawn).
        Default-ON: ``None`` fn, a fn that raises, or a non-callable all
        return True — the watchdog fails OPEN so a wiring gap can't silently
        disable stuck-REPL recovery.
        """
        fn = getattr(self._config, "watchdog_enabled_fn", None)
        if fn is None:
            return True
        try:
            return bool(fn())
        except Exception:
            return True

    async def _inflight_watchdog(self) -> None:
        """Age the ``_inflight_metas`` head; force_restart if it sticks.

        Issue #560 — replaces the per-iter ``_turn_done`` timeout the
        worker used to enforce. With concurrent dispatch the worker no
        longer waits between turns, so the "stop hook never fires"
        failure mode needs a separate watcher.

        **Kill-switch** (#846). ``watchdog_config.enabled=false`` now
        disables BOTH the daemon ``SessionWatchdog`` (existing behavior,
        session_watchdog.py:127,158,371,395) AND this per-session inflight
        recovery — one operator kill-switch for all watchdog force_restarts.
        When disabled we ``continue`` at the TOP of the loop (skip the
        force_restart decision) but KEEP the task alive, so re-enabling
        takes effect on the next tick with no respawn. Before #846 the
        inflight watchdog ignored the toggle entirely, so an agent with
        ``enabled: false`` (murzik) still got force_restarted in a loop.

        **Head-age, not paste-age** (Murzik review point #1). When a
        turn becomes the deque head (either by being the first append
        into an empty deque, or by inheriting the head spot after the
        previous head was popped), its ``_head_started_at`` clock
        starts. Each turn gets its own ``_TURN_DONE_TIMEOUT_SEC``
        window once it's the head — a queued turn doesn't get
        force_restarted for ageing while ANOTHER turn was running.

        **Undelivered requeue on timeout** (#943, extending Murzik's PR #561
        tail-requeue contract). A head with no transcript acceptance receipt
        is replayed first: it was pasted but never observed reaching the REPL.
        An accepted head is still abandoned to avoid duplicating partial,
        potentially side-effecting work. Tail entries (B, C, ... already
        dispatched into Claude Code's native queue but not yet run) carry
        intact prompts + completion events; they are requeued at the FRONT of
        ``_message_queue`` in FIFO order so the new worker re-dispatches them
        after restart. Replayed completion events stay UNSET so a
        ``wait_for_completion=True`` caller still waits for the actual rerun.

        Also covers the worker's in-hand-but-not-pasted turn (e.g.
        mid context-lock retry) — that turn's meta isn't in the deque
        yet, but it must replay too. Requeued AFTER the tail entries:
        the worker is single-threaded so the in-hand turn was pulled
        from the queue AFTER the tail entries were pasted, so in
        original send-order it comes LAST. (Murzik review on commit 2:
        commit 2 had this backwards — fixed in commit 3.)

        **Atomic handoff with worker shutdown** (Murzik review on
        commit 2). The live worker is cancelled SYNCHRONOUSLY before
        the requeue is made visible to ``_message_queue``. Without
        this, the worker (parked in ``_message_queue.get()``) would
        race the post-watchdog ``force_restart()``: ``put_nowait``
        resolves the pending getter future synchronously, the worker
        wakes up and pastes B/C back into the still-wedged REPL,
        ``disconnect()``'s drain fires their completion_events on
        abandoned deque entries → loss/false-completion bug returns.
        Cancelling the worker first transitions its getter future
        to CANCELLED; ``asyncio.Queue._wakeup_next`` skips done
        waiters, so the subsequent ``put_nowait`` cannot wake it.

        On the watchdog timeout path, ``_inflight_turn`` is also
        cleared so the post-restart worker doesn't try to redeliver
        a stale reference (the requeued copy is the canonical replay).

        ``force_restart`` cancels this task as part of its
        ``disconnect`` shutdown; the new connect's ``_spawn_tmux_repl``
        respawns a fresh watchdog.
        """
        _log(f"tmux[{self.agent_name}]: inflight watchdog started")
        try:
            while self.state == SessionState.CONNECTED:
                await asyncio.sleep(_WATCHDOG_TICK_SEC)
                try:
                    self._settle_unreceipted_scheduler_pastes()
                except Exception as exc:
                    _log(
                        f"tmux[{self.agent_name}]: SCHEDULER_PASTE_SETTLE_ERROR "
                        f"{type(exc).__name__}: {exc}"
                    )
                # #846 kill-switch: if watchdog_config.enabled=false, skip the
                # force_restart decision but keep the loop alive so re-enabling
                # takes effect live (no respawn). Checked at the TOP so nothing
                # below (verdict, pane-liveness sampling, force_restart) runs.
                if not self._watchdog_enabled():
                    self._watchdog_frozen_live_status = None
                    continue
                now = time.time()
                live = self._read_live_status()
                if _watchdog_frozen_liveness_trigger_enabled():
                    self._observe_frozen_live_status(now, live)
                else:
                    # A live kill-switch flip starts a fresh continuity window
                    # when re-enabled; time spent disabled never counts toward
                    # either recovery threshold.
                    self._watchdog_frozen_live_status = None
                verdict = self._inflight_stall_verdict(now, live)
                if verdict != "idle":
                    self._warm_fold_history()
                if verdict == "ok":
                    continue
                age = now - (self._head_started_at or now)
                depth = len(self._inflight_metas)
                # The head meta being judged this tick. ``verdict != "ok"``
                # guarantees a non-empty deque (computed synchronously just above,
                # no intervening await), so index 0 is safe here. Captured ONCE so
                # the #832 pane-liveness anchor and the post-await staleness guard
                # both key off the SAME identity — the pane-liveness rescue awaits
                # (capture-pane + sample gap), during which a stop hook can pop or
                # advance the head out from under us.
                head_meta = self._inflight_metas[0]
                if verdict != "idle":
                    # Grace is per idle-entry, not per turn lifetime. If the
                    # pane becomes active between samples, the next idle streak
                    # must earn a fresh first-pass recheck. Two consecutive idle
                    # samples still consume the latch and reconcile, so
                    # busy/idle oscillation cannot create an unbounded deferral.
                    self._inflight_idle_grace_head = None
                restart_reason: str | None = None
                if verdict == "growing":
                    # #118: head aged out BUT the transcript is still being
                    # written — a long/streaming turn, NOT a wedge. Extend
                    # the window instead of tearing the session down.
                    self._head_started_at = now
                    # Real transcript/background progress → refresh the #832
                    # pane-liveness ceiling budget (a later quiet-but-animating
                    # stretch on this same head earns a fresh full ceiling).
                    self._inflight_pane_ext_anchor = None
                    _log(
                        f"tmux[{self.agent_name}]: inflight head aged {age:.1f}s "
                        f"but transcript or background task still active — not "
                        f"wedged, extending window (deque depth={depth})"
                    )
                    log_watchdog_decision(
                        watchdog="inflight", agent=self.agent_name,
                        decision="skip", reason="growing", state=self.state.value,
                        progress_stale_s=age, inflight_turns=depth,
                        inflight_active=True,
                    )
                    continue
                if verdict == "idle":
                    # #1127/#1128: an idle REPL proves there is no work running,
                    # but not that every mechanically successful paste was ever
                    # submitted. Probe complete user rows, folded spans, and
                    # exact fold chains against each turn's paste boundary.
                    # Existing exact acceptance remains authoritative, while an
                    # older/equal prompt occurrence cannot certify a new paste.
                    candidates = list(self._inflight_metas)
                    consumption_verdicts = self._phantom_consumption_verdicts(
                        candidates
                    )
                    if (
                        any(consumed is False for consumed in consumption_verdicts)
                        and self._inflight_idle_grace_head is not head_meta
                    ):
                        # #1156: the REPL can consume pane input at the end of a
                        # long turn just before its transcript row becomes
                        # visible. Preserve every owner/bookkeeping field and
                        # re-run the authoritative transcript probe next tick.
                        # The aged head clock is intentionally NOT reset, making
                        # this exactly one watchdog-cycle of grace.
                        self._inflight_idle_grace_head = head_meta
                        _log(
                            f"tmux[{self.agent_name}]: inflight head aged "
                            f"{age:.1f}s and REPL is idle but transcript proof "
                            f"is absent — deferring reconciliation for one "
                            f"watchdog tick (#1156; deque depth={depth})"
                        )
                        log_watchdog_decision(
                            watchdog="inflight",
                            agent=self.agent_name,
                            decision="skip",
                            reason="phantom_consumption_grace",
                            state=self.state.value,
                            progress_stale_s=age,
                            inflight_turns=depth,
                            inflight_active=False,
                        )
                        continue
                    self._inflight_idle_grace_head = None
                    self._inflight_metas.clear()
                    self._head_started_at = None
                    self._inflight_pane_ext_anchor = None
                    replay_cap = _inflight_replay_cap()
                    replay: list[_QueuedTurn] = []
                    drained_count = 0
                    dropped_count = 0
                    ledger_suppressed_count = 0
                    terminal_fenced_count = 0
                    unavailable_count = sum(
                        consumed is None for consumed in consumption_verdicts
                    )
                    if unavailable_count:
                        _log(
                            f"tmux[{self.agent_name}]: "
                            f"PHANTOM_CONSUMPTION_PROBE_UNAVAILABLE "
                            f"unavailable={unavailable_count} "
                            f"deque_depth={depth} head_age_s={age:.1f} — "
                            f"preserving legacy drain verdict"
                        )

                    for entry, consumed in zip(
                        candidates, consumption_verdicts, strict=True
                    ):
                        turn = entry.turn
                        header = turn.prompt.splitlines()[0] if turn.prompt else ""

                        if consumed is False:
                            ledgered = False
                            if (
                                turn.message_id
                                and not turn.scheduler_serialized
                                and self._registry is not None
                            ):
                                try:
                                    ledgered = self._registry.is_turn_delivered(
                                        self.agent_name,
                                        turn.platform,
                                        turn.chat_id,
                                        turn.message_id,
                                    )
                                except Exception as exc:
                                    # This is a duplicate-suppression backstop,
                                    # never proof by itself. Registry uncertainty
                                    # must fail open to today's replay behavior.
                                    _log(
                                        f"tmux[{self.agent_name}]: "
                                        "PHANTOM_LEDGER_READ_FAILURE; failing "
                                        "open to requeue "
                                        f"(message_id={turn.message_id!r}, "
                                        f"{type(exc).__name__}: {exc})"
                                    )
                            if ledgered:
                                ledger_suppressed_count += 1
                                scheduler_state = self._receipt_state_label(
                                    turn.scheduler_delivery
                                )
                                submission_state = self._receipt_state_label(
                                    turn.submission_receipt
                                )
                                _log(
                                    f"tmux[{self.agent_name}]: "
                                    "PHANTOM_SUPPRESSED_LEDGERED dropping "
                                    "already-delivered phantom instead of "
                                    "duplicate replay "
                                    f"(platform={turn.platform!r}, "
                                    f"chat_id={turn.chat_id!r}, "
                                    f"message_id={turn.message_id!r}, "
                                    f"scheduler_receipt={scheduler_state}, "
                                    f"submission_receipt={submission_state}, "
                                    f"prompt_header={header!r})"
                                )
                                ev = entry.completion_event
                                if ev is not None and not ev.is_set():
                                    ev.set()
                                delivery = turn.scheduler_delivery
                                if delivery is not None and not delivery.done():
                                    delivery.set_result(False)
                                self._resolve_submission_receipt(turn, False)
                                log_watchdog_decision(
                                    watchdog="inflight",
                                    agent=self.agent_name,
                                    decision="drop",
                                    reason="phantom_suppressed_ledgered",
                                    state=self.state.value,
                                    progress_stale_s=age,
                                    inflight_turns=depth,
                                    inflight_active=False,
                                )
                                continue
                            if turn.scheduler_serialized:
                                # The ordinary queue becomes the sole replay
                                # owner before the turn is made visible there.
                                # A receipt that ended during reconciliation
                                # fences the occurrence instead of enqueueing it.
                                self._transfer_scheduler_replay_ownership(turn)
                                if self._scheduler_receipt_terminal(turn):
                                    terminal_fenced_count += 1
                                    ev = entry.completion_event
                                    if ev is not None and not ev.is_set():
                                        ev.set()
                                    self._resolve_submission_receipt(turn, False)
                                    log_watchdog_decision(
                                        watchdog="inflight",
                                        agent=self.agent_name,
                                        decision="drop",
                                        reason="phantom_scheduler_receipt_terminal",
                                        state=self.state.value,
                                        progress_stale_s=age,
                                        inflight_turns=depth,
                                        inflight_active=False,
                                    )
                                    continue
                            turn.replay_count += 1
                            if replay_cap and turn.replay_count > replay_cap:
                                dropped_count += 1
                                _log(
                                    f"tmux[{self.agent_name}]: DROPPING "
                                    f"unconsumed phantom turn after "
                                    f"{turn.replay_count - 1} replay(s) "
                                    f"(cap={replay_cap}); "
                                    f"prompt_header={header!r}"
                                )
                                ev = entry.completion_event
                                if ev is not None and not ev.is_set():
                                    ev.set()
                                delivery = turn.scheduler_delivery
                                if delivery is not None and not delivery.done():
                                    delivery.set_result(False)
                                self._resolve_submission_receipt(turn, False)
                                log_watchdog_decision(
                                    watchdog="inflight",
                                    agent=self.agent_name,
                                    decision="drop",
                                    reason="phantom_replay_cap_dropped",
                                    state=self.state.value,
                                    progress_stale_s=age,
                                    inflight_turns=depth,
                                    inflight_active=False,
                                )
                                continue

                            # The old pane occurrence has no transcript proof.
                            # Re-arm all paste/acceptance bookkeeping so the
                            # worker records one fresh meta for the replay.
                            self._purge_fold_removes_for_turn(turn)
                            turn.pane_delivery_recorded = False
                            turn.pane_delivery_started = False
                            turn.pane_queue_enqueued = False
                            turn.transport_accepted = False
                            replay.append(turn)
                            log_watchdog_decision(
                                watchdog="inflight",
                                agent=self.agent_name,
                                decision="requeue",
                                reason="phantom_requeued_unconsumed",
                                state=self.state.value,
                                progress_stale_s=age,
                                inflight_turns=depth,
                                inflight_active=False,
                                prompt_header=header,
                            )
                            continue

                        # Found: the turn started, so the missing Stop hook left
                        # only phantom routing metadata. Unavailable: preserve
                        # #118's historical drain behavior, already audited
                        # above, rather than changing a binding failure into a
                        # potentially duplicate replay.
                        drained_count += 1
                        ev = entry.completion_event
                        if ev is not None and not ev.is_set():
                            ev.set()
                        delivery = turn.scheduler_delivery
                        if consumed is True:
                            # Reuse the exact-transcript acceptance edge so a
                            # scheduler's durable accept callback runs before
                            # its positive in-process receipt (#1068 contract).
                            self._mark_transport_accepted(
                                turn, evidence="idle_phantom_probe",
                            )
                            if delivery is not None and not delivery.done():
                                # Defensive for an inconsistent pre-accepted
                                # turn whose receipt somehow remained pending.
                                delivery.set_result(True)
                        elif delivery is not None and not delivery.done():
                            delivery.set_result(False)
                        verdict_label = (
                            "verified_consumed"
                            if consumed is True
                            else "unverified_legacy_fallback"
                        )
                        _log(
                            f"tmux[{self.agent_name}]: drained idle phantom "
                            f"verdict={verdict_label} prompt_header={header!r}"
                        )

                    self._prepend_message_queue(replay)
                    if ledger_suppressed_count:
                        _log(
                            f"tmux[{self.agent_name}]: "
                            "PHANTOM_LEDGER_SUPPRESSION_SUMMARY "
                            f"suppressed={ledger_suppressed_count}"
                        )
                    _log(
                        f"tmux[{self.agent_name}]: inflight head aged {age:.1f}s "
                        f"but REPL is idle — reconciled {drained_count} phantom "
                        f"meta(s), requeued {len(replay)} unconsumed turn(s), "
                        f"dropped {dropped_count} capped turn(s), fenced "
                        f"{terminal_fenced_count} terminal scheduler turn(s), "
                        f"NOT restarting "
                        f"(#118/#1127)"
                    )
                    if drained_count:
                        log_watchdog_decision(
                            watchdog="inflight", agent=self.agent_name,
                            decision="reconcile", reason="idle_phantom",
                            state=self.state.value, progress_stale_s=age,
                            inflight_turns=depth, inflight_active=False,
                        )
                    self._notify_scheduler_idle_if_ready()
                    continue
                if verdict == "unknown":
                    # #943 prevents one stale sample from proving a wedge.
                    # #984 bounds that veto: an unchanged value at-or-before
                    # launch becomes the never-started signature after grace;
                    # any other unchanged stale value gets the general age
                    # cap.  Both reuse the established replay-safe recovery
                    # below and are paced across retained-instance respawns.
                    self._inflight_pane_ext_anchor = None
                    restart_reason = self._frozen_liveness_restart_reason(now, live)
                    live_last_updated = live.get("last_updated") if live else None
                    observed = self._watchdog_frozen_live_status
                    frozen_for = (now - observed[1]) if observed else 0.0
                    if restart_reason and self._frozen_liveness_restart_is_paced(now):
                        last_attempt = self._watchdog_last_frozen_restart_at
                        since_attempt = (
                            now - last_attempt if last_attempt is not None else 0.0
                        )
                        self._head_started_at = now
                        _log(
                            f"tmux[{self.agent_name}]: "
                            f"WATCHDOG_FROZEN_LIVENESS_RESTART_PACED "
                            f"reason={restart_reason} "
                            f"live_last_updated={live_last_updated} "
                            f"session_started_at={self._current_session_started_at} "
                            f"since_attempt_s={since_attempt:.1f} — NOT restarting "
                            f"(deque depth={depth})"
                        )
                        log_watchdog_decision(
                            watchdog="inflight", agent=self.agent_name,
                            decision="skip", reason="frozen_liveness_restart_paced",
                            state=self.state.value, progress_stale_s=age,
                            inflight_turns=depth, inflight_active=False,
                        )
                        continue
                    if restart_reason == "never_started_signature":
                        self._watchdog_last_frozen_restart_at = now
                        _log(
                            f"tmux[{self.agent_name}]: "
                            f"WATCHDOG_NEVER_STARTED_RESTART "
                            f"live_last_updated={live_last_updated} "
                            f"session_started_at={self._current_session_started_at} "
                            f"session_age_s="
                            f"{now - self._current_session_started_at:.1f} "
                            f"frozen_for_s={frozen_for:.1f} "
                            f"— scheduling force_restart (deque depth={depth})"
                        )
                        log_watchdog_decision(
                            watchdog="inflight", agent=self.agent_name,
                            decision="restart", reason="never_started_signature",
                            state=self.state.value, progress_stale_s=age,
                            inflight_turns=depth, inflight_active=False,
                        )
                    elif restart_reason == "stale_live_status_age_cap":
                        self._watchdog_last_frozen_restart_at = now
                        _log(
                            f"tmux[{self.agent_name}]: "
                            f"WATCHDOG_STALE_LIVE_STATUS_CAP_RESTART "
                            f"live_last_updated={live_last_updated} "
                            f"session_started_at={self._current_session_started_at} "
                            f"frozen_for_s={frozen_for:.1f} "
                            f"— scheduling force_restart (deque depth={depth})"
                        )
                        log_watchdog_decision(
                            watchdog="inflight", agent=self.agent_name,
                            decision="restart", reason="stale_live_status_age_cap",
                            state=self.state.value, progress_stale_s=age,
                            inflight_turns=depth, inflight_active=False,
                        )
                    else:
                        # A changed/freshly-observed fossil is still unknown,
                        # never restart proof. Preserve #943's veto while its
                        # bounded continuity evidence accumulates.
                        self._head_started_at = now
                        _log(
                            f"tmux[{self.agent_name}]: "
                            f"WATCHDOG_STALE_LIVE_STATUS_VETO "
                            f"live_last_updated={live_last_updated} "
                            f"session_started_at={self._current_session_started_at} "
                            f"— input unknown; NOT restarting "
                            f"(deque depth={depth})"
                        )
                        log_watchdog_decision(
                            watchdog="inflight", agent=self.agent_name,
                            decision="skip", reason="stale_live_status_veto",
                            state=self.state.value, progress_stale_s=age,
                            inflight_turns=depth, inflight_active=False,
                        )
                        continue
                # (#832) Last-chance liveness before tearing down a "wedged"
                # head: a long pure-reasoning / slow-generation turn (common at
                # ultracode/xhigh) writes nothing to the transcript and has no
                # tool in flight, so it reaches here looking wedged — yet the CC
                # TUI spinner/token-counter is still animating. Sample the pane
                # twice; a changing pane is positive liveness → extend the window
                # like the "growing" branch. Bounded by an absolute ceiling so an
                # animating-but-genuinely-stuck REPL is still recovered, and
                # flag-gated (PINKY_WATCHDOG_PANE_LIVENESS=0) for a kill switch.
                if restart_reason is None and _pane_liveness_enabled():
                    # Anchor the absolute ceiling to when THIS head FIRST reached
                    # the pane-liveness rescue, NOT to ``_head_started_at`` — the
                    # extend branch below resets ``_head_started_at = now`` on every
                    # animating sample, so ``age`` measured against it would reset
                    # each cycle and the ceiling could NEVER be reached (a genuinely
                    # stuck-but-animating REPL would be pinned alive forever). The
                    # anchor's ``t0`` is set once per head and is NOT reset by
                    # samples, so ``now - t0`` truly accumulates. Keyed by the head
                    # meta's identity so a real new head (deque advanced) restarts
                    # the budget automatically — no need to touch head-start sites.
                    anchor = self._inflight_pane_ext_anchor
                    if anchor is None or anchor[0] is not head_meta:
                        anchor = (head_meta, self._head_started_at or now)
                        self._inflight_pane_ext_anchor = anchor
                    ceiling = _inflight_hard_ceiling_sec()
                    if (now - anchor[1]) < ceiling and await self._pane_is_animating():
                        self._head_started_at = now
                        _log(
                            f"tmux[{self.agent_name}]: inflight head aged {age:.1f}s "
                            f"but the pane is still animating (REPL generating) — "
                            f"not wedged, extending window (#832; deque depth="
                            f"{depth}, ceiling {now - anchor[1]:.1f}/{ceiling:.0f}s)"
                        )
                        log_watchdog_decision(
                            watchdog="inflight", agent=self.agent_name,
                            decision="skip", reason="pane_active",
                            state=self.state.value, progress_stale_s=age,
                            inflight_turns=depth, inflight_active=True,
                        )
                        continue
                # (#832 follow-up) The pane-liveness rescue above awaited
                # (capture-pane twice + a sample gap). A turn-complete (stop hook)
                # can land during that window and pop or advance the head via
                # ``_handle_turn_complete``, leaving the deque empty or fronted by
                # a DIFFERENT, healthy turn. Either way the "wedged" verdict is now
                # stale: the force_restart below would ``popleft`` an empty deque
                # (IndexError → the watchdog task dies for this session, silently
                # dropping recovery) or tear down an innocent fresh head. Bail if
                # the head we judged is no longer at the front. (Mirrors the guard
                # ``_handle_turn_complete`` itself uses before its own popleft.)
                if not self._inflight_metas or self._inflight_metas[0] is not head_meta:
                    self._inflight_pane_ext_anchor = None
                    if not self._inflight_metas:
                        self._head_started_at = None
                    _log(
                        f"tmux[{self.agent_name}]: inflight head completed/advanced "
                        f"during pane-liveness sampling — stale wedged verdict, not "
                        f"restarting (#832; deque depth={len(self._inflight_metas)})"
                    )
                    continue
                if restart_reason is None:
                    # verdict == "wedged": no output + REPL not idle → genuinely
                    # stuck. Fall through to the force_restart recovery path.
                    _log(
                        f"tmux[{self.agent_name}]: inflight head aged {age:.1f}s "
                        f"> {_TURN_DONE_TIMEOUT_SEC}s, transcript quiet + REPL not "
                        f"idle — REPL stuck; scheduling force_restart "
                        f"(deque depth={depth})"
                    )
                    log_watchdog_decision(
                        watchdog="inflight", agent=self.agent_name,
                        decision="restart", reason="wedged", state=self.state.value,
                        progress_stale_s=age, inflight_turns=depth,
                        inflight_active=False,
                    )
                # Snapshot deque state before mutation so this critical
                # section is atomic from the outside (no awaits between
                # snapshot and mutation).
                head = self._inflight_metas.popleft()
                tail_entries = list(self._inflight_metas)
                self._inflight_metas.clear()
                self._head_started_at = None
                self._inflight_pane_ext_anchor = None
                # Also capture any in-hand-but-not-pasted turn (e.g.
                # worker mid context-lock retry). Cleared so the
                # post-restart worker doesn't redeliver from the stale
                # reference.
                in_hand = self._inflight_turn
                self._inflight_turn = None

                # **CRITICAL — kill the live worker BEFORE making the
                # replay queue visible** (Murzik review on commit 2 of
                # PR #561). The worker is almost certainly parked in
                # ``_message_queue.get()``; ``put_nowait`` resolves
                # that pending getter future synchronously. If we
                # requeued first, the still-live worker would wake up,
                # pull B/C, and ``_deliver_turn`` them back into the
                # STILL-WEDGED REPL before ``force_restart()``'s
                # disconnect could cancel it. Then disconnect's drain
                # would fire B/C's completion_events on the freshly-
                # appended (and abandoned) deque entries — recreating
                # the loss/false-completion bug we're trying to fix,
                # just with a race window.
                #
                # ``Task.cancel()`` synchronously transitions the
                # task's awaited future (the queue getter) to CANCELLED.
                # ``asyncio.Queue._wakeup_next`` skips done waiters, so
                # the subsequent ``put_nowait`` cannot wake the cancelled
                # worker. The new worker spawned by ``force_restart()``'s
                # post-disconnect branch is the only consumer of the
                # replay. ``disconnect()``'s own worker cancel is
                # idempotent (no-op on an already-cancelled task).
                if self._worker_task is not None and not self._worker_task.done():
                    self._worker_task.cancel()

                # Replay list: tail entries FIRST (FIFO from deque),
                # then in_hand LAST. The worker is single-threaded —
                # it pulls one turn from the queue, pastes it (appends
                # to ``_inflight_metas``), then pulls the next. So
                # tail entries B were pasted EARLIER than whatever
                # the worker is currently holding in ``_inflight_turn``
                # (in_hand C). Original send-order: A (head) → B
                # (tail) → C (in_hand). On A timeout, replay must be
                # B then C. (Pre-paste-retry edge: deque empty, in_hand
                # is the sole entry — ``tail_entries`` is empty, so
                # in_hand becomes the lone replay entry, correct.)
                # #846 replay-amplification defense (defense-in-depth):
                #  - skip requeue of any turn whose completion_event is
                #    already SET (it was answered — replaying re-processes an
                #    answered turn, the murzik duplicate-ack amplification),
                #  - increment a per-turn replay counter and DROP a turn once
                #    it exceeds ``_inflight_replay_cap()`` (default 3) instead
                #    of requeuing it forever,
                #  - cap the number of TAIL entries requeued per restart at
                #    ``_inflight_replay_tail_cap()`` (default 20) so a deque
                #    already amplified across prior cycles can't all replay.
                # Dropped turns fire their completion_event so any
                # wait_for_completion caller unblocks (definitively abandoned).
                replay_cap = _inflight_replay_cap()
                tail_cap = _inflight_replay_tail_cap()

                def _consider_replay(t: _QueuedTurn, *, kind: str) -> bool:
                    ev = t.completion_event
                    if (
                        t.scheduler_serialized
                        and self._scheduler_receipt_terminal(t)
                    ):
                        self._transfer_scheduler_replay_ownership(t)
                        if ev is not None and not ev.is_set():
                            ev.set()
                        _log(
                            f"tmux[{self.agent_name}]: skipping replay of "
                            f"terminal-receipt {kind} scheduler turn"
                        )
                        return False
                    if ev is not None and ev.is_set():
                        _log(
                            f"tmux[{self.agent_name}]: skipping replay of "
                            f"already-completed {kind} turn "
                            f"(completion_event set) — #846"
                        )
                        delivery = t.scheduler_delivery
                        if delivery is not None and not delivery.done():
                            delivery.set_result(False)
                        return False
                    t.replay_count += 1
                    if replay_cap and t.replay_count > replay_cap:
                        _log(
                            f"tmux[{self.agent_name}]: DROPPING {kind} turn "
                            f"after {t.replay_count - 1} replay(s) "
                            f"(cap={replay_cap}) instead of requeuing — #846 "
                            f"replay-amplification guard"
                        )
                        if ev is not None and not ev.is_set():
                            ev.set()
                        delivery = t.scheduler_delivery
                        if delivery is not None and not delivery.done():
                            delivery.set_result(False)
                        return False
                    self._trace_scheduler_turn(t, "replay", reason="watchdog_replay")
                    # Its old FIFO metadata was removed above. Allow the
                    # replacement-pane delivery to record a fresh entry.
                    t.pane_delivery_recorded = False
                    return True

                replay: list[_QueuedTurn] = []
                # A head with no transcript queue-dequeue/user-row receipt was
                # pasted but never observed as accepted by the REPL.  It is an
                # undelivered item, not failed in-progress work: preserve it
                # across force_restart ahead of the later tail/in-hand turns.
                # Accepted heads retain the historical abandon behavior to
                # avoid duplicating side effects after partial processing.
                head_replayed = False
                if not head.turn.transport_accepted and _consider_replay(
                    head.turn, kind="unaccepted_head"
                ):
                    # A scheduler turn was originally pasted by its dedicated
                    # out-of-band delivery task and remains listed only until
                    # the transcript acceptance receipt resolves.  Detach it
                    # before force_restart→disconnect so that teardown neither
                    # resolves the still-valid receipt False nor treats this
                    # preserved turn as an abandoned scheduler delivery.  The
                    # ordinary replay worker keeps scheduler_serialized=True;
                    # its slot check explicitly excludes that same in-hand
                    # replay candidate, while still waiting behind earlier
                    # work.
                    if head.turn.scheduler_serialized:
                        self._transfer_scheduler_replay_ownership(head.turn)
                    # Any enqueue/dequeue evidence belonged to the killed pane.
                    # Re-arm exact matching for the replacement paste.
                    head.turn.pane_delivery_started = False
                    head.turn.pane_queue_enqueued = False
                    replay.append(head.turn)
                    head_replayed = True
                tail_replayed = 0
                for i, entry in enumerate(tail_entries):
                    if tail_cap and tail_replayed >= tail_cap:
                        remaining = tail_entries[i:]
                        _log(
                            f"tmux[{self.agent_name}]: tail replay cap "
                            f"{tail_cap} reached — dropping {len(remaining)} "
                            f"remaining tail turn(s) (#846); firing their "
                            f"completion_events"
                        )
                        for dropped in remaining:
                            de = dropped.turn.completion_event
                            if de is not None and not de.is_set():
                                de.set()
                            delivery = dropped.turn.scheduler_delivery
                            if delivery is not None and not delivery.done():
                                delivery.set_result(False)
                        break
                    if _consider_replay(entry.turn, kind="tail"):
                        replay.append(entry.turn)
                        tail_replayed += 1
                if in_hand is not None and _consider_replay(in_hand, kind="in_hand"):
                    replay.append(in_hand)
                if replay:
                    # Prepend ``replay`` to ``_message_queue``: drain
                    # current queue contents, push replay first, then
                    # the original backlog. Preserves FIFO across the
                    # boundary. ``asyncio.Queue`` has no put-front, so
                    # the drain+repush is the canonical pattern.
                    self._prepend_message_queue(replay)
                    _log(
                        f"tmux[{self.agent_name}]: requeued "
                        f"{len(replay)} turn(s) for replay after "
                        f"force_restart (tail={tail_replayed}/"
                        f"{len(tail_entries)}, "
                        f"unaccepted_head={'yes' if head_replayed else 'no'}, "
                        f"in_hand={'yes' if in_hand else 'no'})"
                    )

                # ACCEPTED HEAD ONLY: fire its completion_event. An unaccepted
                # head is replayed with its event still unset; accepted work
                # may have made partial side-effecting progress and remains
                # definitively abandoned to avoid duplicate execution.
                # Tail entries' events stay UNSET so wait_for_completion
                # callers wait for the actual rerun, not the watchdog
                # itself. Critical contract — Murzik review on PR #561.
                if (
                    not head_replayed
                    and head.completion_event is not None
                    and not head.completion_event.is_set()
                ):
                    head.completion_event.set()
                head_delivery = head.turn.scheduler_delivery
                if (
                    not head_replayed
                    and head_delivery is not None
                    and not head_delivery.done()
                ):
                    head_delivery.set_result(False)
                self._turn_done.set()
                self._stats["errors"] += 1
                self._stats["turn_timeouts"] = (
                    self._stats.get("turn_timeouts", 0) + 1
                )
                # Schedule force_restart in the background — must NOT
                # await it here because force_restart→disconnect cancels
                # this watchdog task and awaits its completion, which
                # would deadlock.
                #
                # ``bypass_guard=True``: Murzik review on commit 3.
                # The watchdog has already (a) abandoned the head's
                # completion_event, (b) moved tail/in_hand replay into
                # ``_message_queue``, (c) cancelled the only worker.
                # If ``force_restart`` honored the persistence guard
                # and returned False, the session would stay CONNECTED
                # with no worker and no watchdog to consume the replay
                # queue or recover — silently inert. The guard exists
                # to preserve completed-but-unsaved state mid-
                # conversation; once the head has wedged for
                # ``_TURN_DONE_TIMEOUT_SEC``, that conversation state
                # is already corrupted, so the guard's premise no
                # longer holds. See ``force_restart`` docstring.
                if self._recovery_ownership_enabled():
                    self._start_force_restart(lambda: self._force_restart(bypass_guard=True))
                else:
                    asyncio.create_task(self.force_restart(bypass_guard=True))
                return
        except asyncio.CancelledError:
            _log(f"tmux[{self.agent_name}]: inflight watchdog cancelled")
        except Exception as e:
            _log(f"tmux[{self.agent_name}]: inflight watchdog error: {e}")

    def _context_lock_path(self) -> Path:
        """Path of this agent's daemon-level context lock file.

        See ``_TRANSPORT_LOCK_DIR`` for the directory rationale. Returns
        a path without creating it — the file's existence (not contents)
        is the signal, and creation/removal is the context manager's job.
        """
        return _TRANSPORT_LOCK_DIR / f"{self.agent_name}.lock"

    async def _wait_for_scheduler_delivery_slot(
        self, turn: _QueuedTurn
    ) -> None:
        """Wait until no pane turn is running before a scheduler paste."""
        if not turn.scheduler_serialized:
            return

        if self._scheduler_receipt_terminal(turn):
            raise _SchedulerDeliveryCancelled
        while self._scheduler_pane_busy(turn):
            if self._scheduler_receipt_terminal(turn):
                raise _SchedulerDeliveryCancelled
            self._log_scheduler_paste_held(turn)
            await asyncio.sleep(0.25)

        if self._scheduler_receipt_terminal(turn):
            raise _SchedulerDeliveryCancelled

    def _scheduler_busy_deadline_reached(self, turn: _QueuedTurn | None) -> bool:
        if turn is None or not turn.scheduler_serialized:
            return False
        deadline = turn.scheduler_busy_deliver_at
        if deadline is None:
            deadline = turn.queued_at + min(scheduler_busy_delay(), 1800.0)
        return time.time() >= deadline

    def _scheduler_pane_busy(
        self, candidate: _QueuedTurn | None = None
    ) -> bool:
        """Conservative busy verdict for safe scheduled-prompt injection.

        ``candidate`` is normally delivered by an out-of-band scheduler task,
        so ordinary in-hand/queued work remains ahead of it.  After #943
        preserves an unaccepted scheduler head across force_restart, the
        ordinary replay worker itself holds that candidate.  Exclude only that
        identity (and queue items necessarily behind it) to avoid a self-wait;
        all earlier pane work and live-idle evidence still gate the paste.
        """
        if self._scheduler_busy_deadline_reached(candidate):
            if candidate.scheduler_accept is None:
                return self._has_unresolved_pasted_acceptance()
            return any(
                self._paste_blocks_due_wake(holder, candidate)
                for holder in self._unresolved_pasted_acceptance_holders()
            )
        candidate_in_worker = (
            candidate is not None and self._inflight_turn is candidate
        )
        if (
            self._inflight_tool_calls
            or (
                self._inflight_turn is not None
                and not candidate_in_worker
            )
            or (
                not self._message_queue.empty()
                and not candidate_in_worker
            )
        ):
            return True
        # An observed physical paste with an unresolved exact receipt is live
        # state. It outranks a newer idle row: idle may clear stale accepted
        # metas, but it cannot make an unreceipted paste safe to overlap or
        # replay. Include occurrence tickets because a racing Stop can retire
        # the turn from the ordinary inflight collections before dequeue.
        if self._has_unresolved_pasted_acceptance():
            return True
        live_status_fn = getattr(self._config, "live_status_fn", None)
        if live_status_fn is None:
            return True
        try:
            live = live_status_fn() or {}
        except Exception:
            return True
        last_updated = live.get("last_updated")
        spawn_at = self._current_session_started_at
        if (
            not self._inflight_metas
            and spawn_at > 0
            and isinstance(last_updated, (int, float))
            and not isinstance(last_updated, bool)
            and 0 < last_updated <= spawn_at
        ):
            # #635 A3 — boot-phantom reconciliation. ``connect()`` always
            # reaps any surviving pane before freshly spawning the REPL, so a
            # persisted hook row stamped BEFORE ``_current_session_started_at``
            # can only describe a dead process. Every in-daemon busy signal is
            # already quiet here (tool calls, in-hand turn, queue, unresolved
            # pastes above; the empty meta deque means nothing was pasted this
            # process life), so nothing can be in flight that this row could
            # be describing. Without this, an unclean-restart "working" row
            # froze every scheduler drain until an unrelated turn rewrote it,
            # and the drain budget then terminalized real wakes (#635).
            return False
        if live.get("status") != "idle":
            return True
        if not (
            isinstance(last_updated, (int, float))
            and not isinstance(last_updated, bool)
            and last_updated > 0
        ):
            return True

        # Claude Code can consume several pane pastes in one native queued turn
        # and emit one final Stop hook. That leaves extra routing metas even
        # though the pane is explicitly idle. Trust that idle only when it was
        # reported after every successful paste; an idle row older than any
        # local inflight meta still fails closed.
        for entry in self._inflight_metas:
            dispatched_at = getattr(entry, "dispatched_at", None)
            if not (
                isinstance(dispatched_at, (int, float))
                and not isinstance(dispatched_at, bool)
                and dispatched_at > 0
                and last_updated >= dispatched_at
            ):
                return True
        return False

    def scheduler_drain_busy(self) -> bool:
        """Fresh conservative pane verdict for the periodic wake drain.

        Receipt waits deliberately use the wider watchdog liveness window.
        The drain instead asks whether pane FIFO/tool state or a live status
        newer than every paste still blocks a scheduler turn right now. This
        lets an explicit idle boundary override monitor writes attached to a
        stale inflight meta without weakening teardown protection (#1098).
        """
        if self.state != SessionState.CONNECTED:
            return False
        return self._scheduler_pane_busy()

    @staticmethod
    def _transcript_prompt_identity(content: str | None) -> str | None:
        """Unwrap exactly one Claude Code 2.1.278 pasted-content envelope.

        The closing tag carries the same four-hex id as the opening tag.
        Only the two framing newlines are removed; raw prompt whitespace is
        significant. Malformed, nested, or multiple envelopes stay unchanged.
        Callers compare the original bytes first to preserve literal markup.
        """
        if content is None:
            return None
        match = re.fullmatch(
            r'<pasted_content id="([0-9a-fA-F]{4})">\n(.*)\n'
            r'</pasted_content id="\1">',
            content.strip(),
            flags=re.DOTALL,
        )
        if match is None:
            return content
        inner = match.group(2)
        if "<pasted_content" in inner or "</pasted_content" in inner:
            return content
        return inner

    @classmethod
    def _transcript_prompt_matches(cls, prompt: str, content: str | None) -> bool:
        """The client can drop edge newlines before wrapping a paste.

        Keep literal markup, spaces and interior bytes significant. Compare
        the three queue legs to each other verbatim, including the wrapper id.
        """
        if content is None:
            return False
        if prompt == content:
            return True
        expected = prompt.strip("\n")
        if not expected:
            return False
        if expected == content.strip("\n"):
            return True
        inner = cls._transcript_prompt_identity(content)
        return inner is not None and expected == inner.strip("\n")

    @staticmethod
    def _transcript_user_text(entry: dict) -> str | None:
        """Extract a plain user prompt from either known transcript shape."""
        if entry.get("isCompactSummary"):
            # A summary can repeat an older fire verbatim after a new paste.
            return None
        message = entry.get("message") or {}
        content = message.get("content") if isinstance(message, dict) else None
        if isinstance(content, str):
            return content
        if not isinstance(content, list):
            return None
        text_parts = [
            block.get("text", "")
            for block in content
            if (
                isinstance(block, dict)
                and block.get("type") == "text"
                and isinstance(block.get("text"), str)
            )
        ]
        return "".join(text_parts) if text_parts else None

    def _acceptance_candidates(self) -> list[_QueuedTurn]:
        """Return known pane turns oldest-first, without duplicate objects."""
        candidates = [entry.turn for entry in self._inflight_metas]
        if self._inflight_turn is not None:
            candidates.append(self._inflight_turn)
        candidates.extend(self._scheduler_pending_turns)
        unique: dict[int, _QueuedTurn] = {}
        for turn in candidates:
            unique.setdefault(id(turn), turn)
        return sorted(unique.values(), key=lambda turn: turn.queued_at)

    @staticmethod
    def _first_unoccupied_prompt_span(
        content: str,
        prompt: str,
        occupied: list[tuple[int, int]],
    ) -> tuple[int, int] | None:
        """Return the first full prompt occurrence not overlapping a claim."""
        if not prompt:
            return None
        search_from = 0
        while True:
            start = content.find(prompt, search_from)
            if start < 0:
                return None
            end = start + len(prompt)
            if all(
                end <= used_start or start >= used_end
                for used_start, used_end in occupied
            ):
                return start, end
            search_from = start + 1

    def _folded_acceptance_turns(self, content: str) -> list[_QueuedTurn]:
        """Allocate one folded user-row occurrence per pending pane turn."""
        occupied: list[tuple[int, int]] = []
        matched: list[_QueuedTurn] = []
        for turn in self._acceptance_candidates():
            if not turn.pane_delivery_started or not turn.prompt:
                continue
            if (
                not turn.transport_accepted
                and turn.submission_receipt is not None
                and turn.submission_receipt.done()
                and not self._receipt_accepted(turn.submission_receipt)
            ):
                continue
            span = self._first_unoccupied_prompt_span(
                content,
                turn.prompt,
                occupied,
            )
            if span is None:
                continue
            occupied.append(span)
            # Accepted occurrences still reserve their span so a replayed row
            # cannot donate it, but _mark_transport_accepted must not run twice.
            if not turn.transport_accepted:
                matched.append(turn)
        return matched

    def _match_acceptance_turn(
        self, prompt: str, *, for_enqueue: bool = False
    ) -> _QueuedTurn | None:
        """Match an exact transcript prompt to its oldest pending pane turn."""
        return self._match_acceptance_content(prompt, for_enqueue=for_enqueue)

    def _match_acceptance_content(
        self, content: str, *, for_enqueue: bool = False
    ) -> _QueuedTurn | None:
        """Match exact content even when its original turn meta was retired."""
        for turn in self._acceptance_candidates():
            if (
                not turn.pane_delivery_started
                or turn.transport_accepted
                or not self._transcript_prompt_matches(turn.prompt, content)
                or (
                    turn.submission_receipt is not None
                    and turn.submission_receipt.done()
                    and not self._receipt_accepted(turn.submission_receipt)
                )
            ):
                continue
            if for_enqueue and turn.pane_queue_enqueued:
                continue
            return turn
        return None

    @staticmethod
    def _transcript_entry_matches_ticket(
        *,
        entry_offset: int | None,
        source_identity: tuple[int, int] | None,
        ticket_offset: int | None,
        ticket_identity: tuple[int, int] | None,
    ) -> bool:
        """Whether one live row is bound to a frozen pre-paste ticket."""
        return bool(
            source_identity is not None
            and ticket_identity is not None
            and source_identity == ticket_identity
            and entry_offset is not None
            and ticket_offset is not None
            and entry_offset >= ticket_offset
        )

    def _check_receipt_ticket(
        self,
        turn: _QueuedTurn,
        kind: str | None,
        entry_offset: int | None,
        source_identity: _TranscriptSourceKey | None,
        ticket_offset: int | None,
        ticket_identity: _TranscriptSourceKey | None,
        entry: dict | None = None,
    ) -> bool:
        session = turn.transcript_session_id_at_paste
        if ticket_identity is None or ticket_offset is None:
            reason = "missing_ticket"
        elif source_identity is None or entry_offset is None:
            reason = "missing_source"
        elif session and (
            session != self._bound_transcript_session_id
            or (entry and entry.get("sessionId", session) != session)
        ):
            reason = "wrong_session"
        elif source_identity == ticket_identity:
            if entry_offset >= ticket_offset:
                return True
            reason = "before_paste"
        elif (
            not session
            or turn.scheduler_marked_at is None
            or not isinstance(self._tailer, TmuxTranscriptTailer)
        ):
            reason = "wrong_source"
        else:
            # Live dispatch already verified the current file. Offsets cannot
            # cross an inode change. Use the client's millisecond time when
            # present. A fold chain also requires its verified enqueue first.
            stamp = entry.get("timestamp") if entry else None
            if stamp is None:
                return True
            try:
                written = datetime.fromisoformat(stamp)
                if written.tzinfo is None:
                    reason = "invalid_timestamp"
                elif int(written.timestamp() * 1000) < int(turn.scheduler_marked_at * 1000):
                    reason = "before_paste"
                else:
                    return True
            except (ValueError, TypeError, OverflowError):
                reason = "invalid_timestamp"
        if turn.scheduler_serialized and kind is not None:
            _log(
                f"tmux[{self.agent_name}]: SCHEDULER_RECEIPT_REJECTED row={kind} "
                f"reason={reason} entry_offset={entry_offset} ticket_offset={ticket_offset}"
            )
        return False

    def _live_user_row_matches_turn_ticket(
        self,
        turn: _QueuedTurn,
        entry: dict,
        *,
        entry_offset: int | None,
        source_identity: tuple[int, int] | None,
    ) -> bool:
        """Check the pre-paste ticket even before routing metadata exists."""
        identity = turn.transcript_file_identity_at_paste
        offset = turn.transcript_offset_at_paste
        if identity is not None and offset is not None:
            return self._check_receipt_ticket(
                turn, "user", entry_offset, source_identity, offset, identity, entry,
            )
        cold_start = (
            turn.transcript_path_at_paste is not None
            and identity is None
            and offset == 0
        )
        detail = ""
        if cold_start:
            # Preserve first-turn acceptance when the file did not exist at
            # paste. Anchor/first-materialization certification is a follow-up.
            shape = "cold-start"
            reason = "cold_start_ticket_unverified"
            cold_reason = (
                "placeholder" if turn.transcript_path_at_paste == _PLACEHOLDER_TRANSCRIPT_PATH
                else "file_missing"
            )
            detail = f" cold_start_reason={cold_reason!r}"
        else:
            shape = "unbound" if turn.transcript_path_at_paste is None else "inaccessible"
            reason = "no paste ticket"
        if shape not in turn.transcript_ticket_warned_shapes:
            turn.transcript_ticket_warned_shapes.add(shape)
            _log(
                f"WARNING live user-row ticket turn_id={id(turn)} "
                f"entry_offset={entry_offset} shape={shape} reason={reason!r}{detail}"
            )
        return cold_start

    @staticmethod
    def _fold_pair_rows_share_occurrence(
        *,
        enqueue_offset: int | None,
        enqueue_identity: tuple[int, int] | None,
        remove_offset: int | None,
        remove_identity: tuple[int, int] | None,
        attachment_offset: int | None,
        attachment_identity: tuple[int, int] | None,
        occurrence_ids: tuple[int | None, int | None, int | None] | None = None,
    ) -> bool:
        """Require one source-local, enqueue-created fold occurrence."""
        identities = (
            enqueue_identity,
            remove_identity,
            attachment_identity,
        )
        offsets = (
            enqueue_offset,
            remove_offset,
            attachment_offset,
        )
        if (
            any(identity is None for identity in identities)
            or len(set(identities)) != 1
            or any(offset is None for offset in offsets)
        ):
            return False
        assert enqueue_offset is not None
        assert remove_offset is not None
        assert attachment_offset is not None
        if not (
            enqueue_offset < remove_offset
            and enqueue_offset < attachment_offset
        ):
            return False
        if occurrence_ids is None:
            return True
        return (
            all(occurrence_id is not None for occurrence_id in occurrence_ids)
            and len(set(occurrence_ids)) == 1
        )

    def _inflight_meta_for_turn(
        self, turn: _QueuedTurn | None
    ) -> _InflightMeta | None:
        """Return the live metadata that owns ``turn``, if it still exists."""
        if turn is None:
            return None
        return next(
            (meta for meta in self._inflight_metas if meta.turn is turn),
            None,
        )

    @staticmethod
    def _fold_pair_prompt_bytes(prompt: str) -> int:
        """Stable byte accounting for hostile or malformed prompt text."""
        return len(prompt.encode("utf-8", errors="replace"))

    def _next_fold_occurrence_id(self) -> int:
        """Allocate one enqueue-created identity inside this pane epoch."""
        occurrence_id = self._pane_fold_next_occurrence_id
        self._pane_fold_next_occurrence_id += 1
        return occurrence_id

    @staticmethod
    def _fold_pair_key(
        prompt: str,
        source_identity: tuple[int, int] | None,
    ) -> _FoldPairKey:
        return source_identity, prompt

    def _fold_pair_key_is_ambiguous(
        self,
        prompt: str,
        source_identity: tuple[int, int] | None,
    ) -> bool:
        return (
            self._pane_fold_certification_disabled
            or self._fold_pair_key(prompt, source_identity)
            in self._pane_fold_ambiguous_keys
        )

    def _log_fold_pair_eviction(
        self,
        *,
        operation: str,
        prompt: str,
        bounds: list[str],
    ) -> None:
        header = prompt.splitlines()[0] if prompt else ""
        _log(
            f"tmux[{self.agent_name}]: FOLD_PAIR_EVIDENCE_EVICT "
            f"operation={operation} prompt_header={header!r} "
            f"bound={'+'.join(bounds)}"
        )

    def _purge_fold_pair_key(self, key: _FoldPairKey) -> None:
        """Drop both split-cache sides for one exact key with exact accounting."""
        source_identity, prompt = key
        kept_attachments: deque[_QueuedCommandAttachmentEvidence] = deque()
        removed_attachment_bytes = 0
        removed_attachments = False
        for evidence in self._pane_fold_attachments:
            if (
                evidence.source_identity == source_identity
                and evidence.prompt == prompt
            ):
                removed_attachments = True
                removed_attachment_bytes += self._fold_pair_prompt_bytes(
                    evidence.prompt
                )
            else:
                kept_attachments.append(evidence)
        if removed_attachments:
            self._pane_fold_attachments = kept_attachments
            self._pane_fold_attachment_bytes -= removed_attachment_bytes

        kept_removes: deque[_RemovedPromptEvidence] = deque()
        removed_remove_bytes = 0
        removed_removes = False
        for evidence in self._pane_fold_removes:
            if (
                evidence.source_identity == source_identity
                and (evidence.queued.content or "") == prompt
            ):
                removed_removes = True
                removed_remove_bytes += self._fold_pair_prompt_bytes(prompt)
            else:
                kept_removes.append(evidence)
        if removed_removes:
            self._pane_fold_removes = kept_removes
            self._pane_fold_remove_bytes -= removed_remove_bytes

    def _fence_fold_pair_key(
        self,
        *,
        prompt: str,
        source_identity: tuple[int, int] | None,
        side: str,
        reason: str,
        bounds: list[str] | None = None,
    ) -> None:
        """Make one lost occurrence permanently non-positive for this epoch."""
        key = self._fold_pair_key(prompt, source_identity)
        first_fence = (
            not self._pane_fold_certification_disabled
            and key not in self._pane_fold_ambiguous_keys
        )
        if first_fence:
            prompt_bytes = self._fold_pair_prompt_bytes(prompt)
            exceeded: list[str] = []
            if (
                len(self._pane_fold_ambiguous_keys) + 1
                > _FOLD_PAIR_MAX_OCCURRENCES
            ):
                exceeded.append("occurrence")
            if (
                self._pane_fold_ambiguous_bytes + prompt_bytes
                > _FOLD_PAIR_MAX_PROMPT_BYTES
            ):
                exceeded.append("byte")
            if exceeded:
                self._pane_fold_certification_disabled = True
                self._pane_fold_ambiguous_keys.clear()
                self._pane_fold_ambiguous_bytes = 0
                header = prompt.splitlines()[0] if prompt else ""
                _log(
                    f"tmux[{self.agent_name}]: "
                    "FOLD_PAIR_CERTIFICATION_DISABLED "
                    f"side={side} reason={reason} "
                    f"bound={'+'.join(exceeded)} "
                    f"prompt_header={header!r}"
                )
            else:
                self._pane_fold_ambiguous_keys.add(key)
                self._pane_fold_ambiguous_bytes += prompt_bytes
                header = prompt.splitlines()[0] if prompt else ""
                bound_text = (
                    f" bound={'+'.join(bounds)}" if bounds else ""
                )
                _log(
                    f"tmux[{self.agent_name}]: FOLD_PAIR_OCCURRENCE_AMBIGUOUS "
                    f"side={side} reason={reason}{bound_text} "
                    f"prompt_header={header!r}"
                )

        # G1 occurrence IDs prevent ordinary cross-pairing. This G2 fence is
        # independently required once either split-cache side is lost: equal
        # bytes cannot prove which occurrence owns a later orphan.
        self._purge_fold_pair_key(key)

    def _trim_fold_attachments(self) -> None:
        """Enforce both live attachment-cache bounds, oldest first."""
        while self._pane_fold_attachments:
            bounds: list[str] = []
            if len(self._pane_fold_attachments) > _FOLD_PAIR_MAX_OCCURRENCES:
                bounds.append("occurrence")
            if self._pane_fold_attachment_bytes > _FOLD_PAIR_MAX_PROMPT_BYTES:
                bounds.append("byte")
            if not bounds:
                return
            evicted = self._pane_fold_attachments[0]
            self._log_fold_pair_eviction(
                operation="attachment",
                prompt=evicted.prompt,
                bounds=bounds,
            )
            if evicted.occurrence_id is None:
                self._pane_fold_attachments.popleft()
                self._pane_fold_attachment_bytes -= self._fold_pair_prompt_bytes(
                    evicted.prompt
                )
            else:
                self._fence_fold_pair_key(
                    prompt=evicted.prompt,
                    source_identity=evicted.source_identity,
                    side="attachment",
                    reason="eviction",
                    bounds=bounds,
                )

    def _trim_fold_removes(self) -> None:
        """Enforce both live remove-cache bounds, oldest first."""
        while self._pane_fold_removes:
            bounds: list[str] = []
            if len(self._pane_fold_removes) > _FOLD_PAIR_MAX_OCCURRENCES:
                bounds.append("occurrence")
            if self._pane_fold_remove_bytes > _FOLD_PAIR_MAX_PROMPT_BYTES:
                bounds.append("byte")
            if not bounds:
                return
            evicted = self._pane_fold_removes[0]
            prompt = evicted.queued.content or ""
            self._log_fold_pair_eviction(
                operation="remove",
                prompt=prompt,
                bounds=bounds,
            )
            self._fence_fold_pair_key(
                prompt=prompt,
                source_identity=evicted.source_identity,
                side="remove",
                reason="eviction",
                bounds=bounds,
            )

    def _cache_fold_attachment(
        self, evidence: _QueuedCommandAttachmentEvidence
    ) -> None:
        self._pane_fold_attachments.append(evidence)
        self._pane_fold_attachment_bytes += self._fold_pair_prompt_bytes(
            evidence.prompt
        )
        self._trim_fold_attachments()

    def _cache_fold_remove(self, evidence: _RemovedPromptEvidence) -> None:
        self._pane_fold_removes.append(evidence)
        self._pane_fold_remove_bytes += self._fold_pair_prompt_bytes(
            evidence.queued.content or ""
        )
        self._trim_fold_removes()

    def _pop_fold_attachment(
        self, index: int
    ) -> _QueuedCommandAttachmentEvidence:
        evidence = self._pane_fold_attachments[index]
        del self._pane_fold_attachments[index]
        self._pane_fold_attachment_bytes -= self._fold_pair_prompt_bytes(
            evidence.prompt
        )
        return evidence

    def _pop_fold_remove(self, index: int) -> _RemovedPromptEvidence:
        evidence = self._pane_fold_removes[index]
        del self._pane_fold_removes[index]
        self._pane_fold_remove_bytes -= self._fold_pair_prompt_bytes(
            evidence.queued.content or ""
        )
        return evidence

    def _certify_fold_remove_pair(
        self,
        removed: _RemovedPromptEvidence,
        attachment: _QueuedCommandAttachmentEvidence,
    ) -> None:
        """Certify one consumed pair only when every frozen leg is valid."""
        queued = removed.queued
        if (
            queued.retired
            or queued.turn is None
            or queued.content != attachment.prompt
            or attachment.occurrence_id != queued.occurrence_id
            or self._fold_pair_key_is_ambiguous(
                attachment.prompt,
                removed.source_identity,
            )
        ):
            return
        ticket_offset = queued.ticket_offset
        ticket_identity = queued.ticket_identity
        if not self._fold_pair_rows_share_occurrence(
            enqueue_offset=queued.entry_offset,
            enqueue_identity=queued.source_identity,
            remove_offset=removed.entry_offset,
            remove_identity=removed.source_identity,
            attachment_offset=attachment.entry_offset,
            attachment_identity=attachment.source_identity,
            occurrence_ids=(
                queued.occurrence_id,
                removed.queued.occurrence_id,
                attachment.occurrence_id,
            ),
        ):
            return
        rows = (
            (queued.entry_offset, queued.source_identity),
            (removed.entry_offset, removed.source_identity),
            (attachment.entry_offset, attachment.source_identity),
        )
        if not all(
            self._check_receipt_ticket(
                queued.turn, "mid_turn_fold", row_offset, row_identity,
                ticket_offset, ticket_identity,
            )
            for row_offset, row_identity in rows
        ):
            return
        self._mark_transport_accepted(
            queued.turn, evidence="mid_turn_fold",
        )

    def _handle_fold_attachment(
        self,
        prompt: str,
        *,
        entry_offset: int | None,
        source_identity: tuple[int, int] | None,
    ) -> None:
        matching_remove = None
        occurrence_id = None
        if not self._fold_pair_key_is_ambiguous(prompt, source_identity):
            matching_remove = next(
                (
                    index
                    for index, removed in enumerate(self._pane_fold_removes)
                    if (
                        removed.queued.content == prompt
                        and removed.queued.source_identity == source_identity
                        and removed.source_identity == source_identity
                    )
                ),
                None,
            )
            if matching_remove is not None:
                occurrence_id = self._pane_fold_removes[
                    matching_remove
                ].queued.occurrence_id
            else:
                owned_occurrences = {
                    evidence.occurrence_id
                    for evidence in self._pane_fold_attachments
                    if evidence.occurrence_id is not None
                }
                open_enqueue = next(
                    (
                        evidence
                        for evidence in self._pane_queue_operations
                        if (
                            evidence.content == prompt
                            and evidence.source_identity == source_identity
                            and evidence.occurrence_id not in owned_occurrences
                        )
                    ),
                    None,
                )
                if open_enqueue is not None:
                    occurrence_id = open_enqueue.occurrence_id
        attachment = _QueuedCommandAttachmentEvidence(
            prompt,
            occurrence_id,
            entry_offset,
            source_identity,
        )
        if matching_remove is None:
            self._cache_fold_attachment(attachment)
            return
        removed = self._pop_fold_remove(matching_remove)
        self._certify_fold_remove_pair(removed, attachment)

    def _handle_fold_remove(
        self,
        queued: _QueuedPromptEvidence,
        *,
        entry_offset: int | None,
        source_identity: tuple[int, int] | None,
    ) -> None:
        removed = _RemovedPromptEvidence(
            queued,
            entry_offset,
            source_identity,
        )
        content = queued.content or ""
        matching_attachment = None
        if not self._fold_pair_key_is_ambiguous(content, source_identity):
            matching_attachment = next(
                (
                    index
                    for index, attachment in enumerate(
                        self._pane_fold_attachments
                    )
                    if (
                        attachment.prompt == content
                        and attachment.source_identity == source_identity
                        and attachment.occurrence_id == queued.occurrence_id
                    )
                ),
                None,
            )
        if matching_attachment is None:
            self._cache_fold_remove(removed)
            return
        attachment = self._pop_fold_attachment(matching_attachment)
        self._certify_fold_remove_pair(removed, attachment)

    def _purge_fold_removes_for_turn(self, turn: _QueuedTurn) -> None:
        """Drop old occurrence ownership before this turn is replay-armed."""
        keys: list[_FoldPairKey] = []
        seen: set[_FoldPairKey] = set()

        def _remember_key(key: _FoldPairKey) -> None:
            if key not in seen:
                seen.add(key)
                keys.append(key)

        owned_occurrences: set[tuple[tuple[int, int] | None, int]] = set()
        for evidence in self._pane_fold_removes:
            if evidence.queued.turn is turn:
                owned_occurrences.add(
                    (
                        evidence.queued.source_identity,
                        evidence.queued.occurrence_id,
                    )
                )
                _remember_key(
                    self._fold_pair_key(
                        evidence.queued.content or "",
                        evidence.source_identity,
                    )
                )
        for index, evidence in enumerate(self._pane_queue_operations):
            if evidence.turn is not turn:
                continue
            owned_occurrences.add(
                (evidence.source_identity, evidence.occurrence_id)
            )
            _remember_key(
                self._fold_pair_key(
                    evidence.content or "",
                    evidence.source_identity,
                )
            )
            # Preserve the native FIFO slot for M3's contentless dequeue, but
            # retire its acceptance ownership before the same turn is replayed.
            # Deleting it would shift a later occurrence onto the wrong turn.
            if not evidence.retired:
                self._pane_queue_operations[index] = replace(
                    evidence,
                    retired=True,
                )
        for evidence in self._pane_fold_attachments:
            if (
                evidence.occurrence_id is not None
                and (evidence.source_identity, evidence.occurrence_id)
                in owned_occurrences
            ):
                _remember_key(
                    self._fold_pair_key(
                        evidence.prompt,
                        evidence.source_identity,
                    )
                )
        for source_identity, prompt in keys:
            self._fence_fold_pair_key(
                prompt=prompt,
                source_identity=source_identity,
                side="remove",
                reason="replay_purge",
            )

    @staticmethod
    def _turn_has_unresolved_acceptance(turn: _QueuedTurn) -> bool:
        """Whether a consumed-content ticket must survive a racing Stop."""
        if turn.transport_accepted:
            return False
        return any(
            receipt is not None and not receipt.done()
            for receipt in (turn.scheduler_delivery, turn.submission_receipt)
        )

    def _unresolved_pasted_acceptance_holders(self) -> list[_QueuedTurn]:
        """List live pane occurrences that own unresolved exact receipts."""
        candidates = self._acceptance_candidates()
        candidates.extend(
            evidence.turn
            for evidence in self._pane_queue_operations
            if not evidence.retired and evidence.turn is not None
        )
        candidates.extend(
            evidence.turn
            for evidence in self._pane_dequeued_turns
            if not evidence.retired and evidence.turn is not None
        )
        candidates.extend(
            evidence.queued.turn
            for evidence in self._pane_fold_removes
            if (
                not evidence.queued.retired
                and evidence.queued.turn is not None
            )
        )
        seen: set[int] = set()
        holders: list[_QueuedTurn] = []
        for turn in candidates:
            identity = id(turn)
            if identity in seen:
                continue
            seen.add(identity)
            if (
                turn.pane_delivery_started
                and self._turn_has_unresolved_acceptance(turn)
            ):
                holders.append(turn)
        return holders

    def _paste_blocks_due_wake(self, holder: _QueuedTurn, candidate: _QueuedTurn) -> bool:
        """Only pass an old, durably fenced paste with independent text."""
        if (
            holder.scheduler_marked_at is None
            or time.time() - holder.scheduler_marked_at < PASTE_HOLD_SECONDS
            or not holder.pane_delivery_recorded
        ):
            return True
        # Leave native FIFO ownership intact for late dequeues. Do not expose a
        # second candidate that could claim the same exact or folded span.
        old, new = holder.prompt.strip("\n"), candidate.prompt.strip("\n")
        return old in new or new in old

    def _has_unresolved_pasted_acceptance(self) -> bool:
        """Whether any live pane occurrence owns an unresolved exact receipt."""
        return bool(self._unresolved_pasted_acceptance_holders())

    def _scheduler_turn_has_native_queue_evidence(self, turn: _QueuedTurn) -> bool:
        return (
            turn.pane_queue_enqueued
            or any(
                evidence.turn is turn and not evidence.retired
                for evidence in (*self._pane_queue_operations, *self._pane_dequeued_turns)
            )
            or any(
                evidence.queued.turn is turn and not evidence.queued.retired
                for evidence in self._pane_fold_removes
            )
        )

    def _record_unreceipted_scheduler_paste(self, entry: _InflightMeta) -> None:
        turn = entry.turn
        receipt = turn.scheduler_delivery
        unreceipted = (
            turn.scheduler_serialized
            and turn.pane_delivery_started
            and not turn.transport_accepted
            and receipt is not None
            and not receipt.done()
        )
        now = time.time()
        header = turn.prompt.splitlines()[0] if turn.prompt else ""
        if not turn.transport_accepted and not turn.pane_queue_enqueued:
            self._stats["pane_entries_popped_unaccepted"] += 1
            if not unreceipted:
                kind = (
                    "scheduler"
                    if turn.scheduler_serialized
                    else "internal"
                    if turn.internal
                    else "ordinary"
                )
                _log(
                    f"tmux[{self.agent_name}]: PANE_ENTRY_POPPED_UNACCEPTED "
                    f"kind={kind} paste_age_s={now - entry.dispatched_at:.1f} "
                    f"prompt_header={header!r}"
                )
        if not unreceipted:
            return
        ownership = "owned" if turn.scheduler_accept is not None else "owner-less"
        _log(
            f"tmux[{self.agent_name}]: SCHEDULER_PASTE_UNRECEIPTED "
            f"paste_age_s={now - entry.dispatched_at:.1f} owner={ownership} "
            f"prompt_header={header!r}"
        )
        if self._settle_unreceipted_scheduler_pastes_enabled and not any(
            pending.entry.turn is turn for pending in self._unreceipted_scheduler_pastes
        ):
            self._unreceipted_scheduler_pastes.append(_UnreceiptedSchedulerPaste(entry, now))

    def _settle_unreceipted_scheduler_pastes(self) -> None:
        """Settle popped scheduler pastes using fresh idle and exact evidence."""
        if not self._settle_unreceipted_scheduler_pastes_enabled:
            return
        for pending in list(self._unreceipted_scheduler_pastes):
            entry = pending.entry
            turn = entry.turn
            receipt = turn.scheduler_delivery
            if receipt is None or receipt.done() or turn.transport_accepted:
                self._unreceipted_scheduler_pastes.remove(pending)
                continue
            if self._scheduler_turn_has_native_queue_evidence(turn):
                pending.qualifying_ticks = 0
                continue
            live = self._read_live_status()
            updated = live.get("last_updated") if live else None
            if (
                not live
                or live.get("status") != "idle"
                or not isinstance(updated, (int, float))
                or isinstance(updated, bool)
                or not updated >= entry.dispatched_at
            ):
                pending.qualifying_ticks = 0
                continue
            consumed = self._phantom_consumption_verdicts([entry])[0]
            outcome = "undelivered"
            if consumed is True:
                self._mark_transport_accepted(
                    turn, evidence="pending_paste_probe",
                )
                outcome, reason = "accepted", "consumed"
            else:
                pending.qualifying_ticks += 1
                if pending.qualifying_ticks < 2:
                    continue
                if consumed is None:
                    reason = "probe_unavailable"
                elif turn.scheduler_accept is not None:
                    reason = "marked_fire"
                elif not self._watchdog_enabled():
                    reason = "watchdog_disabled"
                elif (cap := _inflight_replay_cap()) > 0 and turn.replay_count >= cap:
                    reason = "replay_cap"
                else:
                    turn.replay_count += 1
                    turn.scheduler_redelivery_paste = pending
                    self._purge_fold_removes_for_turn(turn)
                    turn.pane_delivery_recorded = False
                    turn.pane_delivery_started = False
                    turn.pane_queue_enqueued = False
                    if not any(candidate is turn for candidate in self._scheduler_pending_turns):
                        self._scheduler_pending_turns.append(turn)
                    task = asyncio.create_task(self._deliver_scheduler_turn(turn))
                    self._scheduler_delivery_tasks.add(task)
                    task.add_done_callback(
                        lambda done, _turn=turn: self._scheduler_delivery_done(done, _turn)
                    )
                    outcome, reason = "redelivered", "not_consumed"
                if outcome == "undelivered" and not receipt.done():
                    receipt.set_result(False)
            now = time.time()
            ownership = "owned" if turn.scheduler_accept is not None else "owner-less"
            _log(
                f"tmux[{self.agent_name}]: SCHEDULER_PASTE_SETTLED "
                f"outcome={outcome} reason={reason} "
                f"paste_age_s={now - entry.dispatched_at:.1f} "
                f"pop_age_s={now - pending.popped_at:.1f} owner={ownership} "
                f"replay_count={turn.replay_count}"
            )
            self._unreceipted_scheduler_pastes.remove(pending)

    def _log_scheduler_paste_held(self, turn: _QueuedTurn) -> None:
        if not self._scheduler_busy_deadline_reached(turn):
            return
        holders = self._unresolved_pasted_acceptance_holders()
        if not holders:
            return
        now = time.time()
        logged_at = turn.scheduler_paste_held_logged_at
        if logged_at is not None and now - logged_at < 300:
            return
        turn.scheduler_paste_held_logged_at = now
        holder = holders[0]
        ownership = "owned" if holder.scheduler_accept is not None else "owner-less"
        inflight = any(entry.turn is holder for entry in self._inflight_metas)
        unreceipted = any(
            pending.entry.turn is holder for pending in self._unreceipted_scheduler_pastes
        )
        _log(
            f"tmux[{self.agent_name}]: SCHEDULER_PASTE_HELD holder={ownership} "
            f"queued_age_s={now - holder.queued_at:.1f} inflight={inflight} "
            f"unreceipted={unreceipted} "
            f"native_queue={self._scheduler_turn_has_native_queue_evidence(holder)}"
        )

    def _retire_acceptance_evidence(self, turn: _QueuedTurn) -> None:
        """Tombstone this occurrence without shifting the native FIFO ledger."""
        for index, evidence in enumerate(self._pane_fold_removes):
            if evidence.queued.turn is turn:
                self._pane_fold_removes[index] = replace(
                    evidence,
                    queued=replace(evidence.queued, retired=True),
                )
                return
        for index, evidence in enumerate(self._pane_queue_operations):
            if evidence.turn is turn:
                self._pane_queue_operations[index] = replace(
                    evidence,
                    retired=True,
                )
                return
        for index, evidence in enumerate(self._pane_dequeued_turns):
            if evidence.turn is turn:
                self._pane_dequeued_turns[index] = _DequeuedPromptEvidence(
                    evidence.content,
                    evidence.accepted_at_dequeue,
                    evidence.turn,
                    retired=True,
                )
                return
        if turn.pane_queue_enqueued:
            # A matched ticket no longer present was already consumed. Never
            # tombstone a later equal-content occurrence owned by another turn.
            return
        for index, evidence in enumerate(self._pane_queue_operations):
            if (
                not evidence.retired
                and evidence.turn is None
                and self._transcript_prompt_matches(turn.prompt, evidence.content)
            ):
                self._pane_queue_operations[index] = replace(
                    evidence,
                    retired=True,
                )
                return
        for index, evidence in enumerate(self._pane_dequeued_turns):
            if (
                not evidence.retired
                and evidence.turn is None
                and self._transcript_prompt_matches(turn.prompt, evidence.content)
            ):
                self._pane_dequeued_turns[index] = _DequeuedPromptEvidence(
                    evidence.content,
                    evidence.accepted_at_dequeue,
                    evidence.turn,
                    retired=True,
                )
                return

    @staticmethod
    def _trace_scheduler_turn(turn, edge: str, **fields) -> None:
        owner = getattr(getattr(turn, "scheduler_accept", None), "__self__", None)
        trace = getattr(owner, "trace", None)
        if callable(trace):
            try:
                if "pointer" in fields:
                    fields["pointer"] = json.dumps(fields["pointer"], default=str)
                trace(edge, **fields)
            except Exception as exc:
                try:
                    owner.trace_failure(edge, exc)
                except Exception:
                    _log(f"schedule fire trace callback failed ({type(exc).__name__})")

    def _trace_observed_prompt(self, prompt, *, pointer, entry=None) -> None:
        # Observe separately from the acceptance matcher: matching failure is
        # itself a diagnostic class. Do not grant or change receipt authority.
        occupied: list[tuple[int, int]] = []
        for turn in self._acceptance_candidates():
            if not turn.pane_delivery_started:
                continue
            if isinstance(pointer, dict) and not self._check_receipt_ticket(
                turn, None, pointer.get("offset"), pointer.get("identity"),
                turn.transcript_offset_at_paste, turn.transcript_file_identity_at_paste, entry,
            ):
                continue
            if not occupied and self._transcript_prompt_matches(turn.prompt, prompt):
                span = (0, len(prompt))
            else:
                span = self._first_unoccupied_prompt_span(prompt, turn.prompt, occupied)
            if span is None:
                continue
            occupied.append(span)
            self._trace_scheduler_turn(turn, "observed", pointer=pointer)

    def _mark_transport_accepted(
        self, turn: _QueuedTurn | None, *, evidence: str = ""
    ) -> bool:
        """Late probes can prove acceptance without identifying a live turn."""
        if turn is None:
            return False
        if turn.transport_accepted:
            return True
        # A fast wake can write user+assistant+Stop rows before paste_text's
        # final tmux subprocess coroutine resumes. Reserve its FIFO metadata
        # synchronously on the exact user/dequeue row so the same-read Stop
        # callback has an entry to pop. _finish_turn_delivery is idempotent.
        if self._wake_requires_submission_receipt(turn):
            self._finish_turn_delivery(turn, fire_on_delivered=False)
        if turn.scheduler_accept is not None:
            self._trace_scheduler_turn(
                turn, "accept_source", matched_by="transcript_receipt", evidence=evidence,
            )
            try:
                if evidence in ("idle_phantom_probe", "pending_paste_probe", "redelivery_recheck"):
                    persisted = turn.scheduler_accept()
                else:
                    persisted, record_end = accept_in_turn(turn.scheduler_accept)
                    if record_end is not None:
                        self._scheduler_turn_ends.append(record_end)
            except Exception as exc:
                persisted = False
                _log(
                    f"tmux[{self.agent_name}]: "
                    "SCHEDULER_RECEIPT_PERSIST_FAILURE after exact transport "
                    f"acceptance ({type(exc).__name__}: {exc})"
                )
            if persisted is not True:
                # The prompt is already accepted and cannot safely be replayed.
                # Resolve the in-process receipt positively so the scheduler
                # gets one more chance to persist before shutdown, while the
                # loud log makes the degraded durability visible.
                _log(
                    f"tmux[{self.agent_name}]: "
                    "SCHEDULER_RECEIPT_PERSIST_FAILURE returned no durable "
                    "positive evidence; suppressing unsafe replay"
                )
        turn.transport_accepted = True
        # #667: mirror the just-confirmed acceptance into the durable delivery
        # ledger so a later re-entry of the same external message (across a
        # restart that wipes this in-memory fence) is suppressed at the inbound
        # entry point. Written strictly AFTER positive delivery evidence, so a
        # recorded key always means a genuine prior delivery — the guard can
        # only ever drop a true duplicate, never an undelivered message.
        # Internal/wake/scheduler turns carry no message_id and are skipped.
        if (
            turn.message_id
            and not turn.scheduler_serialized
            and self._registry is not None
        ):
            try:
                self._registry.mark_turn_delivered(
                    self.agent_name,
                    turn.platform,
                    turn.chat_id,
                    turn.message_id,
                    source=turn.platform,
                )
            except Exception as exc:
                # Durability is a safety net over the in-memory fence, never a
                # correctness precondition for this turn — log loudly and let
                # acceptance proceed rather than fail an accepted delivery.
                _log(
                    f"tmux[{self.agent_name}]: delivery-ledger mark failed "
                    f"({type(exc).__name__}: {exc})"
                )
        for receipt in (turn.scheduler_delivery, turn.submission_receipt):
            if receipt is not None and not receipt.done():
                receipt.set_result(True)
        return True

    def _wake_context_reload_guard_for(
        self, turn: _QueuedTurn
    ) -> _WakeContextReloadGuard | None:
        """Return the active guard when ``turn`` is its wrapped fallback."""
        guard = self._wake_context_reload_guard
        if guard is None or not turn.prompt.endswith(guard.instruction):
            return None
        return guard

    def _clear_wake_context_reload_guard(
        self, guard: _WakeContextReloadGuard
    ) -> None:
        """Clear ``guard`` only if it is still the active escalation epoch."""
        if self._wake_context_reload_guard is guard:
            self._wake_context_reload_guard = None

    def _observe_compaction(self, entry: dict) -> None:
        """Report an automatic compaction that bypassed the restart threshold."""
        from pinky_daemon.streaming_session import is_1m_model

        if (
            entry.get("subtype") != "compact_boundary"
            or self._ANALYTICS_PROVIDER != "anthropic"
            or not (self._config.model or "").startswith("claude-")
            or not is_1m_model(self._config.model)
        ):
            return
        metadata = entry.get("compactMetadata")
        if not isinstance(metadata, dict) or metadata.get("trigger") != "auto":
            return
        pre_tokens = metadata.get("preTokens")
        if type(pre_tokens) is not int or pre_tokens < 0:
            return
        threshold = round(
            self._max_tokens_for_model() * self._effective_restart_threshold_pct() / 100
        )
        session = self._bound_transcript_session_id or self.id
        if pre_tokens >= threshold or self._low_auto_compaction_session == session:
            return
        self._low_auto_compaction_session = session
        transcript_id = entry.get("sessionId")
        self._low_auto_compaction_transcript_id = (
            transcript_id if isinstance(transcript_id, str) else None
        )
        _log(
            f"tmux[{self.agent_name}]: WARNING automatic compaction preceded restart: "
            f"preTokens={pre_tokens} restartThreshold={threshold}"
        )

    def _on_transcript_entry(
        self,
        entry: dict,
        *,
        entry_offset: int | None = None,
        source_identity: tuple[int, int] | None = None,
    ) -> None:
        """Consume transcript evidence strong enough for exact-turn receipts."""
        entry_type = entry.get("type")
        if entry_type == "system":
            self._observe_compaction(entry)
        if (
            entry_type in ("queue-operation", "attachment", "user")
            and isinstance(self._tailer, TmuxTranscriptTailer)
            and source_identity is not None
        ):
            # Reject a stale descriptor even if it matches the original paste
            # ticket. A foreign row must never add or consume a native FIFO slot.
            try:
                bound = self._tailer.transcript_path.stat()
            except OSError:
                return
            if source_identity != (bound.st_dev, bound.st_ino):
                kind = entry.get("operation") if entry_type == "queue-operation" else entry_type
                if kind in ("user", "enqueue", "dequeue"):
                    _log(
                        f"tmux[{self.agent_name}]: SCHEDULER_RECEIPT_REJECTED row={kind} "
                        f"reason=wrong_source entry_offset={entry_offset}"
                    )
                return
        if entry_type == "queue-operation":
            operation = entry.get("operation")
            if operation == "enqueue":
                content = entry.get("content")
                turn = (
                    self._match_acceptance_content(content, for_enqueue=True)
                    if isinstance(content, str)
                    else None
                )
                # The tailer can run before paste_text returns. The turn
                # already owns its frozen ticket; routing metadata comes later.
                ticket = self._inflight_meta_for_turn(turn) or turn
                if (
                    turn is not None
                    and turn.scheduler_serialized
                    and ticket.transcript_file_identity_at_paste is not None
                    and not self._check_receipt_ticket(
                        turn, "enqueue", entry_offset, source_identity,
                        ticket.transcript_offset_at_paste, ticket.transcript_file_identity_at_paste,
                        entry,
                    )
                ):
                    # Preserve the native FIFO slot, without stealing the next
                    # equal fire's ownership on a delayed pre-paste enqueue.
                    turn = None
                if turn is not None:
                    turn.pane_queue_enqueued = True
                self._pane_queue_operations.append(
                    _QueuedPromptEvidence(
                        content=(
                            content if isinstance(content, str) else None
                        ),
                        turn=turn,
                        occurrence_id=self._next_fold_occurrence_id(),
                        entry_offset=entry_offset,
                        source_identity=source_identity,
                        ticket_offset=ticket.transcript_offset_at_paste if ticket else None,
                        ticket_identity=ticket.transcript_file_identity_at_paste if ticket else None,
                    )
                )
            elif operation == "dequeue" and self._pane_queue_operations:
                # A bound dequeue always consumes its slot. Rematching by
                # content after Stop can jump to a later equal scheduler row.
                queued_evidence = self._pane_queue_operations.popleft()
                content = queued_evidence.content
                turn = (
                    None if queued_evidence.retired else queued_evidence.turn
                )
                if (
                    turn is not None and turn.scheduler_serialized
                    and queued_evidence.ticket_identity is not None
                    and not self._check_receipt_ticket(
                        turn, "dequeue", entry_offset, source_identity,
                        queued_evidence.ticket_offset, queued_evidence.ticket_identity, entry,
                    )
                ):
                    turn.pane_queue_enqueued = False
                    return
                accepted = self._mark_transport_accepted(
                    turn, evidence="queue_dequeue",
                )
                self._pane_dequeued_turns.append(
                    _DequeuedPromptEvidence(
                        content,
                        accepted,
                        queued_evidence.turn,
                        queued_evidence.retired,
                    )
                )
            elif operation == "remove":
                content = entry.get("content")
                if isinstance(content, str):
                    matching_queue = next(
                        (
                            index
                            for index, evidence in enumerate(
                                self._pane_queue_operations
                            )
                            if evidence.content == content
                        ),
                        None,
                    )
                    if matching_queue is not None:
                        queued_evidence = self._pane_queue_operations[
                            matching_queue
                        ]
                        del self._pane_queue_operations[matching_queue]
                        self._handle_fold_remove(
                            queued_evidence,
                            entry_offset=entry_offset,
                            source_identity=source_identity,
                        )
            return

        if entry_type == "attachment":
            attachment = entry.get("attachment")
            if (
                isinstance(attachment, dict)
                and attachment.get("type") == "queued_command"
                and isinstance(attachment.get("prompt"), str)
            ):
                self._handle_fold_attachment(
                    attachment["prompt"],
                    entry_offset=entry_offset,
                    source_identity=source_identity,
                )
            return

        if entry_type == "user":
            prompt = self._transcript_user_text(entry)
            if prompt is not None:
                self._trace_observed_prompt(prompt, entry=entry, pointer={
                    "path": getattr(self._tailer, "transcript_path", ""),
                    "offset": entry_offset,
                    "identity": source_identity,
                })
                guard = self._wake_context_reload_guard
                if (
                    guard is not None
                    and self._transcript_prompt_matches(guard.original_turn.prompt, prompt)
                    and not guard.original_seen
                ):
                    guard.original_seen = True
                    _log(
                        f"tmux[{self.agent_name}]: LATE_SUBMISSION_DETECTED "
                        "for original orientation wake; remaining broker "
                        "escalation will be fenced"
                    )
                matching_dequeue = next(
                    (
                        index
                        for index, evidence in enumerate(
                            self._pane_dequeued_turns
                        )
                        if evidence.content is None
                        or evidence.content == prompt
                    ),
                    None,
                )
                if matching_dequeue is not None:
                    evidence = self._pane_dequeued_turns[matching_dequeue]
                    del self._pane_dequeued_turns[matching_dequeue]
                    if not evidence.accepted_at_dequeue and not evidence.retired:
                        self._mark_transport_accepted(
                            evidence.turn, evidence="dequeued_user_row",
                        )
                    return
                turn = self._match_acceptance_content(prompt)
                if turn is not None:
                    if self._live_user_row_matches_turn_ticket(
                        turn, entry,
                        entry_offset=entry_offset,
                        source_identity=source_identity,
                    ):
                        self._mark_transport_accepted(
                            turn, evidence="user_row",
                        )
                else:
                    for folded_turn in self._folded_acceptance_turns(prompt):
                        ticket = self._inflight_meta_for_turn(folded_turn) or folded_turn
                        if not self._check_receipt_ticket(
                            folded_turn, "folded_user", entry_offset, source_identity,
                            ticket.transcript_offset_at_paste, ticket.transcript_file_identity_at_paste,
                            entry,
                        ):
                            continue
                        self._mark_transport_accepted(
                            folded_turn, evidence="folded_user_row",
                        )

    @staticmethod
    def _resolve_submission_receipt(
        turn: _QueuedTurn, accepted: bool
    ) -> None:
        """Resolve one wake submission receipt once, if still pending."""
        receipt = turn.submission_receipt
        if receipt is not None and not receipt.done():
            receipt.set_result(accepted)

    @staticmethod
    def _receipt_state_label(receipt: asyncio.Future[bool] | None) -> str:
        """Compact receipt state for anomalous-drop diagnostics."""
        if receipt is None:
            return "absent"
        if not receipt.done():
            return "pending"
        if receipt.cancelled():
            return "cancelled"
        try:
            return "accepted" if receipt.result() is True else "rejected"
        except Exception:
            return "error"

    @staticmethod
    def _receipt_accepted(receipt: asyncio.Future[bool]) -> bool:
        """Read a terminal receipt without leaking cancellation/errors."""
        if not receipt.done() or receipt.cancelled():
            return False
        try:
            return receipt.result() is True
        except Exception:
            return False

    def _discard_unverified_turn_delivery(self, turn: _QueuedTurn) -> None:
        """Remove only ``turn``'s pane bookkeeping after receipt exhaustion."""
        entries = list(self._inflight_metas)
        removed_index = next(
            (i for i, entry in enumerate(entries) if entry.turn is turn),
            None,
        )
        if removed_index is not None:
            del entries[removed_index]
            self._inflight_metas = deque(entries)
            if removed_index == 0:
                self._inflight_pane_ext_anchor = None
                self._head_started_at = time.time() if entries else None
        # Receipt exhaustion retires ownership but cannot delete the physical
        # occurrence: a late dequeue still has to consume this FIFO slot before
        # any later equal-content turn can become eligible.
        self._retire_acceptance_evidence(turn)
        turn.pane_delivery_recorded = False

    @staticmethod
    def _wake_requires_submission_receipt(turn: _QueuedTurn) -> bool:
        """Whether ``turn`` is a production wake under the #953 contract."""
        return bool(
            turn.internal
            and turn.reason.startswith("wake_")
            and turn.submission_receipt is not None
        )

    async def _report_verified_wake_submission(
        self,
        turn: _QueuedTurn,
        *,
        started: float,
        submit_attempts: int,
    ) -> bool:
        """Emit one positive wake submission verdict."""
        # A positive wake proves the replacement transport can accept turns,
        # so a future independent context restart receives a fresh one-shot
        # transport-recovery budget.
        self._wake_submission_transport_recovery_used = False
        latency_ms = int((time.monotonic() - started) * 1000)
        _log(
            f"tmux[{self.agent_name}]: wake prompt submission VERIFIED "
            f"by transcript receipt (reason={turn.reason}, "
            f"submit_attempts={submit_attempts}, latency_ms={latency_ms})"
        )
        await self._emit_stream_event(
            {
                "type": "wake_prompt_submission_verified",
                "agent_name": self.agent_name,
                "reason": turn.reason,
                "submit_attempts": submit_attempts,
                "latency_ms": latency_ms,
            }
        )
        return True

    async def _emit_wake_submission_escalation(
        self,
        turn: _QueuedTurn,
        *,
        rung: str,
        outcome: str,
        detail: str = "",
    ) -> None:
        """Emit one bounded-ladder decision without logging prompt content."""
        suffix = f", detail={detail}" if detail else ""
        _log(
            f"tmux[{self.agent_name}]: WAKE SUBMISSION ESCALATION "
            f"rung={rung}, outcome={outcome}, reason={turn.reason}{suffix}"
        )
        await self._emit_stream_event(
            {
                "type": "wake_prompt_submission_escalation",
                "agent_name": self.agent_name,
                "reason": turn.reason,
                "rung": rung,
                "outcome": outcome,
                "detail": detail,
            }
        )

    async def _report_wake_submission_escalation_terminal(
        self, turn: _QueuedTurn, *, detail: str
    ) -> None:
        """Surface exhaustion as a terminal operator-visible outcome."""
        _log(
            f"tmux[{self.agent_name}]: WAKE SUBMISSION ESCALATION TERMINAL "
            f"— all bounded recovery rungs failed (reason={turn.reason}, "
            f"detail={detail})"
        )
        await self._emit_stream_event(
            {
                "type": "wake_prompt_submission_escalation_terminal",
                "agent_name": self.agent_name,
                "reason": turn.reason,
                "detail": detail,
            }
        )
        await self._report_terminal_wake_failure(turn)

    async def _wait_for_wake_submission_receipt_quiescence(
        self,
        turn: _QueuedTurn,
        *,
        started: float,
        submit_attempts: int,
    ) -> bool:
        """Wait once for lagging exact evidence without replaying the wake."""
        receipt = turn.submission_receipt
        if receipt is None:
            return False
        try:
            accepted = bool(
                await asyncio.wait_for(
                    asyncio.shield(receipt),
                    timeout=_WAKE_SUBMISSION_RECEIPT_QUIESCENCE_SEC,
                )
            )
        except asyncio.TimeoutError:
            # Prefer an exact row that resolves on the timeout boundary.
            accepted = self._receipt_accepted(receipt)
        except Exception:
            accepted = self._receipt_accepted(receipt)
        if not accepted:
            return False
        await self._report_verified_wake_submission(
            turn,
            started=started,
            submit_attempts=submit_attempts,
        )
        return True

    async def _inject_wake_context_reload(self, turn: _QueuedTurn) -> str:
        """Run the guarded broker-injection rung without replaying the wake."""
        guard = self._wake_context_reload_guard
        if guard is None or guard.original_turn is not turn:
            guard = _WakeContextReloadGuard(
                original_turn=turn,
                instruction=_WAKE_CONTEXT_RELOAD_INSTRUCTION,
            )
            self._wake_context_reload_guard = guard
        if guard.original_seen:
            await self._emit_wake_submission_escalation(
                turn,
                rung="broker_context_reload_enqueue",
                outcome="LATE_SUBMISSION_DETECTED",
                detail="fallback_aborted_before_enqueue",
            )
            self._clear_wake_context_reload_guard(guard)
            return "late_submission_detected"
        injector = self._config.wake_submission_recovery_injector
        if injector is None:
            await self._emit_wake_submission_escalation(
                turn,
                rung="broker_context_reload",
                outcome="failed",
                detail="injector_unavailable",
            )
            self._clear_wake_context_reload_guard(guard)
            return "failed"
        try:
            result = injector(
                self.agent_name,
                _WAKE_CONTEXT_RELOAD_INSTRUCTION,
            )
            if asyncio.iscoroutine(result):
                result = await asyncio.wait_for(
                    result,
                    timeout=_WAKE_SUBMISSION_BROKER_TIMEOUT_SEC,
                )
            delivered = result is True
        except Exception as exc:
            await self._emit_wake_submission_escalation(
                turn,
                rung="broker_context_reload",
                outcome="failed",
                detail=f"injector_raised_{type(exc).__name__}",
            )
            self._clear_wake_context_reload_guard(guard)
            return "failed"
        await self._emit_wake_submission_escalation(
            turn,
            rung="broker_context_reload",
            outcome="succeeded" if delivered else "failed",
            detail="context_reload_handoff" if delivered else "handoff_rejected",
        )
        if not delivered:
            self._clear_wake_context_reload_guard(guard)
            return "failed"
        return "queued"

    async def _run_wake_submission_transport_recovery(
        self, turn: _QueuedTurn
    ) -> None:
        """Own the one-shot fresh force-restart rung outside the worker."""
        # Let the old worker observe _WakeSubmissionRecoveryScheduled and exit
        # before force_restart disconnects it.
        await asyncio.sleep(0)
        self._config.force_fresh_context_once = True
        try:
            restarted = await self.force_restart(bypass_guard=True)
        except asyncio.CancelledError:
            self._config.force_fresh_context_once = False
            await self._report_wake_submission_escalation_terminal(
                turn, detail="force_restart_cancelled"
            )
            raise
        except Exception as exc:
            self._config.force_fresh_context_once = False
            await self._report_wake_submission_escalation_terminal(
                turn, detail=f"force_restart_raised_{type(exc).__name__}"
            )
            return
        if restarted:
            await self._emit_wake_submission_escalation(
                turn,
                rung="force_restart",
                outcome="succeeded",
                detail="fresh_transport_started",
            )
            return
        self._config.force_fresh_context_once = False
        await self._report_wake_submission_escalation_terminal(
            turn, detail="force_restart_rejected_or_failed"
        )

    async def _schedule_wake_submission_transport_recovery(
        self, turn: _QueuedTurn
    ) -> bool:
        """Schedule at most one force-restart until a wake verifies."""
        from pinky_daemon.resume_recovery import enabled

        if enabled():
            # A receipt timeout or failed context-reload delivery cannot prove
            # that resuming failed before execution. Pane attribution is pending.
            await self._report_wake_submission_escalation_terminal(
                turn, detail="resume_rejection_not_proven",
            )
            return False
        task = self._wake_submission_recovery_task
        if task is not None and not task.done():
            await self._report_wake_submission_escalation_terminal(
                turn, detail="force_restart_already_in_flight"
            )
            return False
        if self._wake_submission_transport_recovery_used:
            await self._report_wake_submission_escalation_terminal(
                turn, detail="force_restart_budget_exhausted"
            )
            return False
        self._wake_submission_transport_recovery_used = True
        self._wake_submission_recovery_task = asyncio.create_task(
            self._run_wake_submission_transport_recovery(turn)
        )
        await self._emit_wake_submission_escalation(
            turn,
            rung="force_restart",
            outcome="scheduled",
            detail="fresh_context_preserved",
        )
        return True

    async def _verify_wake_submission(
        self, turn: _QueuedTurn, *, allow_escalation: bool = True
    ) -> str:
        """Require exact turn-start evidence, retrying only a parked Enter."""
        receipt = turn.submission_receipt
        if receipt is None:
            return "verified"

        started = time.monotonic()
        prompt_visible: bool | None = None
        submit_attempts = 1  # paste_text already sent the initial Enter

        for retry_index in range(_WAKE_SUBMISSION_ENTER_RETRY_LIMIT + 1):
            try:
                accepted = bool(
                    await asyncio.wait_for(
                        asyncio.shield(receipt),
                        timeout=self._wake_receipt_timeout_sec(),
                    )
                )
            except asyncio.TimeoutError:
                # The receipt can resolve at the same event-loop boundary at
                # which wait_for reports its timeout. Prefer the exact positive
                # receipt over a stale timeout verdict.
                accepted = self._receipt_accepted(receipt)
            except Exception:
                accepted = self._receipt_accepted(receipt)

            if accepted:
                await self._report_verified_wake_submission(
                    turn,
                    started=started,
                    submit_attempts=submit_attempts,
                )
                return "verified"

            # A terminal/cancelled False receipt cannot become True later.
            if receipt.done():
                break
            if retry_index >= _WAKE_SUBMISSION_ENTER_RETRY_LIMIT:
                break

            # No exact receipt: retry only when the prompt is still visible.
            # Re-pasting here could duplicate a side-effecting wake turn.
            probe = await self._probe_wake_prompt_landed(turn)
            prompt_visible = None if probe == "unknown" else probe == "landed"
            if self._receipt_accepted(receipt):
                await self._report_verified_wake_submission(
                    turn,
                    started=started,
                    submit_attempts=submit_attempts,
                )
                return "verified"
            if not prompt_visible:
                break
            try:
                enter_result = await self._tmux.send_keys("", enter=True)
            except Exception as exc:
                _log(
                    f"tmux[{self.agent_name}]: wake prompt submit Enter retry "
                    f"raised ({type(exc).__name__}: {exc}); not claiming delivery"
                )
                break
            if not enter_result.ok:
                _log(
                    f"tmux[{self.agent_name}]: wake prompt submit Enter retry "
                    f"failed (rc={enter_result.returncode}, "
                    f"stderr={(enter_result.stderr or '').strip()!r}); "
                    f"not claiming delivery"
                )
                break
            submit_attempts += 1
            _log(
                f"tmux[{self.agent_name}]: wake prompt had no transcript "
                f"receipt; re-sent Enter only (reason={turn.reason}, "
                f"submit_attempt={submit_attempts})"
            )

        if prompt_visible is None and retry_index >= _WAKE_SUBMISSION_ENTER_RETRY_LIMIT:
            probe = await self._probe_wake_prompt_landed(turn)
            prompt_visible = None if probe == "unknown" else probe == "landed"
        # The exact row can land while the final best-effort pane probe yields.
        # Positive transcript evidence wins that timeout boundary.
        if self._receipt_accepted(receipt):
            await self._report_verified_wake_submission(
                turn,
                started=started,
                submit_attempts=submit_attempts,
            )
            return "verified"
        escalation_applies = bool(
            allow_escalation
            and turn.reason in {f"wake_{WakeReason.CONTEXT_RESTART.value}", f"wake_{WakeReason.RESUME.value}"}
            and _wake_submission_escalation_enabled()
        )
        if (
            escalation_applies
            and await self._wait_for_wake_submission_receipt_quiescence(
                turn,
                started=started,
                submit_attempts=submit_attempts,
            )
        ):
            return "verified"

        # Freeze the original wake before any diagnostic callback or fallback
        # can yield.  A late exact row must not turn the terminal verdict True
        # while a distinct broker CONTEXT-RELOAD handoff is already underway.
        self._resolve_submission_receipt(turn, False)
        latency_ms = int((time.monotonic() - started) * 1000)
        _log(
            f"tmux[{self.agent_name}]: wake prompt submission UNVERIFIED "
            f"after bounded Enter retries (reason={turn.reason}, "
            f"submit_attempts={submit_attempts}, latency_ms={latency_ms}, "
            f"prompt_visible={prompt_visible}); not claiming delivery"
            + ("; starting bounded escalation" if escalation_applies else "")
        )
        unverified_event = {
            "type": "wake_prompt_submission_unverified",
            "agent_name": self.agent_name,
            "reason": turn.reason,
            "submit_attempts": submit_attempts,
            "latency_ms": latency_ms,
            "prompt_visible": prompt_visible,
        }
        turn.wake_submit_attempts = submit_attempts
        turn.wake_submission_latency_ms = latency_ms
        if not escalation_applies:
            unverified_event["terminal"] = True
            turn.wake_terminal_reported = True
        if escalation_applies:
            unverified_event["escalating"] = True
            # Arm before the first escalation callback can yield. A late exact
            # original-wake row remains terminal-False for receipt/accounting,
            # but marks this epoch so the distinct fallback is fenced.
            self._wake_context_reload_guard = _WakeContextReloadGuard(
                original_turn=turn,
                instruction=_WAKE_CONTEXT_RELOAD_INSTRUCTION,
            )
        await self._emit_stream_event(unverified_event)
        if not escalation_applies:
            return "unverified"

        await self._emit_wake_submission_escalation(
            turn,
            rung="receipt_quiescence",
            outcome="expired",
            detail="late_receipt_not_observed",
        )
        injection = await self._inject_wake_context_reload(turn)
        if injection == "queued":
            return "fallback_queued"
        if injection == "late_submission_detected":
            return "late_submission_detected"
        return "recovery_required"

    async def _finish_submitted_turn(self, turn: _QueuedTurn) -> None:
        """Record pane delivery and enforce any exact wake receipt."""
        verify_submission = self._wake_requires_submission_receipt(turn)
        # Record the inflight meta before waiting: a very fast turn can write
        # user+assistant+Stop rows in one tailer read, and the Stop callback
        # must already have metadata to pop.
        self._finish_turn_delivery(
            turn,
            fire_on_delivered=not verify_submission,
        )
        if not verify_submission:
            return
        verdict = await self._verify_wake_submission(turn)
        if verdict == "verified":
            self._fire_on_delivered(turn)
            return

        self._discard_unverified_turn_delivery(turn)
        self._turn_done.set()
        if verdict == "fallback_queued":
            raise _WakeSubmissionFallbackQueued(
                "failed orientation wake replaced by broker context reload"
            )
        if verdict == "late_submission_detected":
            raise _WakeSubmissionLateDetected(
                "late original orientation wake stopped broker escalation"
            )
        if verdict == "recovery_required":
            if await self._schedule_wake_submission_transport_recovery(turn):
                raise _WakeSubmissionRecoveryScheduled(
                    "failed orientation wake scheduled transport recovery"
                )
        raise RuntimeError(
            "wake prompt paste/Enter was not confirmed by an exact "
            "transcript receipt after bounded Enter retries"
        )

    def _refuse_api_turn(self, turn: _QueuedTurn) -> None:
        self._resolve_submission_receipt(turn, False)
        if turn.scheduler_delivery is not None and not turn.scheduler_delivery.done():
            turn.scheduler_delivery.set_result(False)
        if turn.completion_event is not None:
            turn.completion_event.set()
        self._turn_done.set()

    def _drop_stale_context_nudge(self, turn: _QueuedTurn) -> bool:
        """Discard an internal measurement whose delivery condition no longer holds."""
        if not turn.internal or turn.reason not in {
            "context_autorestart_nudge", "context_nudge_soft",
        }:
            return False
        now_pct = self.get_context_info()["percentage"]
        threshold_pct = (
            self._effective_restart_threshold_pct()
            if turn.reason == "context_autorestart_nudge"
            else self._soft_nudge_threshold_pct()
        )
        if now_pct >= threshold_pct:
            return False
        if turn.completion_event is not None:
            turn.completion_event.set()
        _log(
            f"tmux[{self.agent_name}]: dropped stale context nudge "
            f"(reason={turn.reason}, now_pct={now_pct}, threshold_pct={threshold_pct})"
        )
        return True

    async def _deliver_turn(self, turn: _QueuedTurn) -> bool | None:
        """Push one turn through to the tmux pane; return False for a stale nudge.

        PR8b: the response side is handled asynchronously by the
        transcript tailer (set up in ``_spawn_tmux_repl``). This method
        handles the inbound half — push the prompt and, on successful
        paste, **append** the routing metadata to ``_inflight_metas``
        so the tailer's ``_handle_turn_complete`` can pop it (FIFO)
        when this turn's ``stop_hook_summary`` lands.

        **#560 — concurrent dispatch.** The pre-#560 design wrote a
        single ``_inflight_meta`` dict here and waited (in the worker)
        for ``_turn_done`` to fire before dispatching the next turn.
        That gate is what made mid-turn steering impossible — a second
        send() while a turn was running sat invisibly in
        ``_message_queue`` until the first turn fully resolved. The
        deque replaces the single-cell shared mutable; the worker no
        longer waits between dispatches; each entry carries its own
        routing dict so #496 Case 1 (clobber → wrong-chat routing) is
        impossible by construction.

        Pulse-v2 port (task #92): the context-lock check still raises a
        typed transient exception the worker catches in its retry loop
        (Murzik #522 round-1). Because the worker pops the turn from
        ``_message_queue`` BEFORE calling ``_deliver_turn``, a bare
        exception would silently drop the message; the worker keeps
        the turn in ``_inflight_turn`` and re-pastes on the next
        iteration. The deferral path does NOT append to
        ``_inflight_metas`` (no paste happened, no stop hook will
        fire).

        **Context-lock check.** If the daemon-level context manager has
        touched ``data/transport-locks/<agent>.lock``, it's mid-rewrite
        of files this REPL depends on — paste would land on an
        inconsistent state. Raise ``_ContextLockDeferral`` so the worker
        preserves the inflight turn, sleeps, and retries when the lock
        is released.

        Splash-state paste handling lives in ``_TmuxControl.paste_text``
        (bracketed-paste + delayed-Enter, commit 0864f4e / issue #514).
        For non-wake turns Claude Code's splash dismisses on input
        focus, so pasting into the splash works correctly. The
        wake-prompt case is more fragile because the bracketed-paste
        + 300ms-Enter sequence can complete while CC is still in
        MCP-bootstrap (the Enter is consumed by transition state and
        the typed prompt sits in the input area unsubmitted). Issue
        #570 added a per-turn readiness gate scoped to wake_* internal
        prompts; see the ``_session_ready_event`` await below.

        **Paste-failure unblock (Murzik review point #2):** if
        ``paste_text`` reports !ok we do NOT append to
        ``_inflight_metas`` (no stop hook will fire), and we DO set
        the turn's ``completion_event`` so a ``wait_for_completion=True``
        caller (e.g. pre-sleep save) doesn't hang forever.

        **#570 wake-prompt readiness gate (Murzik #571 review).** The
        gate lives HERE at delivery time, not at enqueue time, to
        preserve queue-order FIFO across the bootstrap window. While
        the worker blocks on the gate the wake turn sits at the
        ``_message_queue`` HEAD; any external ``send()`` calls during
        the wait enqueue BEHIND the wake turn and run AFTER it.
        Gating at enqueue time would let those external messages jump
        the wake prompt (broker calls ``send`` the moment ``state ==
        CONNECTED``, which fires before this wait would have ended).
        """
        if self._drop_stale_context_nudge(turn):
            return False
        if not await wait_for_api(self._config, "tmux-turn"):
            self._refuse_api_turn(turn)
            return

        # #931: scheduled prompts are not steering messages. Mid-turn pastes
        # can vanish after a successful tmux command, so wait for the pane's
        # prior FIFO turn to complete before injecting this one. Do this before
        # the context-lock check so a lock created during a long idle wait is
        # still observed immediately before delivery.
        await self._wait_for_scheduler_delivery_slot(turn)

        # Pulse-v2 safety primitive: context-lock check. Cheap fs stat;
        # do this before mutating any delivery state. The lock
        # being held is transient — Murzik #522 round-1: raise a typed
        # ``_ContextLockDeferral`` so the worker knows to PRESERVE the
        # inflight turn, sleep, and retry on the next iteration. Bare
        # ``RuntimeError`` here was being eaten by the worker's catch-
        # all + ``get()``-before-deliver pattern, silently dropping the
        # message.
        if self._context_lock_path().exists():
            raise _ContextLockDeferral(
                f"context lock present at {self._context_lock_path()} — "
                f"deferring paste; worker will retry on next iteration"
            )

        # Issue #570 — wake-prompt readiness gate. Wake_* internal
        # prompts must not paste until SessionStart confirms claude
        # is past splash + MCP-bootstrap and the input area is live
        # (otherwise the bracketed-paste + 300ms-Enter race loses the
        # Enter to transition state and the wake turn never fires).
        # Scope: only internal turns whose reason starts with "wake_"
        # — external turns and non-wake internal turns (e.g.
        # ``idle_sleep_presave``) are sent into already-live sessions
        # and skip the gate. Fallback on timeout: proceed with the
        # paste anyway (degrades to pre-#570 race rather than hanging
        # the session). The worker is single-threaded; blocking here
        # blocks the worker, which keeps the wake turn at the queue
        # head and preserves FIFO for any external messages enqueued
        # during the gate wait (Murzik #571 review).
        #
        # Observability: every wake_* turn emits one ``wake_gate``
        # activity event with subtype ``instant`` | ``opened`` |
        # ``timeout`` and metadata ``{reason, latency_ms}``. This is
        # the source for the gate-latency histogram + timeout counter
        # we need to validate the #570 fix in production and decide
        # whether the substrate stays tmux long-term. Sub-100ms log
        # suppression is preserved (operator noise) but analytics
        # records the full distribution.
        is_wake_turn = turn.internal and turn.reason.startswith("wake_")
        if is_wake_turn:
            if self._session_ready_event.is_set():
                gate_subtype = "instant"
                gate_latency_ms = 0
            else:
                _gate_start = time.monotonic()
                try:
                    await asyncio.wait_for(
                        self._session_ready_event.wait(),
                        timeout=_SESSION_READY_GATE_TIMEOUT_SEC,
                    )
                    gate_latency_ms = int((time.monotonic() - _gate_start) * 1000)
                    gate_subtype = "opened"
                    # Only log when the wait was noticeable — sub-100ms
                    # waits are uninteresting (covers the case where the
                    # hook arrived before the worker popped the turn).
                    # Above that, the duration is the diagnostic that the
                    # fix is doing work.
                    if gate_latency_ms > 100:
                        _log(
                            f"tmux[{self.agent_name}]: wake-prompt readiness "
                            f"gate opened after {gate_latency_ms}ms "
                            f"(reason={turn.reason})"
                        )
                except asyncio.TimeoutError:
                    gate_latency_ms = int(_SESSION_READY_GATE_TIMEOUT_SEC * 1000)
                    gate_subtype = "timeout"
                    _log(
                        f"tmux[{self.agent_name}]: wake-prompt readiness "
                        f"gate still pending after "
                        f"{_SESSION_READY_GATE_TIMEOUT_SEC}s — proceeding "
                        f"with paste; exact transcript receipt remains the "
                        f"delivery verdict (reason={turn.reason})"
                    )

            if self._analytics_store:
                try:
                    self._analytics_store.log_activity(
                        session_id=self.id,
                        agent_name=self.agent_name,
                        event_type="wake_gate",
                        subtype=gate_subtype,
                        metadata={
                            "reason": turn.reason,
                            "latency_ms": gate_latency_ms,
                        },
                    )
                except Exception as e:  # pragma: no cover — defensive
                    _log(
                        f"tmux[{self.agent_name}]: analytics wake_gate "
                        f"emit failed ({gate_subtype}, {gate_latency_ms}ms): {e}"
                    )

        # #953 pre-prompt hygiene: the live loss immediately followed this
        # slash command. A wake runs first at boot-time xhigh plus the directive
        # fallback, then applies native ultracode at its verified idle boundary.
        if self._native_ultracode_pending and is_wake_turn:
            self._native_ultracode_pending = False
            self._pending_live_effort = "ultracode"
            _log(
                f"tmux[{self.agent_name}]: native /effort ultracode "
                f"deferred until wake turn completes (pre-prompt hygiene)"
            )

        # #151 native ultracode activation. On a NON-WAKE first turn after a
        # fresh cold-start, type the interactive command before the prompt.
        # Wakes consumed the flag above and deliberately skip this block.
        if self._native_ultracode_pending:
            self._native_ultracode_pending = False
            # Raw keystrokes typed during the splash/MCP-boot phase get eaten,
            # so ensure the input area is live first. Timeout → attempt the send
            # anyway; the directive fallback still carries the tier.
            if not self._session_ready_event.is_set():
                try:
                    await asyncio.wait_for(
                        self._session_ready_event.wait(),
                        timeout=_SESSION_READY_GATE_TIMEOUT_SEC,
                    )
                except asyncio.TimeoutError:
                    _log(
                        f"tmux[{self.agent_name}]: native /effort ultracode — "
                        f"readiness gate timeout; sending anyway"
                    )
            try:
                eff_res = await self._tmux.send_keys(
                    "/effort ultracode", enter=True
                )
                if eff_res.ok:
                    # Settle so the slash command is processed before the
                    # prompt's bracketed-paste lands in the same pane.
                    await asyncio.sleep(_NATIVE_ULTRACODE_SETTLE_SEC)
                    _log(
                        f"tmux[{self.agent_name}]: native /effort ultracode "
                        f"activated (pre-prompt)"
                    )
                else:
                    _log(
                        f"tmux[{self.agent_name}]: native /effort ultracode "
                        f"send failed (rc={eff_res.returncode}, "
                        f"stderr={(eff_res.stderr or '').strip()!r}); "
                        f"ULTRACODE_DIRECTIVE fallback remains in effect"
                    )
            except Exception as e:  # pragma: no cover — defensive
                _log(
                    f"tmux[{self.agent_name}]: native /effort ultracode raised "
                    f"({e}); continuing with prompt + directive fallback"
                )

        # Use paste_text (bracketed paste + delayed Enter) instead of raw
        # send-keys (issue #514, Misha/Pulse v2 pattern). The delayed
        # Enter gives claude's cold-start splash UI time to dismiss
        # before the submit Enter arrives, so the first prompt of a
        # fresh session doesn't get wedged in claude's input buffer.
        # Wake-prompt timing is additionally protected by the readiness
        # gate above (#570 / Murzik #571 review).
        # Held under the REPL-control lock so a live /effort or /model
        # apply (which sends, settles, and may confirm a dialog) can't
        # interleave with this paste — two send paths into one pane.
        while True:
            async with self._repl_control_lock:
                if self._drop_stale_context_nudge(turn):
                    return False
                # A scheduler-side cancel can land while this task awaits the
                # REPL lock; pasting after that point would execute a turn
                # whose wake was already re-persisted as undelivered — the
                # replay then duplicates the execution. Last-instant check
                # under the lock: past ``pane_delivery_started = True`` the
                # scheduler's inflight probe takes over and blocks the cancel
                # instead.
                if (
                    turn.scheduler_serialized
                    and self._scheduler_receipt_terminal(turn)
                ):
                    raise _SchedulerDeliveryCancelled
                # An ordinary send can win the REPL lock after the scheduler's
                # outer idle wait. Recheck under the shared lock so a scheduler
                # paste never races behind newly queued steering input.
                if (
                    turn.scheduler_serialized
                    and self._scheduler_pane_busy(turn)
                ):
                    retry_scheduler_gate = True
                else:
                    retry_scheduler_gate = False
                    pending = turn.scheduler_redelivery_paste
                    if pending is not None:
                        consumed = self._phantom_consumption_verdicts([pending.entry])[0]
                        if consumed is not False:
                            reason = "probe_unavailable"
                            if consumed is True:
                                self._mark_transport_accepted(
                                    turn, evidence="redelivery_recheck",
                                )
                                reason = "consumed_before_redelivery"
                            else:
                                # The under-lock terminal check fenced this receipt.
                                turn.scheduler_delivery.set_result(False)
                            now = time.time()
                            _log(
                                f"tmux[{self.agent_name}]: SCHEDULER_PASTE_SETTLED "
                                f"outcome={'accepted' if consumed is True else 'undelivered'} "
                                f"reason={reason} paste_age_s={now - pending.entry.dispatched_at:.1f} "
                                f"pop_age_s={now - pending.popped_at:.1f} owner=owner-less "
                                f"replay_count={turn.replay_count}"
                            )
                            raise _SchedulerDeliveryCancelled
                    if not api_allows_submission(self._config, "tmux-turn"):
                        self._refuse_api_turn(turn)
                        return
                    # A dropped nudge never started a turn. Clear the legacy
                    # dispatch event only once the locked paste can proceed.
                    self._turn_done.clear()
                    deferred = isinstance(turn.prompt, DeferredPrompt)
                    turn.prompt = render_prompt(turn.prompt)
                    transcript_ticket = (
                        self._capture_transcript_occurrence_ticket()
                    )
                    (
                        turn.transcript_path_at_paste,
                        turn.transcript_file_identity_at_paste,
                        turn.transcript_offset_at_paste,
                    ) = transcript_ticket
                    turn.transcript_anchor_start_at_paste = (
                        transcript_ticket.anchor_start
                    )
                    turn.transcript_anchor_at_paste = transcript_ticket.anchor
                    turn.transcript_ticket_captured_at_ns = (
                        transcript_ticket.captured_at_ns
                    )
                    owner = getattr(turn.scheduler_accept, "__self__", None)
                    mark_pasted = getattr(owner, "mark_pasted", None)
                    if callable(mark_pasted):
                        if not mark_pasted(self._scheduler_paste_session_id, turn.prompt):
                            raise RuntimeError("scheduler paste marker refused exact fire")
                        turn.transcript_session_id_at_paste = self._bound_transcript_session_id
                        turn.scheduler_marked_at = time.time()
                    turn.scheduler_redelivery_paste = None
                    turn.pane_delivery_started = True
                    result = await self._tmux.paste_text(
                        turn.prompt, enter=True
                    )
                    if not result.ok and callable(mark_pasted) and result.paste_not_sent:
                        # Before the waiter or disconnect can see this failure,
                        # restore replay eligibility for this attempt alone.
                        release = getattr(owner, "release_unsent_paste", None)
                        try:
                            if callable(release) and release():
                                turn.scheduler_marked_at = None
                                turn.pane_delivery_started = False
                                _log(f"tmux[{self.agent_name}]: SCHEDULER_UNSENT_PASTE_RELEASED")
                        except Exception as exc:
                            _log(
                                f"tmux[{self.agent_name}]: SCHEDULER_PASTE_RELEASE_FAILED "
                                f"error={type(exc).__name__}"
                            )
            if not retry_scheduler_gate:
                break
            await self._wait_for_scheduler_delivery_slot(turn)
        if not result.ok:
            # Send failed — no response will arrive. Re-arm turn_done
            # (back-compat) and unblock any wait_for_completion caller
            # for THIS turn so they don't hang forever — Murzik review
            # point #2.
            self._turn_done.set()
            if turn.completion_event is not None and not turn.completion_event.is_set():
                turn.completion_event.set()
            if (
                turn.scheduler_delivery is not None
                and not turn.scheduler_delivery.done()
            ):
                turn.scheduler_delivery.set_result(False)
            self._resolve_submission_receipt(turn, False)
            # Task #90: detect dead-pane (tmux session killed externally,
            # tmux server crashed, etc.). Without this, the worker would
            # loop forever pasting into a non-existent pane. Schedule
            # disconnect (NOT force_restart — that's gated by the
            # restart_guard from #517 and may block once we've had a
            # completed turn). The disconnect drives CONNECTED → DEAD
            # via the default-disconnect path; the next inbound
            # send_to_agent triggers the normal auto-wake cold-start
            # path (validated in production by #517/#518/#519).
            dead_runtime = _is_dead_runtime_stderr(result.stderr or "")
            kill_tmux = dead_runtime
            if dead_runtime:
                _log(
                    f"tmux[{self.agent_name}]: pane/container vanished "
                    f"(stderr={result.stderr.strip()!r}); scheduling disconnect"
                )
            else:
                verify_absence = getattr(self._tmux, "_session_absence_is_verified", None)
                if verify_absence is not None:
                    try:
                        dead_runtime = (await verify_absence(result)) is True
                    except Exception as exc:
                        _log(f"tmux[{self.agent_name}]: absence probe failed: {exc}")
                if dead_runtime:
                    # Endpoint absence is an observation, not authority to kill a replacement.
                    try:
                        dead_runtime = (await self._tmux.has_session()) is False
                    except Exception as exc:
                        dead_runtime = False
                        _log(f"tmux[{self.agent_name}]: absence re-probe failed: {exc}")
                if dead_runtime:
                    _log(
                        f"tmux[{self.agent_name}]: server/session verified absent; "
                        "scheduling disconnect"
                    )
            if dead_runtime:
                # create_task — must not await disconnect from inside
                # the worker; disconnect cancels the worker task and
                # awaits its completion, which would deadlock here.
                disconnect = self.disconnect() if kill_tmux else self.disconnect(kill_tmux=False)
                asyncio.create_task(disconnect)
            raise (_DeadRuntimeError if dead_runtime else RuntimeError)(
                f"tmux paste-buffer / send-keys failed: rc={result.returncode} "
                f"stderr={result.stderr.strip()!r}"
            )

        if deferred and turn.internal:
            await self._emit_internal_prompt_marker(
                turn.prompt, turn.reason, turn.completion_event is not None,
            )
        await self._finish_submitted_turn(turn)

    def _fire_on_delivered(self, turn: _QueuedTurn) -> None:
        """Fire a turn's post-delivery callback at most once."""
        callback = turn.on_delivered
        turn.on_delivered = None
        if callback is None:
            return
        try:
            callback()
        except Exception as exc:
            _log(
                f"tmux[{self.agent_name}]: on_delivered callback "
                f"failed (reason={turn.reason}): {exc}"
            )

    def _finish_turn_delivery(
        self,
        turn: _QueuedTurn,
        *,
        fire_on_delivered: bool = True,
    ) -> None:
        """Post-paste bookkeeping for a turn that reached the pane.

        Factored out of ``_deliver_turn`` so the worker's timeout-retry
        path can mark a turn delivered when the capture-pane guard
        (``_timed_out_turn_landed``) shows a timed-out paste actually
        landed -- without re-pasting it.
        """
        # #591 originally fired this callback after paste success. #953 raises
        # the wake contract: verified wake turns defer it until an exact
        # transcript receipt proves the turn started. Other turns preserve the
        # established paste-success behavior.
        if fire_on_delivered:
            self._fire_on_delivered(turn)
        if turn.pane_delivery_recorded:
            return

        # Paste succeeded — append routing metadata to the deque so
        # ``_handle_turn_complete`` can popleft it when this turn's
        # stop_hook_summary lands. Internal turns get an empty meta
        # dict (no external recipient).
        if turn.internal:
            meta_dict: dict = {}
        else:
            meta_dict = {
                "platform": turn.platform,
                "chat_id": turn.chat_id,
                "message_id": turn.message_id,
            }
        # #592: capture paste-time baselines so the watchdog can detect post-paste
        # REPL activity even when the Stop hook's live_status update is stale.
        # ``_paste_succeeded_at`` (daemon clock) is the authoritative floor; the
        # transcript mtime is sampled too but can lag the paste (see _InflightMeta),
        # so the verdict uses max(...). Errors are swallowed — the daemon-clock
        # stamp alone is a safe baseline.
        _paste_succeeded_at = time.time()
        _tailer_ref = self._tailer
        _tpath = getattr(_tailer_ref, "transcript_path", None) if _tailer_ref else None
        _tmtime_at_paste: float | None = None
        if _tpath:
            try:
                _tmtime_at_paste = Path(_tpath).stat().st_mtime
            except OSError:
                pass
        was_empty = not self._inflight_metas
        turn.pane_delivery_recorded = True
        self._inflight_metas.append(_InflightMeta(
            meta=meta_dict,
            completion_event=turn.completion_event,
            internal=turn.internal,
            dispatched_at=time.time(),
            turn=turn,
            transcript_mtime_at_paste=_tmtime_at_paste,
            paste_succeeded_at=_paste_succeeded_at,
            transcript_path_at_paste=turn.transcript_path_at_paste,
            transcript_file_identity_at_paste=(
                turn.transcript_file_identity_at_paste
            ),
            transcript_offset_at_paste=turn.transcript_offset_at_paste,
            transcript_anchor_start_at_paste=(
                turn.transcript_anchor_start_at_paste
            ),
            transcript_anchor_at_paste=turn.transcript_anchor_at_paste,
            transcript_ticket_captured_at_ns=(
                turn.transcript_ticket_captured_at_ns
            ),
            transcript_owned_predicate=self._transcript_predicate(),
            fresh_context_epoch=self._fresh_context_respawn_epoch,
        ))
        self._trace_scheduler_turn(turn, "paste", at=_paste_succeeded_at,
                                   transport_kind=self._trace_transport_kind,
                                   pointer={
                                       "path": turn.transcript_path_at_paste or _tpath or "",
                                       "offset": turn.transcript_offset_at_paste,
                                       "identity": turn.transcript_file_identity_at_paste,
                                   })
        # Watchdog head-clock. If this entry just became the head (deque
        # was empty before append), start its timeout window NOW. If
        # other entries are ahead, the head's clock was set when IT
        # became the head — leave it alone (Murzik review point #1).
        if was_empty:
            self._head_started_at = time.time()

        # Hint to the tailer that a turn is in flight — switches to the
        # active-poll cadence (200ms vs 2s) for low-latency response
        # capture. Stop hook will short-circuit this further by wake()ing
        # the tailer the moment the turn completes.
        if self._tailer is not None:
            self._tailer.mark_active()

    async def force_restart(self, *, bypass_guard: bool = False) -> bool:
        return await self._run_force_restart(
            lambda: self._force_restart(bypass_guard=bypass_guard),
        )

    async def _force_restart(self, *, bypass_guard: bool = False) -> bool:
        """Tear down the tmux session and start a fresh one.

        Drives ``CONNECTED → RECONNECTING → CONNECTED|DEAD``. Returns True
        on success, False if blocked by the restart guard.

        **``bypass_guard``** (Murzik review on commit 3 of PR #561).
        The persistence guard exists to prevent restarts that would
        drop completed-but-unsaved agent state mid-conversation. The
        inflight watchdog calls this with ``bypass_guard=True``
        because by the time the watchdog fires, the REPL is already
        wedged — its head turn timed out, the conversation state is
        already corrupted from the agent's POV. Leaving the session
        "intact" doesn't preserve anything useful; it only strands
        the replay queue with no worker to consume it (the watchdog
        had to cancel the old worker to prevent the race window
        Murzik flagged on commit 2).
        """
        self._preflight_transport_replacement()
        if (
            not bypass_guard
            and self._has_completed_turn
            and self._config.restart_guard
        ):
            try:
                guard = self._config.restart_guard(self)
            except Exception:
                guard = {}
            if guard and not guard.get("restart_safe", False):
                _log(f"tmux[{self.agent_name}]: restart blocked")
                return False

        _log(f"tmux[{self.agent_name}]: force_restart")

        # Pre-assert RECONNECTING so observers (broker, watchdog) see the
        # intent before disconnect's CONNECTED → DEAD fallback fires.
        # Matches the StreamingSession.force_restart choreography from
        # PR3 / Murzik's #491 review.
        result = await self._state_machine.request_transition(
            SessionState.RECONNECTING,
            Trigger.USER_AGENT,
            reason="force_restart",
        )
        token = result.owner_token
        if token is None:
            # Couldn't grab ownership; another transition is in flight.
            # Best-effort: log and return False.
            _log(
                f"tmux[{self.agent_name}]: force_restart couldn't grab "
                f"RECONNECTING ownership ({result.rejection_reason!r})"
            )
            return False

        transition_open = True
        try:
            self._check_force_restart_authority()
            await self.disconnect()
            self._check_force_restart_authority()

            # disconnect's default → DEAD path triggers ONLY from CONNECTED;
            # we pre-set RECONNECTING above so it stays put. Now spawn fresh.
            await self._spawn_tmux_repl()
            self._wake_context_delivery.new_process()
            self._check_force_restart_authority()
            await self._state_machine.transition_complete(
                token,
                SessionState.CONNECTED,
                trigger=Trigger.INTERNAL,
            )
            transition_open = False
            self._check_force_restart_authority()
            # Re-prime the agent with an orientation wake prompt BEFORE the
            # worker can start draining. Without this, force_restart
            # respawned the REPL but — unlike connect() — left the agent on
            # a blank session with no saved-state context ("comes back idle
            # / no anything").
            #
            # Ordering is load-bearing (Murzik #589 review): the inflight
            # watchdog requeues replay/backlog at the FRONT of
            # _message_queue *before* scheduling this restart, so the wake
            # prompt must (a) be front-enqueued ahead of that backlog and
            # (b) land before the worker starts — otherwise the resumed
            # REPL could process a user turn before ever seeing
            # orientation. We enqueue at the head here, then start the
            # worker, guaranteeing wake leads.
            #
            # Reason derives from the launch signals _build_claude_cmd just
            # recorded: a normal watchdog restart has a prior transcript
            # (now that _project_dir is fixed) → RESUME ("pick up where you
            # left off"); a forced-fresh respawn → CONTEXT_RESTART; a
            # genuinely transcript-less respawn → NEW_SESSION.
            if self._last_launch_forced_fresh:
                wake_reason = WakeReason.CONTEXT_RESTART
            elif self._last_launch_had_prior_transcript:
                wake_reason = WakeReason.RESUME
            else:
                wake_reason = WakeReason.NEW_SESSION
            await self._enqueue_wake_prompt(wake_reason, front=True)

            self._check_force_restart_authority()
            if not self._worker_task or self._worker_task.done():
                self._worker_task = asyncio.create_task(self._message_worker())
            # Respawn the watchdog too (#560). disconnect() above
            # cancelled it; without this, force_restart-then-stuck-turn
            # wouldn't be caught.
            if not self._watchdog_task or self._watchdog_task.done():
                self._watchdog_task = asyncio.create_task(self._inflight_watchdog())
            _log(
                f"tmux[{self.agent_name}]: force_restart complete "
                f"(wake_reason={wake_reason.value})"
            )
            return True
        except asyncio.CancelledError:
            # The transition owner must close its StateMachine lease even when
            # an independent disconnect cancels this restart before spawn.  A
            # fresh-context latch belongs to this abandoned recovery attempt;
            # never leak it into a later unrelated lifecycle.
            self._config.force_fresh_context_once = False
            _log(f"tmux[{self.agent_name}]: force_restart cancelled")
            raise
        except Exception as e:
            _log(f"tmux[{self.agent_name}]: force_restart spawn failed: {e}")
            return False
        finally:
            # Every owner exit before CONNECTED completion closes the lease.
            # This covers exceptions and BaseException cancellation alike, so
            # subscribers cannot remain stranded behind RECONNECTING.
            if transition_open:
                try:
                    await self._state_machine.transition_complete(
                        token,
                        SessionState.DEAD,
                        trigger=Trigger.INTERNAL,
                    )
                except Exception as cleanup_exc:
                    _log(
                        f"tmux[{self.agent_name}]: force_restart transition "
                        f"cleanup failed: {cleanup_exc}"
                    )

    async def idle_sleep(self) -> bool:
        """Disconnect but keep the tmux session name pinned for cheap
        warm-wake on next inbound message.

        Drives ``CONNECTED → IDLE_SLEEPING`` via USER_AGENT.

        **Pre-sleep save instruction** (PR for #543 idle-sleep parity).
        Before the state transition + disconnect, send the agent the
        same save-state instruction SDK sends in its
        ``idle_sleep()``: "use reflect() / note your task so you can
        resume." Delivery is via ``_enqueue_internal_prompt`` with
        ``wait_for_completion=True`` — caller must NOT proceed to
        disconnect until the agent has had a chance to honor the
        instruction. Without that wait flag, tmux would paste the
        instruction and kill the pane before the agent could call
        reflect/save_my_context (the footgun Murzik flagged when
        reviewing the internal-prompt API).

        ``timeout_sec=120`` matches the conservative ceiling for a
        single save turn — long enough for a typical reflect()/
        save_my_context() roundtrip, tight enough that a wedged REPL
        doesn't strand the session indefinitely in CONNECTED while
        the operator/scheduler is trying to drive it to sleep.

        Exceptions from the pre-sleep enqueue are logged + swallowed
        (mirrors SDK's behavior) — a misbehaving REPL must not block
        idle-sleep semantics. The session still transitions to
        IDLE_SLEEPING + disconnects in that path; only the save-state
        side-effect is lost.
        """
        if self.state != SessionState.CONNECTED:
            return False

        _log(f"tmux[{self.agent_name}]: idle_sleep")

        # Pre-sleep save instruction. MUST run while still CONNECTED
        # (``_enqueue_internal_prompt`` gates on state) and BEFORE the
        # state-machine transition + disconnect below. The
        # ``wait_for_completion=True`` semantic blocks here until the
        # agent's turn ends so we don't disconnect mid-reflect.
        try:
            await self._enqueue_internal_prompt(
                build_idle_sleep_prompt(),
                reason="idle_sleep_presave",
                wait_for_completion=True,
                timeout_sec=120.0,
            )
            _log(f"tmux[{self.agent_name}]: idle_sleep_presave completed")
        except asyncio.TimeoutError:
            _log(
                f"tmux[{self.agent_name}]: idle_sleep_presave timed out after "
                f"120s — proceeding to disconnect anyway"
            )
        except Exception as e:
            _log(
                f"tmux[{self.agent_name}]: idle_sleep_presave failed: {e} — "
                f"proceeding to disconnect anyway"
            )

        # Pre-set IDLE_SLEEPING so disconnect's CONNECTED → DEAD fallback
        # doesn't fire (matches StreamingSession's choreography).
        result = await self._state_machine.request_transition(
            SessionState.IDLE_SLEEPING,
            Trigger.USER_AGENT,
            reason="idle_sleep",
        )
        token = result.owner_token
        if token is None:
            _log(
                f"tmux[{self.agent_name}]: idle_sleep couldn't grab IDLE_SLEEPING "
                f"ownership ({result.rejection_reason!r})"
            )
            return False

        await self.disconnect()

        await self._state_machine.transition_complete(
            token,
            SessionState.IDLE_SLEEPING,
            trigger=Trigger.USER_AGENT,
        )
        self._stats["auto_restarts"] += 1
        _log(f"tmux[{self.agent_name}]: idle_sleep complete")
        return True

    async def attempt_reconnect(self, *, trigger: Trigger = Trigger.BROKER) -> None:
        if not self._recovery_ownership_enabled():
            await self._reconnect_attempts(trigger=trigger)
            return
        if await self._join_internal_restart():
            return
        self._check_recovery_owner()
        task = getattr(self, "_reconnect_task", None)
        if task is None or task.done():
            task = asyncio.create_task(self._reconnect_attempts(trigger=trigger))
            self._reconnect_task = self._owned_reconnect_task = task
        try:
            await task
        finally:
            if self._reconnect_task is task and task.done():
                self._reconnect_task = None

    async def _reconnect_attempts(self, *, trigger: Trigger = Trigger.BROKER) -> None:
        """Best-effort reconnect after a transient transport failure.

        Drives the warm-reconnect loop with bounded backoff. Matches the
        StreamingSession contract so api._heartbeat_resurrect treats both
        runtimes uniformly.

        Murzik's PR #495 round-1 finding 2: the matrix requires different
        triggers per source state for the ``→ RECONNECTING`` edge —

        - CONNECTED → RECONNECTING: USER_AGENT / WATCHDOG / API_ADMIN / INTERNAL
        - IDLE_SLEEPING → RECONNECTING: BROKER / WATCHDOG / SCHEDULER / API_ADMIN
        - DEAD → RECONNECTING: BROKER / WATCHDOG / SCHEDULER / API_ADMIN

        The pre-fix unconditional ``INTERNAL`` would silently reject when
        called from DEAD or IDLE_SLEEPING — exactly the resurrection paths
        that need to work for ``api._heartbeat_resurrect`` to revive a
        watchdog-killed agent. The trigger parameter lets the caller declare
        their identity; default ``BROKER`` matches the most common caller
        (broker auto-wake on inbound).

        Args:
            trigger: Actor identity for the ``→ RECONNECTING`` edge. Pick
                the one that matches the matrix cell for the current source
                state. Default ``BROKER`` covers auto-wake on inbound;
                pass ``WATCHDOG`` from the watchdog resurrection callback,
                ``SCHEDULER`` from cron-driven resurrect, ``API_ADMIN`` from
                explicit operator action.
        """
        self._preflight_transport_replacement()
        # Drive into RECONNECTING. If we're already there (e.g. force_restart
        # is mid-flight), let that owner finish.
        if self.state == SessionState.RECONNECTING:
            _log(
                f"tmux[{self.agent_name}]: attempt_reconnect entered while "
                f"already RECONNECTING — bailing (another path owns this transition)"
            )
            return

        # Pick a matrix-legal trigger for the current source state. INTERNAL
        # only works from CONNECTED; warm sources (IDLE_SLEEPING/DEAD) need
        # an external actor identity.
        result = await self._state_machine.request_transition(
            SessionState.RECONNECTING,
            trigger,
            reason=f"attempt_reconnect_from_{self.state.value}",
        )
        token = result.owner_token
        if token is None:
            # Could be a concurrent transition or matrix rejection. Subscribe
            # if there's a handle; surface DEAD if we landed there.
            if result.in_flight_handle is not None:
                final = await result.in_flight_handle.wait()
                if final == SessionState.CONNECTED:
                    return
                _log(
                    f"tmux[{self.agent_name}]: attempt_reconnect in-flight "
                    f"resolved to {final.value}"
                )
                return
            _log(
                f"tmux[{self.agent_name}]: attempt_reconnect rejected "
                f"({result.rejection_reason!r})"
            )
            return

        try:
            try:
                await self.disconnect()
            except Exception as e:
                _log(f"tmux[{self.agent_name}]: pre-reconnect disconnect raised: {e}")

            last_error: Exception | None = None
            for attempt_idx, delay in enumerate(_RECONNECT_BACKOFF, start=1):
                self._stats["reconnects"] += 1
                _log(
                    f"tmux[{self.agent_name}]: reconnect attempt {attempt_idx}/"
                    f"{len(_RECONNECT_BACKOFF)} after {delay}s backoff"
                )
                await asyncio.sleep(delay)
                self._check_recovery_owner()
                try:
                    await self._spawn_tmux_repl()
                    self._wake_context_delivery.new_process()
                    await self._state_machine.transition_complete(
                        token,
                        SessionState.CONNECTED,
                        trigger=Trigger.INTERNAL,
                    )
                    # Re-prime with an orientation wake prompt BEFORE the
                    # worker starts draining, mirroring force_restart (#589).
                    # Without this a heartbeat-resurrected agent comes back
                    # on a session with no saved-state / current-time /
                    # channel orientation. Reason derivation matches
                    # force_restart's launch-signal mapping.
                    if self._last_launch_forced_fresh:
                        wake_reason = WakeReason.CONTEXT_RESTART
                    elif self._last_launch_had_prior_transcript:
                        wake_reason = WakeReason.RESUME
                    else:
                        wake_reason = WakeReason.NEW_SESSION
                    await self._enqueue_wake_prompt(wake_reason, front=True)
                    # Respawn the worker — disconnect() above cancelled it, so
                    # the queue would otherwise have no drainer on success.
                    if not self._worker_task or self._worker_task.done():
                        self._worker_task = asyncio.create_task(self._message_worker())
                    # Respawn the watchdog too (#560).
                    if not self._watchdog_task or self._watchdog_task.done():
                        self._watchdog_task = asyncio.create_task(self._inflight_watchdog())
                    _log(
                        f"tmux[{self.agent_name}]: reconnected successfully "
                        f"(wake_reason={wake_reason.value})"
                    )
                    return
                except Exception as e:
                    last_error = e
                    _log(
                        f"tmux[{self.agent_name}]: reconnect attempt {attempt_idx} "
                        f"failed: {e}"
                    )

            # Exhausted retry budget → DEAD.
            try:
                await self._state_machine.transition_complete(
                    token,
                    SessionState.DEAD,
                    trigger=Trigger.INTERNAL,
                )
            except Exception:
                pass
            _log(
                f"tmux[{self.agent_name}]: all {len(_RECONNECT_BACKOFF)} reconnect "
                f"attempts failed (last error: {last_error}); landed DEAD"
            )
        except BaseException:
            if self._recovery_ownership_enabled():
                pending = self._state_machine._in_flight
                if pending is not None and pending.owner_token is token:
                    await self._state_machine.transition_complete(
                        token, SessionState.DEAD, trigger=Trigger.INTERNAL,
                    )
            raise
