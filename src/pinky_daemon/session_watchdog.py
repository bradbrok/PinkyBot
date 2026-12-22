"""Session watchdog — detects and recovers stuck streaming sessions.

Periodically samples each streaming session's state and flags sessions
that appear stuck (no progress for an extended period while messages
queue up).  Two escalation tiers:

  1. **Warn** — notify the owner that agent X appears stuck.
  2. **Recover** — stop the session and reconnect automatically.

Global defaults can be overridden per-agent via ``watchdog_config`` on
the agent record.
"""
from __future__ import annotations

import asyncio
import logging
import math
import time
from contextlib import AsyncExitStack
from dataclasses import dataclass, field
from typing import Any, AsyncContextManager, Callable, Coroutine

from pinky_daemon.auth_relay import extract_oauth_url
from pinky_daemon.scheduler import _log as _safe_log
from pinky_daemon.transport_state import SessionState
from pinky_daemon.watchdog_log import log_watchdog_decision

_log = logging.getLogger("pinky.watchdog").info
_warn = logging.getLogger("pinky.watchdog").warning
_critical = logging.getLogger("pinky.watchdog").critical

# Lifecycle states a session passes THROUGH on its way to CONNECTED. If a
# session sits in one of these past a bound it's wedged (#109) — the normal
# progress logic can't see it (it bails on ``not connected``) and the
# per-session ``_inflight_watchdog`` is CONNECTED-only. CONNECTED is watched
# by the progress logic; IDLE_SLEEPING (intentional rest) and DEAD (its own
# resurrection path) are deliberately excluded.
#
# VISIBILITY CAVEAT: this watchdog only samples *registered* sessions
# (``broker._streaming``). Production registers a session only AFTER
# ``ss.connect()`` returns (``_start_streaming_session``), so a fresh
# cold-start wedged in BOOTING is not yet registered and is NOT observed
# here — that gap needs a separate start-task watchdog (follow-up #110).
# RECONNECTING (and any transition on an already-registered session) IS
# observable and is the failure class #109 actually recovers. BOOTING is
# kept in the set so the branch stays correct if/when such sessions become
# observable; the branch logic itself is state-agnostic.
_TRANSITION_STATES = frozenset(
    {SessionState.BOOTING.value, SessionState.RECONNECTING.value}
)

# ── Defaults ────────────────────────────────────────────────────────

DEFAULT_CHECK_INTERVAL = 60  # seconds between watchdog sweeps
DEFAULT_WARN_AFTER = 600  # 10 min — notify owner
DEFAULT_RECOVER_AFTER = 900  # 15 min — auto-recover
DEFAULT_MODE = "recover"  # "alert" = warn only, "recover" = warn + auto-fix
# Lifecycle transition-age bounds (#109) — for sessions stuck in
# BOOTING/RECONNECTING. Kept above the reconnect-retry worst case (~220s)
# so a legitimately slow transition isn't force-recovered mid-retry.
DEFAULT_TRANSITION_WARN_AFTER = 240  # 4 min stuck in a transition — notify
DEFAULT_TRANSITION_RECOVER_AFTER = 360  # 6 min — hard-recover
# MCP-bind recovery (#663). Recover an agent whose MCP transport is wedged for
# the current gateway generation — the CC #60949 failure class: a daemon restart
# tears down the :8890 gateway, the resumed CC client never re-inits its MCP
# transport (404 not handled), so every pinky tool dies until a force-fresh
# relaunch. Signal: a heartbeat-enabled agent that records NO successful MCP
# round-trip for the current gateway epoch within a generous deadline. Flag-gated
# per agent via WatchdogConfig.mcp_recover (default OFF — soak on one agent first).
DEFAULT_MCP_UNBOUND_FLOOR = 240  # min deadline regardless of heartbeat interval
DEFAULT_MCP_UNBOUND_HEARTBEAT_MULT = 3  # deadline >= this * heartbeat_interval
DEFAULT_MCP_RECOVER_MIN_INTERVAL = 120  # global min secs between any two MCP recoveries
# #663 phase-2: a launch-time mcp_probe directive unanswered for this long is a
# *corroborating* wedge signal. Generous (LLM may take a few turns to act on the
# first-action directive). Only enriches an already-decided passive recovery —
# never triggers legacy recovery or shortens its sustained-unbound deadline.
# Codex requires this missed probe AND zero epoch successes, then a second
# full window after a delivered notice before its one automatic retry.
DEFAULT_MCP_PROBE_DEADLINE = 120
MCP_ATTACH_FAILURE_PROTOCOL = (
    "If mcp_probe is unavailable or errors: do NOT call MCP endpoints by hand "
    "(curl/SSE/HTTP), never copy any token into a command; "
    "reply 'MCP attach failed' in one line and wait."
)
# checkable-via-history window (#663 / R2). An agent with heartbeat_interval==0
# (no scheduler-driven cadence) is still "checkable" if it emitted an
# AGENT-ORIGIN heartbeat within this window — i.e. it is an actively-heartbeating
# agent, so a sustained current-epoch unbound is a real wedge signal. Generous
# enough (>> the unbound deadline) that a freshly-orphaned low-cadence agent
# stays checkable through detection, but bounded so a long-quiet agent stops
# being a recovery target (and can't be falsely force-restarted).
DEFAULT_MCP_CHECKABLE_HEARTBEAT_MAX_AGE = 1800  # 30 min
# Failed owner pages retry at most once per normal sweep. The mismatch decision
# and critical log remain latched separately, so a transient destination outage
# cannot suppress delivery forever or spam the log (#902 review).
DEFAULT_TMUX_LIVENESS_NOTIFY_RETRY_AFTER = 60
# #902: after a dead-registered tmux mismatch alerts, require this much
# continuously observed health before re-arming.  A pane that flickers in and
# out across adjacent 60s sweeps therefore produces one page, while a genuinely
# new outage after a stable recovery still alerts.
DEFAULT_TMUX_LIVENESS_REARM_AFTER = 300  # 5 min continuously healthy
# #916: a login wall must persist across two samples separated by this interval.
# The normal watchdog sweep is 60s, but keeping the policy explicit makes faster
# test/canary intervals safe.
DEFAULT_LOGIN_WALL_DEBOUNCE_AFTER = 30
DEFAULT_LOGIN_WALL_NOTIFY_RETRY_AFTER = 60
LOGIN_WALL_SIGNATURES = (
    "Paste code here if prompted",
    "Select login method",
)


def pane_has_login_wall(pane_text: str) -> bool:
    """Return True when a joined tmux capture contains a stable login-wall cue."""
    folded = pane_text.casefold()
    return any(signature.casefold() in folded for signature in LOGIN_WALL_SIGNATURES)


def compute_mcp_checkable(
    *,
    agent_exists: bool,
    epoch: str,
    heartbeat_interval: int,
    latest_agent_heartbeat_ts: float | None,
    now: float,
    max_heartbeat_age: float = DEFAULT_MCP_CHECKABLE_HEARTBEAT_MAX_AGE,
) -> bool:
    """Decide whether an agent's MCP bind status is *checkable* (#663 / R2).

    "Checkable" means: this agent is one we expect to be making MCP round-trips,
    so a missing current-epoch bind is a genuine wedge signal — not just a quiet
    or heartbeat-disabled agent. True iff a gateway epoch is established AND
    EITHER:

      * ``heartbeat_interval > 0`` — the agent is configured to heartbeat on a
        cadence (the classic scheduler-monitored agent); or
      * the agent emitted an AGENT-ORIGIN heartbeat within ``max_heartbeat_age``
        — covers active agents that carry ``heartbeat_interval == 0`` (wake-driven
        sidekicks like barsik) yet heartbeat in practice. The timestamp MUST come
        from ``get_latest_agent_heartbeat`` (NOT ``get_latest_heartbeat``) so the
        scheduler's synthetic ``server_presence`` rows can't make a wedged agent
        look checkable-and-healthy — #663 Murzik Finding #2.

    A pure function (no I/O) so the policy is unit-testable in isolation; the API
    layer threads in the live ``agents``/ledger reads.
    """
    if not (agent_exists and epoch):
        return False
    if heartbeat_interval > 0:
        return True
    if (
        latest_agent_heartbeat_ts is not None
        and (now - latest_agent_heartbeat_ts) <= max_heartbeat_age
    ):
        return True
    return False


@dataclass
class WatchdogConfig:
    """Per-agent watchdog settings (merges onto global defaults)."""

    enabled: bool = True
    mode: str = DEFAULT_MODE  # "alert" | "recover"
    warn_after_seconds: int = DEFAULT_WARN_AFTER
    recover_after_seconds: int = DEFAULT_RECOVER_AFTER
    require_backlog: bool = True  # only flag if pending queue > 0
    min_pending: int = 1
    # Lifecycle transition-age thresholds (#109). A session stuck in
    # BOOTING/RECONNECTING is a different failure class from a connected-
    # but-stalled session, so it gets its own bounds. Defaults sit above the
    # designed reconnect-retry envelope (worst case ~220s across spawn
    # attempts) so the watchdog never races a legitimate-but-slow transition,
    # while still recovering far faster than the 10-15min progress bounds.
    transition_warn_after_seconds: int = DEFAULT_TRANSITION_WARN_AFTER
    transition_recover_after_seconds: int = DEFAULT_TRANSITION_RECOVER_AFTER
    # #663 — auto force-fresh recovery of an MCP-unbound session. Default OFF;
    # enable per agent (start with one) to soak before fleet-wide rollout.
    mcp_recover: bool = False

    @classmethod
    def from_raw(cls, raw: dict | None) -> "WatchdogConfig":
        """Merge a per-agent ``watchdog_config`` dict onto the defaults.

        Single source of truth for the merge so a caller can't silently drop
        newly-added fields by forgetting to thread them (this is exactly how
        the #109 transition thresholds were initially missed in the API
        layer). Unknown keys are ignored; missing keys fall back to defaults.
        """
        raw = raw or {}
        if not raw:
            return cls()
        return cls(
            enabled=raw.get("enabled", cls.enabled),
            mode=raw.get("mode", cls.mode),
            warn_after_seconds=raw.get("warn_after_seconds", cls.warn_after_seconds),
            recover_after_seconds=raw.get(
                "recover_after_seconds", cls.recover_after_seconds
            ),
            require_backlog=raw.get("require_backlog", cls.require_backlog),
            min_pending=raw.get("min_pending", cls.min_pending),
            transition_warn_after_seconds=raw.get(
                "transition_warn_after_seconds",
                cls.transition_warn_after_seconds,
            ),
            transition_recover_after_seconds=raw.get(
                "transition_recover_after_seconds",
                cls.transition_recover_after_seconds,
            ),
            mcp_recover=raw.get("mcp_recover", cls.mcp_recover),
        )


@dataclass
class _SessionSnapshot:
    """Point-in-time observation of a streaming session."""

    agent_name: str
    label: str
    connected: bool
    turns: int
    pending: int
    current_activity: str
    sample_time: float
    state: str = ""  # lifecycle state value (e.g. "booting"); "" if unknown
    # Wall-clock epoch the session entered ``state``, stamped at grant time by
    # the transport's StateMachine (#206). 0.0 when the transport doesn't
    # expose it — the watchdog then falls back to its own sampled timing.
    state_entered_at: float = 0.0
    # #230 — live in-flight carve-out signal (from the transport's
    # ``stats["inflight_active"]``). True iff the session has an in-flight turn
    # that is genuinely busy right now (foreground tool / main- or background-
    # transcript growth). The progress watchdog skips warn+recover while True so
    # a long Workflow isn't force-recovered mid-flight — WITHOUT resetting the
    # stale clock, so it acts immediately once liveness stops. False/empty for
    # transports that don't expose it (codex/streaming/legacy).
    inflight_turns: int = 0
    inflight_active: bool = False
    inflight_liveness_reason: str = ""
    inflight_liveness_age_s: float | None = None
    runtime: str = ""
    session: Any = field(default=None, repr=False, compare=False)


@dataclass
class _AgentState:
    """Tracked state for one agent across watchdog sweeps."""

    last_progress_turns: int = 0
    last_progress_activity: str = ""
    last_progress_at: float = field(default_factory=time.time)
    warned: bool = False
    recovered_at: float = 0.0  # grace period after recovery
    # Lifecycle transition-age tracking (#109). Kept separate from the
    # progress fields above — different failure class, different reset rules.
    # ``transition_since`` is sampling-based: it starts when a sweep first
    # observes the current transition state and resets when that state
    # changes (e.g. BOOTING → RECONNECTING).
    transition_state: str = ""  # "" when not in a tracked transition
    transition_since: float = 0.0
    transition_warned: bool = False
    transition_recovered_at: float = 0.0  # grace period after transition recovery
    # MCP-bind tracking (#663). ``mcp_unbound_since`` starts when a sweep first
    # observes a connected, heartbeat-enabled agent with no current-epoch MCP
    # success; it resets the moment a bind success appears (or the agent stops
    # being checkable), so the deadline always measures a *sustained* outage.
    mcp_unbound_since: float = 0.0
    mcp_recovered_at: float = 0.0  # grace period after an MCP-bind recovery
    mcp_identity_known: bool = False
    mcp_session: Any = field(default=None, repr=False, compare=False)
    mcp_launch_id: str = ""


@dataclass
class McpRecoveryRequest:
    """Expected identity plus an explicit destructive-start accounting boundary."""

    session: Any = field(repr=False)
    gateway_epoch: str
    launch_key: tuple[str, str]
    require_probe: bool
    on_start: Callable[[float], None] = field(repr=False)
    started: bool = False

    def start(self, at: float | None = None) -> None:
        if not self.started:
            self.started = True
            self.on_start(time.time() if at is None else at)


@dataclass
class _TmuxLivenessState:
    """Debounce state for one registered-active tmux agent (#902)."""

    session_name: str = ""
    missing_since: float = 0.0
    healthy_since: float = 0.0
    mismatch_logged: bool = False
    notified: bool = False
    last_notify_attempt_at: float = 0.0
    notification_attempts: int = 0
    last_checked_at: float = 0.0


@dataclass(frozen=True)
class LoginWallProbe:
    """One daemon-plumbing observation of an eligible tmux pane (#916).

    ``wall=None`` means the pane could not be classified. It is deliberately
    distinct from ``False``: uncertainty must not erase a previously confirmed
    auth outage.
    """

    wall: bool | None
    pane_text: str = ""
    session_name: str = ""
    shared_credentials: bool = True
    error: str = ""


@dataclass(frozen=True)
class FrozenLoginPane:
    """Result of renaming one positively walled pane, then recapturing it."""

    hold_session_name: str
    pane_text: str = ""
    capture_error: str = ""


@dataclass
class _LoginWallAgentState:
    """Debounce and delivery state for one positively observed pane."""

    first_seen_at: float = 0.0
    last_seen_at: float = 0.0
    confirmed: bool = False
    session_name: str = ""
    pane_text: str = ""
    url: str = ""
    shared_credentials: bool = True
    label: str = ""
    session: Any = None
    single_notified: bool = False
    single_last_notify_attempt_at: float = 0.0
    single_notification_attempts: int = 0


@dataclass
class _LoginWallIncident:
    """One fleet-level login-wall incident, including the preserved OAuth pane."""

    agents: tuple[str, ...] = ()
    uncertain_agents: tuple[str, ...] = ()
    hold_agent: str = ""
    hold_session_name: str = ""
    url: str = ""
    message: str = ""
    freeze_succeeded: bool = False
    freeze_error: str = ""
    notified: bool = False
    last_notify_attempt_at: float = 0.0
    notification_attempts: int = 0


@dataclass
class _CodexMcpAttachState:
    """One retry across failed launches, independent of broker registration."""

    launch_key: tuple[str, str] = ("", "")
    logged: bool = False
    alerted: bool = False
    noticed_at: float | None = None
    notify_attempted_at: float | None = None
    retry_used: bool = False


class SessionWatchdog:
    """Background service that detects and recovers stuck streaming sessions."""

    def __init__(
        self,
        *,
        streaming_sessions_fn: Callable[[], dict[str, dict[str, Any]]],
        recover_fn: Callable[[str, str, str], Coroutine] | None = None,
        alert_fn: Callable[[str, str], Coroutine[Any, Any, bool | None]] | None = None,
        agent_config_fn: Callable[[str], WatchdogConfig] | None = None,
        mcp_bind_status_fn: Callable[[str], dict] | None = None,
        mcp_recover_fn: Callable[[str, str, str, McpRecoveryRequest], Coroutine] | None = None,
        mcp_reconnect_fn: Callable[[str, Any], AsyncContextManager[bool]] | None = None,
        mcp_notice_fn: Callable[[str, str], Coroutine[Any, Any, bool]] | None = None,
        tmux_liveness_fn: Callable[
            [str, str, Any],
            Coroutine[Any, Any, bool | tuple[bool, str] | None],
        ] | None = None,
        login_wall_probe_fn: Callable[
            [str, str, Any],
            Coroutine[Any, Any, LoginWallProbe | None],
        ] | None = None,
        login_wall_freeze_fn: Callable[
            [str, str, Any],
            Coroutine[Any, Any, FrozenLoginPane],
        ] | None = None,
        scheduler_health_fn: Callable[[], dict] | None = None,
        scheduler_notify_fn: Callable[[str], Coroutine[Any, Any, bool]] | None = None,
        scheduler_notify_timeout_s: float = 30.0,
        check_interval: int = DEFAULT_CHECK_INTERVAL,
    ) -> None:
        """
        Args:
            streaming_sessions_fn:
                Returns ``broker._streaming`` — mapping of
                ``{agent_name: {label: session_obj}}``.
            recover_fn:
                ``async (agent_name, label, reason) -> None``.  Called when
                a session is deemed stuck and mode == "recover".
            alert_fn:
                ``async (agent_name, message) -> bool | None``. Called to send
                a warning to the owner. The tmux-liveness branch requires
                ``True`` to confirm delivery and rate-limits retries otherwise;
                legacy watchdog branches ignore the return value.
            agent_config_fn:
                ``(agent_name) -> WatchdogConfig``.  Returns merged
                per-agent config.  Falls back to global defaults if None.
            tmux_liveness_fn:
                ``async (agent_name, label, session) -> (alive, session_name)
                | bool | None``. Returns whether the tmux session exists, plus
                its actual resource name, for an eligible enabled, active,
                tmux-transport agent. ``None`` skips non-tmux agents. Detection
                is alert-only; this callback is never used to respawn or
                otherwise mutate a session.
            login_wall_probe_fn:
                ``async (agent_name, label, session) -> LoginWallProbe | None``.
                Uses the session's already-selected tmux control/command runner
                to capture and classify the pane. ``None`` skips ineligible
                agents; ``probe.wall=None`` is a fail-closed uncertainty.
            login_wall_freeze_fn:
                ``async (agent_name, label, session) -> FrozenLoginPane``.
                Renames one positively walled tmux session before recapturing
                its URL. It is called once per fleet incident and always before
                the first owner notification.
            scheduler_health_fn:
                Scheduler progress snapshot, sampled independently of its loop.
            scheduler_notify_fn:
                Direct owner notification; True confirms delivery for this episode.
            scheduler_notify_timeout_s:
                Maximum time spent awaiting one scheduler notification attempt.
            check_interval:
                Seconds between sweeps.
        """
        if not math.isfinite(scheduler_notify_timeout_s) or scheduler_notify_timeout_s <= 0:
            raise ValueError("scheduler notification timeout must be finite and positive")
        self._scheduler_notify_timeout_s = scheduler_notify_timeout_s
        self.scheduler_check_failures = 0
        self._scheduler_health_fn = scheduler_health_fn
        self._scheduler_notify_fn = scheduler_notify_fn
        self._scheduler_stale_notified = False
        self._scheduler_notify_attempts = 0
        self._scheduler_notify_after = 0.0
        self.stale_alert_undelivered = 0
        self._streaming_fn = streaming_sessions_fn
        self._recover_fn = recover_fn
        self._alert_fn = alert_fn
        self._config_fn = agent_config_fn or (lambda _: WatchdogConfig())
        # #663: bind-status lookup -> {checkable, bound, heartbeat_interval};
        # mcp_recover_fn force-fresh restarts a wedged-MCP session.
        self._mcp_bind_status_fn = mcp_bind_status_fn
        self._mcp_recover_fn = mcp_recover_fn
        # #1354: repair in the open pane, tried once per agent and gateway epoch.
        self._mcp_reconnect_fn = mcp_reconnect_fn
        self._mcp_reconnect_epochs: dict[str, str] = {}
        self._mcp_recovery_pending: McpRecoveryRequest | None = None
        self._mcp_notice_fn = mcp_notice_fn
        # Keep the retry budget when a replacement temporarily unregisters.
        self._codex_mcp_states: dict[str, _CodexMcpAttachState] = {}
        self._tmux_liveness_fn = tmux_liveness_fn
        self._login_wall_probe_fn = login_wall_probe_fn
        self._login_wall_freeze_fn = login_wall_freeze_fn
        self._interval = check_interval

        self._states: dict[str, _AgentState] = {}
        self._tmux_liveness_states: dict[str, _TmuxLivenessState] = {}
        self._login_wall_states: dict[str, _LoginWallAgentState] = {}
        self._login_wall_incident: _LoginWallIncident | None = None
        self._last_mcp_recover_at: float = 0.0  # global MCP-recover rate-limit
        self._task: asyncio.Task | None = None
        self._running = False

    # ── Lifecycle ────────────────────────────────────────────

    async def start(self) -> None:
        if self._running:
            return
        self._running = True
        self._task = asyncio.create_task(self._loop(), name="session-watchdog")
        _log("watchdog started (interval=%ds)", self._interval)

    async def stop(self) -> None:
        self._running = False
        if self._task and not self._task.done():
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
        self._task = None
        _log("watchdog stopped")

    @property
    def is_running(self) -> bool:
        return self._running

    # ── Main loop ────────────────────────────────────────────

    async def _loop(self) -> None:
        while self._running:
            try:
                await asyncio.sleep(self._interval)
                if not self._running:
                    break
                await self._sweep()
            except asyncio.CancelledError:
                break
            except Exception as exc:
                _warn("watchdog sweep error: %s", exc)
                await asyncio.sleep(self._interval)

    async def _check_scheduler_liveness(self) -> None:
        """Notify independently of scheduler tasks, once per confirmed episode."""
        if self._scheduler_health_fn is None:
            return
        health = self._scheduler_health_fn()
        age = health["last_tick_age_s"]
        errors = health.get("consecutive_tick_errors", 0)
        if not health["enabled"] or age is None or (errors == 0 and age <= 4 * health["tick_interval_s"]):
            self._scheduler_stale_notified = False
            self._scheduler_notify_attempts = 0
            self._scheduler_notify_after = 0.0
            return
        failing = errors >= max(10, 300 / health["tick_interval_s"])
        if not failing and age <= max(300, 10 * health["tick_interval_s"]):
            return
        if self._scheduler_stale_notified or self._scheduler_notify_fn is None:
            return
        if self._scheduler_notify_attempts >= 3 or time.monotonic() < self._scheduler_notify_after:
            return
        self._scheduler_notify_attempts += 1
        reason = "ticks failing" if failing else "has not ticked"
        message = (
            f"scheduler {reason} for {int(age // 60)} min; "
            f"restarts={health['loop_restarts']}"
        )
        try:
            delivered = await asyncio.wait_for(
                self._scheduler_notify_fn(message),
                timeout=self._scheduler_notify_timeout_s,
            )
        except Exception:
            # Delivery may have succeeded before acknowledgement failed.
            delivered = False
        if delivered is True:
            self._scheduler_stale_notified = True
        elif self._scheduler_notify_attempts >= 3:
            self.stale_alert_undelivered += 1
        else:
            self._scheduler_notify_after = time.monotonic() + (60, 300)[
                self._scheduler_notify_attempts - 1
            ]

    async def _sweep(self) -> None:
        """Sample all streaming sessions and check for stuck ones."""
        try:
            await self._check_scheduler_liveness()
        except Exception as exc:
            self.scheduler_check_failures += 1
            _safe_log(f"watchdog: scheduler health check failed ({type(exc).__name__})")
        streaming = self._streaming_fn()
        now = time.time()
        seen_keys: set[tuple[str, str]] = set()
        tmux_checked_agents: set[str] = set()
        login_wall_checked_agents: set[str] = set()
        login_wall_probes: dict[str, LoginWallProbe] = {}
        login_wall_targets: dict[str, tuple[str, Any]] = {}

        for agent_name, sessions in list(streaming.items()):
            for label, ss in list(sessions.items()):
                seen_keys.add((agent_name, label))
                snap = self._take_snapshot(agent_name, label, ss)
                # #902: a tmux resource is per agent (``pinky-<name>``), not
                # per broker label. Check at most one connected registration
                # per agent on each sweep.
                if agent_name not in tmux_checked_agents:
                    checked = await self._reconcile_tmux_liveness(
                        snap, ss, now,
                    )
                    if checked:
                        tmux_checked_agents.add(agent_name)
                if snap.connected and agent_name not in login_wall_checked_agents:
                    probe = await self._probe_login_wall(
                        snap, ss,
                    )
                    if probe is not None:
                        login_wall_probes[agent_name] = probe
                        login_wall_targets[agent_name] = (label, ss)
                    login_wall_checked_agents.add(agent_name)
                await self._evaluate(snap, now)

        # Clean up state for sessions no longer streaming
        stale = [k for k in self._states if k not in seen_keys]
        for k in stale:
            del self._states[k]

        # No longer registered-active is a healthy/non-actionable observation
        # for debounce purposes. It clears the current mismatch and eventually
        # re-arms after a stable interval, without treating an intentional
        # broker unregister as another outage.
        for agent_name in list(self._tmux_liveness_states):
            if agent_name not in tmux_checked_agents:
                await self._evaluate_tmux_liveness(
                    agent_name, alive=True, now=now,
                )

        await self._evaluate_login_walls(
            login_wall_probes,
            checked_agents=login_wall_checked_agents,
            targets=login_wall_targets,
            now=now,
        )

    async def _probe_login_wall(
        self,
        snap: _SessionSnapshot,
        ss: Any,
    ) -> LoginWallProbe | None:
        """Capture/classify one active registration without bypassing tmux rails."""
        if self._login_wall_probe_fn is None or not snap.connected:
            return None
        try:
            return await self._login_wall_probe_fn(
                snap.agent_name, snap.label, ss,
            )
        except Exception as exc:
            _warn(
                "watchdog login-wall probe failed for %s/%s: %s",
                snap.agent_name, snap.label, exc,
            )
            return LoginWallProbe(
                wall=None,
                session_name=f"pinky-{snap.agent_name}",
                shared_credentials=False,
                error=f"{type(exc).__name__}: {exc}",
            )

    async def _evaluate_login_walls(
        self,
        probes: dict[str, LoginWallProbe],
        *,
        checked_agents: set[str],
        targets: dict[str, tuple[str, Any]],
        now: float,
    ) -> None:
        """Debounce pane walls, distinguish one agent from a fleet, then alert.

        A definitive clear resets that agent's debounce. An uncertain probe
        preserves prior positive evidence. Once one shared-credential agent is
        confirmed and a second shared agent is uncertain, fail closed and use
        the confirmed pane for the fleet hold; the worst outcome is a redundant
        owner page, while fail-open would repeat #916's silent outage.
        """
        for agent_name in checked_agents:
            probe = probes.get(agent_name)
            if probe is None:
                self._login_wall_states.pop(agent_name, None)
                continue
            if probe.wall is False:
                self._login_wall_states.pop(agent_name, None)
                continue
            if probe.wall is None:
                continue

            state = self._login_wall_states.get(agent_name)
            if state is None:
                state = _LoginWallAgentState(first_seen_at=now)
                self._login_wall_states[agent_name] = state
            state.last_seen_at = now
            state.session_name = probe.session_name or f"pinky-{agent_name}"
            state.pane_text = probe.pane_text
            state.url = extract_oauth_url(probe.pane_text) or state.url
            state.shared_credentials = probe.shared_credentials
            # These reach-ins are used only for the one-shot freeze callback in
            # this process. They are never exposed through status().
            target = targets.get(agent_name)
            if target is not None:
                label, session = target
                state.label = label
                state.session = session
            if (now - state.first_seen_at) >= DEFAULT_LOGIN_WALL_DEBOUNCE_AFTER:
                state.confirmed = True

        for agent_name in list(self._login_wall_states):
            if agent_name not in checked_agents:
                del self._login_wall_states[agent_name]

        incident = self._login_wall_incident
        if incident is not None:
            affected = set(incident.agents) | set(incident.uncertain_agents)
            unresolved = {
                agent_name
                for agent_name in affected
                if agent_name in checked_agents
                and probes.get(agent_name) is not None
                and probes[agent_name].wall is not False
            }
            if unresolved:
                await self._notify_login_wall_incident(now)
                return
            # Phase 1 never pastes, restarts, or cleans up the preserved pane.
            # It does need to release its in-process hold once every affected
            # active registration is definitively normal (or is no longer an
            # eligible registration). Otherwise #902 is suppressed forever,
            # including for a later replacement registration with a missing
            # pane.
            _log(
                "watchdog login-wall incident recovered/re-armed for %s",
                ", ".join(sorted(affected)),
            )
            self._login_wall_incident = None

        confirmed_shared = sorted(
            agent_name
            for agent_name, state in self._login_wall_states.items()
            if state.confirmed and state.shared_credentials
        )
        uncertain_shared = sorted(
            agent_name
            for agent_name, probe in probes.items()
            if probe.wall is None
            and probe.shared_credentials
            and agent_name not in confirmed_shared
        )
        fleet_detected = len(confirmed_shared) >= 2 or (
            len(confirmed_shared) >= 1 and bool(uncertain_shared)
        )
        if fleet_detected:
            await self._open_login_wall_incident(
                confirmed_shared,
                uncertain_agents=uncertain_shared,
                now=now,
            )
            return

        # A lone confirmed wall is a per-agent problem, not a fleet de-auth.
        # Do not orphan/rename its pane; tell the owner exactly that distinction.
        for agent_name, state in self._login_wall_states.items():
            if not state.confirmed or state.single_notified:
                continue
            if (
                state.single_last_notify_attempt_at
                and (now - state.single_last_notify_attempt_at)
                < DEFAULT_LOGIN_WALL_NOTIFY_RETRY_AFTER
            ):
                continue
            message = (
                f"⚠️ Claude login wall detected on {agent_name} across two "
                f"sightings at least {DEFAULT_LOGIN_WALL_DEBOUNCE_AFTER}s apart. "
                "No fleet de-auth is confirmed, so no tmux pane was renamed."
            )
            if state.url:
                message += (
                    f"\n\nLogin link:\n{state.url}\n\n"
                    "Open the link and approve it, then reply with the exact "
                    "code#state string. Phase 1 will not paste it automatically."
                )
            state.single_last_notify_attempt_at = now
            state.single_notification_attempts += 1
            delivered = await self._deliver_login_wall_alert(agent_name, message)
            if delivered:
                state.single_notified = True

    async def _open_login_wall_incident(
        self,
        confirmed_agents: list[str],
        *,
        uncertain_agents: list[str],
        now: float,
    ) -> None:
        """Freeze one confirmed pane, extract its joined URL, then notify."""
        hold_agent = next(
            (
                name for name in confirmed_agents
                if self._login_wall_states[name].url
            ),
            confirmed_agents[0],
        )
        state = self._login_wall_states[hold_agent]
        incident = _LoginWallIncident(
            agents=tuple(confirmed_agents),
            uncertain_agents=tuple(uncertain_agents),
            hold_agent=hold_agent,
        )
        self._login_wall_incident = incident

        frozen: FrozenLoginPane | None = None
        try:
            if self._login_wall_freeze_fn is None:
                raise RuntimeError("login-wall freeze callback is not configured")
            frozen = await self._login_wall_freeze_fn(
                hold_agent, state.label, state.session,
            )
            incident.freeze_succeeded = True
            incident.hold_session_name = frozen.hold_session_name
        except Exception as exc:
            incident.freeze_error = f"{type(exc).__name__}: {exc}"
            _critical(
                "watchdog login-wall freeze failed for %s before owner notify: %s",
                hold_agent, exc,
            )

        frozen_text = frozen.pane_text if frozen is not None else ""
        incident.url = extract_oauth_url(frozen_text) or state.url
        affected = ", ".join(confirmed_agents)
        if uncertain_agents:
            affected += (
                "; additional unclassified agent(s): "
                + ", ".join(uncertain_agents)
            )
        if incident.freeze_succeeded:
            message = (
                f"🚨 Fleet Claude login wall detected ({affected}). "
                f"I froze {hold_agent}'s tmux pane as "
                f"'{incident.hold_session_name}' before sending this alert, "
                "preserving its OAuth state."
            )
        else:
            message = (
                f"🚨 Possible fleet Claude login wall detected ({affected}). "
                f"The freeze was attempted before this alert but failed "
                f"({incident.freeze_error}); operator action is required."
            )
        if incident.url:
            message += (
                f"\n\nLogin link:\n{incident.url}\n\n"
                "Open the link and approve it, then reply with the exact "
                "code#state string. Phase 1 will not paste it automatically."
            )
        else:
            message += (
                "\n\nThe joined pane capture did not yield a login URL. "
                "Inspect the held pane and notify the owner manually."
            )
        incident.message = message
        _critical(message)
        await self._notify_login_wall_incident(now)

    async def _notify_login_wall_incident(self, now: float) -> None:
        incident = self._login_wall_incident
        if incident is None or incident.notified:
            return
        if (
            incident.last_notify_attempt_at
            and (now - incident.last_notify_attempt_at)
            < DEFAULT_LOGIN_WALL_NOTIFY_RETRY_AFTER
        ):
            return
        incident.last_notify_attempt_at = now
        incident.notification_attempts += 1
        delivered = await self._deliver_login_wall_alert(
            incident.hold_agent, incident.message,
        )
        if delivered:
            incident.notified = True

    async def _deliver_login_wall_alert(
        self,
        agent_name: str,
        message: str,
    ) -> bool:
        """Deliver through the existing owner-notify callback, fail closed."""
        if self._alert_fn is None:
            _warn(
                "watchdog login-wall alert for %s has no owner alert callback",
                agent_name,
            )
            return False
        try:
            return await self._alert_fn(agent_name, message) is True
        except Exception as exc:
            _warn("watchdog login-wall alert failed for %s: %s", agent_name, exc)
            return False

    def is_login_hold(self, agent_name: str) -> bool:
        """Whether this watchdog intentionally renamed the agent's tmux pane."""
        incident = self._login_wall_incident
        return bool(
            incident
            and incident.freeze_succeeded
            and incident.hold_agent == agent_name
        )

    async def _reconcile_tmux_liveness(
        self,
        snap: _SessionSnapshot,
        ss: Any,
        now: float,
    ) -> bool:
        """Check one registered-active session against its tmux resource.

        Returns True once this agent has been classified for the current sweep,
        including a non-tmux skip or a failed diagnostic check. False means the
        supplied broker registration was not active, so another label may still
        be eligible.
        """
        if self._tmux_liveness_fn is None:
            return False
        if not snap.connected:
            return False
        try:
            result = await self._tmux_liveness_fn(
                snap.agent_name, snap.label, ss,
            )
        except Exception as exc:
            # A diagnostic failure is not proof the session is absent. Surface
            # it, but never page (or restart) a potentially healthy agent.
            _warn(
                "watchdog tmux liveness check failed for %s/%s: %s",
                snap.agent_name, snap.label, exc,
            )
            return True
        if result is None:
            # The callback rejected this agent (disabled/retired/non-tmux).
            # Clear any old mismatch using the same stable-health debounce.
            await self._evaluate_tmux_liveness(
                snap.agent_name, alive=True, now=now,
            )
            return True
        if isinstance(result, tuple):
            alive, session_name = result
        else:
            # Compatibility for simple/test callbacks. Production returns the
            # actual control name so Codex-over-tmux reports pinky-codex-*.
            alive, session_name = result, f"pinky-{snap.agent_name}"
        await self._evaluate_tmux_liveness(
            snap.agent_name,
            alive=bool(alive),
            now=now,
            session_name=session_name,
        )
        return True

    async def _evaluate_tmux_liveness(
        self,
        agent_name: str,
        *,
        alive: bool,
        now: float,
        session_name: str = "",
    ) -> None:
        """Log once, retry owner delivery, and debounce tmux mismatch flaps."""
        state = self._tmux_liveness_states.get(agent_name)
        if alive:
            if state is None:
                return
            state.last_checked_at = now
            if session_name:
                state.session_name = session_name
            if state.missing_since:
                state.missing_since = 0.0
                state.healthy_since = now
            elif not state.healthy_since:
                state.healthy_since = now
            if (now - state.healthy_since) >= DEFAULT_TMUX_LIVENESS_REARM_AFTER:
                # A continuously healthy window makes a later mismatch a new
                # incident. Drop the state entirely so the next miss pages
                # immediately and starts a fresh duration clock.
                del self._tmux_liveness_states[agent_name]
            return

        if state is None:
            state = _TmuxLivenessState()
            self._tmux_liveness_states[agent_name] = state
        state.session_name = session_name or state.session_name or f"pinky-{agent_name}"
        state.last_checked_at = now
        state.healthy_since = 0.0
        if not state.missing_since:
            state.missing_since = now

        dead_registered_for = max(0, int(now - state.missing_since))
        message = (
            f"🚨 Session liveness mismatch: {agent_name} is registered active, "
            f"but tmux session '{state.session_name}' is missing "
            f"(dead-registered for at least {dead_registered_for}s). "
            "Detection only; no restart was attempted."
        )
        # The mismatch decision/log and the owner-delivery confirmation are
        # independent. Log exactly once, but do not let a transient outage in
        # every configured destination permanently suppress the page.
        if not state.mismatch_logged:
            state.mismatch_logged = True
            _critical(message)

        if state.notified or self._alert_fn is None:
            return
        if (
            state.last_notify_attempt_at
            and (now - state.last_notify_attempt_at)
            < DEFAULT_TMUX_LIVENESS_NOTIFY_RETRY_AFTER
        ):
            return

        state.last_notify_attempt_at = now
        state.notification_attempts += 1
        try:
            delivered = await self._alert_fn(agent_name, message)
        except Exception as exc:
            _warn(
                "watchdog tmux liveness alert failed for %s: %s",
                agent_name, exc,
            )
            return
        if delivered is True:
            state.notified = True
            return
        _warn(
            "watchdog tmux liveness alert unconfirmed for %s; retrying in %ds",
            agent_name, DEFAULT_TMUX_LIVENESS_NOTIFY_RETRY_AFTER,
        )

    def _take_snapshot(
        self, agent_name: str, label: str, ss: Any
    ) -> _SessionSnapshot:
        stats = ss.stats if hasattr(ss, "stats") else {}
        state = stats.get("state", "")
        # Derive ``connected`` when the session doesn't expose it directly.
        # tmux ``stats`` exposes ``state`` but not ``connected``, so without
        # this the progress watchdog treated every tmux session as
        # permanently disconnected (and never flagged stalls). Codex/streaming
        # expose ``connected`` directly and keep their own value.
        connected = stats.get("connected")
        if connected is None:
            connected = state == SessionState.CONNECTED.value
        return _SessionSnapshot(
            agent_name=agent_name,
            label=label,
            connected=bool(connected),
            turns=stats.get("turns", 0),
            pending=(stats.get("pending_responses", 0) or stats.get("pending_messages", 0)),
            current_activity=stats.get("current_activity", ""),
            sample_time=time.time(),
            session=ss,
            runtime=(
                getattr(ss, "_launch_runtime", "")
                or getattr(getattr(ss, "_config", None), "provider_url", "")
            ),
            state=state,
            state_entered_at=stats.get("state_entered_at", 0.0) or 0.0,
            inflight_turns=stats.get("inflight_turns", 0) or 0,
            inflight_active=bool(stats.get("inflight_active", False)),
            inflight_liveness_reason=stats.get("inflight_liveness_reason", "") or "",
            inflight_liveness_age_s=stats.get("inflight_liveness_age_s"),
        )

    async def _evaluate(self, snap: _SessionSnapshot, now: float) -> None:
        cfg = self._config_fn(snap.agent_name)
        # The MCP-bind recovery branch (#663) is gated on its OWN flag
        # (cfg.mcp_recover), independent of the master cfg.enabled switch: an
        # agent can run with the progress/transition watchdog disabled yet still
        # opt into MCP-orphan auto-recovery. So return early only when BOTH are
        # off for legacy transports. Codex launch checks are always on;
        # everything below the MCP-bind branch stays gated on cfg.enabled.
        is_codex = snap.runtime == "codex_cli"
        if not cfg.enabled and not cfg.mcp_recover and not is_codex:
            return

        state_key = (snap.agent_name, snap.label)
        state = self._states.setdefault(state_key, _AgentState(
            last_progress_turns=snap.turns,
            last_progress_activity=snap.current_activity,
            last_progress_at=now,
        ))

        # ── MCP-bind recovery branch (#663) ──────────────────────────
        # Self-gated on cfg.mcp_recover (a no-op when off), and evaluated BEFORE
        # the cfg.enabled gate so it works for agents whose progress/transition
        # watchdog is disabled. Also independent of the progress logic below: a
        # wedged-MCP session can still "make progress" on non-MCP turns, so
        # progress must not mask a dead transport. Returns True (and we stop) on
        # recovery. During a BOOTING/RECONNECTING transition snap.connected is
        # False, so this is a cheap no-op (clears the unbound clock) and the
        # transition branch below still handles the wedge.
        if is_codex:
            if await self._evaluate_codex_mcp_attach(snap, state, now):
                return
        # A Codex launch check does not replace opted-in mid-life recovery.
        if await self._evaluate_mcp_bind(snap, state, cfg, now):
            return

        # Everything below — the lifecycle-transition and progress/backlog
        # watchdog — is gated on the master enable flag.
        if not cfg.enabled:
            return

        # ── Lifecycle transition-age branch (#109) ──────────────────
        # Handled BEFORE the progress/backlog logic: a session wedged in
        # BOOTING/RECONNECTING reports connected=False and would be dropped
        # by the ``not snap.connected`` guard below, and the per-session
        # _inflight_watchdog is CONNECTED-only — so nothing else ages it.
        if snap.state in _TRANSITION_STATES:
            await self._evaluate_transition(snap, state, cfg, now)
            return
        # Exited any transition (now connected/idle/dead/uninitialized) —
        # clear lifecycle tracking before the normal progress logic runs.
        if state.transition_state:
            state.transition_state = ""
            state.transition_since = 0.0
            state.transition_warned = False
            state.transition_recovered_at = 0.0

        # Detect progress: turn count increased or activity changed
        made_progress = (
            snap.turns > state.last_progress_turns
            or snap.current_activity != state.last_progress_activity
        )

        if made_progress:
            state.last_progress_turns = snap.turns
            state.last_progress_activity = snap.current_activity
            state.last_progress_at = now
            state.warned = False
            state.recovered_at = 0.0  # clear grace period
            return

        # No progress — how long?
        stale_seconds = now - state.last_progress_at

        # Grace period after recovery — don't re-flag immediately
        if state.recovered_at and (now - state.recovered_at) < cfg.warn_after_seconds:
            return

        # Must be connected and have backlog (if required)
        if not snap.connected:
            return
        if cfg.require_backlog and snap.pending < cfg.min_pending:
            return

        # #230 — in-flight Workflow/background carve-out. A session running a
        # live Workflow/Agent emits nothing this progress logic sees (turns and
        # current_activity stay static), so without this it would warn+recover
        # mid-flight once a message queues behind the long turn. Skip warn+recover
        # while the transport reports a genuinely-busy in-flight turn — but do
        # NOT reset ``last_progress_at``: the stale clock keeps aging BEHIND the
        # exemption, so the moment liveness stops (turn still not progressing) we
        # act on the next sweep instead of granting a fresh full window. Parity
        # for the daemon-level warn/recover path of what #692/#731 gave the
        # per-session _inflight_watchdog's force_restart path.
        if snap.inflight_active:
            log_watchdog_decision(
                watchdog="session", agent=snap.agent_name, label=snap.label,
                decision="skip", reason="inflight_active", state=snap.state,
                pending=snap.pending, turns=snap.turns,
                current_activity=snap.current_activity,
                progress_stale_s=stale_seconds,
                warn_after_s=cfg.warn_after_seconds,
                recover_after_s=cfg.recover_after_seconds,
                inflight_turns=snap.inflight_turns, inflight_active=True,
                inflight_liveness_reason=snap.inflight_liveness_reason,
                inflight_liveness_age_s=snap.inflight_liveness_age_s,
            )
            return

        # Warn tier
        if (
            not state.warned
            and stale_seconds >= cfg.warn_after_seconds
        ):
            state.warned = True
            msg = (
                f"⚠️ {snap.agent_name} appears stuck — "
                f"no progress for {int(stale_seconds // 60)}min, "
                f"activity: \"{snap.current_activity or 'idle'}\", "
                f"{snap.pending} pending message(s)."
            )
            _warn(msg)
            log_watchdog_decision(
                watchdog="session", agent=snap.agent_name, label=snap.label,
                decision="warn", reason="stale_progress", state=snap.state,
                pending=snap.pending, turns=snap.turns,
                current_activity=snap.current_activity,
                progress_stale_s=stale_seconds, warn_after_s=cfg.warn_after_seconds,
                inflight_turns=snap.inflight_turns, inflight_active=False,
            )
            if self._alert_fn:
                try:
                    await self._alert_fn(snap.agent_name, msg)
                except Exception as exc:
                    _warn("watchdog alert failed for %s: %s", snap.agent_name, exc)

        # Recover tier
        if (
            cfg.mode == "recover"
            and stale_seconds >= cfg.recover_after_seconds
        ):
            reason = (
                f"Stuck for {int(stale_seconds // 60)}min on "
                f"\"{snap.current_activity or 'idle'}\" with "
                f"{snap.pending} pending message(s)"
            )
            _warn("watchdog recovering %s: %s", snap.agent_name, reason)
            log_watchdog_decision(
                watchdog="session", agent=snap.agent_name, label=snap.label,
                decision="recover", reason="stale_progress", state=snap.state,
                pending=snap.pending, turns=snap.turns,
                current_activity=snap.current_activity,
                progress_stale_s=stale_seconds,
                recover_after_s=cfg.recover_after_seconds,
                inflight_turns=snap.inflight_turns, inflight_active=False,
            )
            if self._recover_fn:
                try:
                    await self._recover_fn(snap.agent_name, snap.label, reason)
                    # Reset state after recovery with grace period
                    now_t = time.time()
                    state.last_progress_at = now_t
                    state.recovered_at = now_t
                    state.warned = False
                    state.last_progress_turns = 0
                    state.last_progress_activity = ""
                except Exception as exc:
                    _warn(
                        "watchdog recovery failed for %s: %s",
                        snap.agent_name, exc,
                    )

    async def _evaluate_transition(
        self, snap: _SessionSnapshot, state: _AgentState,
        cfg: WatchdogConfig, now: float,
    ) -> None:
        """Warn / hard-recover a session stuck in a BOOTING/RECONNECTING transition.

        Separate failure class from the progress watchdog: the session never
        completes its lifecycle transition (vs. a CONNECTED session making no
        progress). Recovery deliberately goes through the generic
        ``_recover_fn`` (disconnect → clear persisted id → unregister → fresh
        ``_ensure_streaming_session``), which abandons the wedged state-machine
        owner. It does NOT call ``force_restart`` — that primitive starts by
        requesting RECONNECTING, the wrong edge from BOOTING and a no-op/reject
        from RECONNECTING, i.e. it would try to drive another edge through the
        already-wedged owner.

        Age is sampling-based: it starts when a sweep first observes the
        current transition state and resets if that state changes
        (BOOTING → RECONNECTING counts as a fresh transition). Backlog is NOT
        required — a session stuck BOOTING can't receive anything regardless of
        queue depth.
        """
        # Anchor the age clock. Prefer the session-provided ``state_entered_at``
        # (stamped at GRANT time by the StateMachine — precise) over the sampled
        # timer (starts on the first sweep that observes the state — up to one
        # interval, ~60s, late). Fall back to sampling for transports that don't
        # expose it (#206; Murzik).
        authoritative = snap.state_entered_at if snap.state_entered_at > 0 else None
        if authoritative is not None:
            # (Re)anchor whenever the tracked state value changes OR the entry
            # time advanced (a same-value re-entry, e.g. a fresh RECONNECTING
            # grant). No early return: the real entry time may ALREADY exceed a
            # threshold, and the sampled path would have wrongly reset to ``now``.
            if state.transition_state != snap.state or state.transition_since != authoritative:
                state.transition_state = snap.state
                state.transition_since = authoritative
                state.transition_warned = False
        else:
            # Sampled fallback: start the timer on first observation / on change.
            # No age has accrued yet, so don't warn/recover on the same sweep.
            if state.transition_state != snap.state:
                state.transition_state = snap.state
                state.transition_since = now
                state.transition_warned = False
                return

        age = now - state.transition_since

        # Grace window after a recovery so we don't immediately re-fire on the
        # fresh session's own (legitimate) BOOTING.
        if (
            state.transition_recovered_at
            and (now - state.transition_recovered_at)
            < cfg.transition_warn_after_seconds
        ):
            return

        # Warn tier
        if (
            not state.transition_warned
            and age >= cfg.transition_warn_after_seconds
        ):
            state.transition_warned = True
            msg = (
                f"⚠️ {snap.agent_name} stuck in '{snap.state}' for "
                f"{int(age // 60)}min — lifecycle transition not completing."
            )
            _warn(msg)
            if self._alert_fn:
                try:
                    await self._alert_fn(snap.agent_name, msg)
                except Exception as exc:
                    _warn(
                        "watchdog transition alert failed for %s: %s",
                        snap.agent_name, exc,
                    )

        # Recover tier — hard recovery via the generic callback (abandon the
        # wedged owner + fresh start). Never force_restart.
        if (
            cfg.mode == "recover"
            and age >= cfg.transition_recover_after_seconds
        ):
            reason = (
                f"Stuck in '{snap.state}' lifecycle transition for "
                f"{int(age // 60)}min"
            )
            _warn(
                "watchdog transition-recovering %s: %s",
                snap.agent_name, reason,
            )
            if self._recover_fn:
                try:
                    await self._recover_fn(snap.agent_name, snap.label, reason)
                    # Reset with a grace period; the fresh session will pass
                    # through BOOTING legitimately and must not re-trip.
                    now_t = time.time()
                    state.transition_recovered_at = now_t
                    state.transition_since = now_t
                    state.transition_warned = False
                    state.transition_state = ""
                except Exception as exc:
                    _warn(
                        "watchdog transition recovery failed for %s: %s",
                        snap.agent_name, exc,
                    )

    async def _evaluate_codex_mcp_attach(
        self, snap: _SessionSnapshot, state: _AgentState, now: float,
    ) -> bool:
        """Announce an unanswered launch before spending one force-fresh retry.

        Both a missed probe AND no current-epoch MCP success are required.
        A successful tool call always cancels recovery, even if the model did
        not follow the probe directive. Notice delivery starts a second full
        probe window; no automatic retry can precede it.
        """
        if not snap.connected or self._mcp_bind_status_fn is None:
            return False
        try:
            status = self._mcp_bind_status_fn(snap.agent_name) or {}
        except Exception:
            # Diagnostic exceptions may contain request headers.
            _warn("watchdog MCP attach status unavailable for %s", snap.agent_name)
            return False

        probe = status.get("probe_request") or {}
        if not probe.get("current"):
            return False
        key = (probe.get("gateway_epoch", ""), probe.get("launch_id", ""))
        attach = self._codex_mcp_states.setdefault(snap.agent_name, _CodexMcpAttachState())
        if attach.launch_key != key:
            attach = _CodexMcpAttachState(launch_key=key, retry_used=attach.retry_used)
            self._codex_mcp_states[snap.agent_name] = attach

        age = max(float(probe.get("age_sec") or 0), 0.0)
        missed = not probe.get("fulfilled") and age >= DEFAULT_MCP_PROBE_DEADLINE
        failed = missed and not status.get("bound")
        if not failed:
            # An old epoch-level bind suppresses detection but cannot replenish
            # the retry budget. Only health observed since this launch can.
            if status.get("bound") and (
                float(status.get("observed_at") or 0)
                >= float(probe.get("requested_at") or now)
            ):
                attach.retry_used = False
            return False

        if not attach.logged:
            attach.logged = True
            _warn(
                "MCP_ATTACH_FAILED agent=%s launch_id=%s age_s=%d",
                snap.agent_name, key[1], int(age),
            )

        message = (
            f"MCP attach failed for {snap.agent_name} (launch_id={key[1]}). "
            "Please call mcp_probe now using the launch directive's nonce and launch_id. "
            + MCP_ATTACH_FAILURE_PROTOCOL
        )
        if attach.retry_used:
            message += " The automatic retry was already used; waiting for operator recovery."
        else:
            message += (
                f" If no MCP call succeeds in the next {DEFAULT_MCP_PROBE_DEADLINE}s, "
                "one force-fresh retry may follow."
            )

        if attach.notify_attempted_at is None or (
            now - attach.notify_attempted_at >= self._interval
        ):
            attach.notify_attempted_at = now
            if not attach.alerted and self._alert_fn is not None:
                try:
                    attach.alerted = await self._alert_fn(snap.agent_name, message) is True
                except Exception:
                    _warn("watchdog MCP attach owner alert failed for %s", snap.agent_name)
            if attach.noticed_at is None and self._mcp_notice_fn is not None:
                try:
                    if await self._mcp_notice_fn(snap.agent_name, message):
                        # Delivery itself can take time. Grant the full window.
                        attach.noticed_at = time.time()
                except Exception:
                    _warn("watchdog MCP attach notice failed for %s", snap.agent_name)

        # The agent must receive its notice and grace window. Owner delivery
        # remains best-effort: a notification outage must not block self-heal.
        if (
            attach.retry_used
            or attach.noticed_at is None
            or now - attach.noticed_at < DEFAULT_MCP_PROBE_DEADLINE
            or self._mcp_recover_fn is None
        ):
            return True
        if (
            self._last_mcp_recover_at
            and now - self._last_mcp_recover_at < DEFAULT_MCP_RECOVER_MIN_INTERVAL
        ):
            return True

        # Alert/notice callbacks can suspend: recheck health and launch identity
        # before a destructive retry. Never let an older sweep restart a new launch.
        try:
            latest = self._mcp_bind_status_fn(snap.agent_name) or {}
        except Exception:
            return True
        latest_probe = latest.get("probe_request") or {}
        if (
            latest.get("bound")
            or latest_probe.get("fulfilled")
            or not latest_probe.get("current")
            or (latest_probe.get("gateway_epoch", ""), latest_probe.get("launch_id", "")) != key
        ):
            return True

        def consume_attempt(at: float) -> None:
            # A concurrent sweep may have observed a replacement while we waited.
            attach.retry_used = True
            current = self._codex_mcp_states.get(snap.agent_name)
            if current is not None:
                current.retry_used = True
            self._record_mcp_attempt(state, at)

        try:
            await self._attempt_mcp_recovery(
                snap, status, "MCP attach failed after notice grace; force-fresh retry",
                consume_attempt, now=now, require_probe=True,
            )
        except Exception as exc:
            _warn("watchdog MCP attach retry failed for %s: %s", snap.agent_name, type(exc).__name__)
        return True

    def _record_mcp_attempt(self, state: _AgentState, now: float) -> None:
        self._last_mcp_recover_at = now
        # A replacement can finish between sweeps without appearing disconnected.
        state.mcp_recovered_at = now
        state.mcp_unbound_since = 0.0

    async def _attempt_mcp_recovery(
        self, snap: _SessionSnapshot, status: dict, reason: str,
        on_start: Callable[[float], None], *, now: float, require_probe: bool = False,
    ) -> bool:
        # The in-flight reservation is distinct from a destructive attempt.
        # It serializes both recovery paths even while the API waits on its lock.
        if self._mcp_recovery_pending is not None:
            return False
        probe = status.get("probe_request") or {}
        request = McpRecoveryRequest(
            session=snap.session,
            gateway_epoch=status.get("gateway_epoch", ""),
            launch_key=(probe.get("gateway_epoch", ""), probe.get("launch_id", "")),
            require_probe=require_probe, on_start=on_start,
        )
        self._mcp_recovery_pending = request
        try:
            result = await self._mcp_recover_fn(snap.agent_name, snap.label, reason, request)
            if result is False and not request.started:
                # Explicit under-lock rejection: next sweep may retry the same
                # failed launch. No attempt or rate-limit interval was spent.
                return False
            request.start(now)
            return True
        except BaseException:
            # An exception is not proof that teardown never began. Fail closed,
            # including cancellation or a callback that failed to report start.
            request.start()
            raise
        finally:
            if self._mcp_recovery_pending is request:
                self._mcp_recovery_pending = None

    async def _reconnect_mcp(
        self, snap: _SessionSnapshot, status: dict, held: AsyncExitStack,
    ) -> bool:
        """Repair the tools in the open pane, which keeps the conversation (#1354).

        The pane takes no message until ``held`` closes: one that arrives now is
        delivered after the repair, or to the relaunched session if this fails.
        """
        name, epoch = snap.agent_name, status.get("gateway_epoch", "")
        if self._mcp_reconnect_fn is None or self._mcp_reconnect_epochs.get(name) == epoch:
            return False
        self._mcp_reconnect_epochs[name] = epoch
        started = time.monotonic()
        try:
            if not await held.enter_async_context(self._mcp_reconnect_fn(name, snap.session)):
                return False
        except Exception as exc:
            _warn("watchdog MCP reconnect failed for %s: %s", name, type(exc).__name__)
            return False
        _safe_log(
            f"watchdog: MCP-recovered {name}/{snap.label} (/mcp reconnect in the open pane, "
            f"{time.monotonic() - started:.1f}s, no relaunch)"
        )
        return True

    async def _evaluate_mcp_bind(
        self, snap: _SessionSnapshot, state: _AgentState,
        cfg: WatchdogConfig, now: float,
    ) -> bool:
        """Force-fresh recover an agent whose MCP transport is wedged for the
        current gateway generation (#663). Returns True if a recovery fired.
        ``_reconnect_mcp`` goes first; when it works, nothing is relaunched.

        Flag-gated (``cfg.mcp_recover``). The bind signal is the agent's own
        heartbeat: ``send_heartbeat`` is an MCP tool call, so a heartbeat-enabled
        agent that records NO successful MCP round-trip for the CURRENT gateway
        epoch within a generous deadline (>> its heartbeat interval) has a dead
        MCP transport — and only a force-fresh relaunch re-binds it (CC #60949;
        a plain ``--continue`` re-resume inherits the dead transport).

        Safety rails: acts only on CONNECTED + heartbeat-enabled agents (a quiet
        or heartbeat-disabled agent never false-trips); the deadline measures a
        *sustained* unbound observation (so a freshly-rebuilt gateway gives every
        agent the full window to re-bind via its next heartbeat — no deploy-time
        storm); a per-agent post-recovery grace plus a global min-interval
        backstop bound the recovery rate; any status-lookup error is swallowed
        (never kill a healthy session on a diagnostic hiccup).
        """
        if (
            not cfg.mcp_recover
            or self._mcp_bind_status_fn is None
            or self._mcp_recover_fn is None
        ):
            return False
        if not snap.connected:
            if state.mcp_unbound_since:
                # We were tracking a connected-but-unbound session and it just
                # went disconnected — torn down (external restart / crash /
                # warm-wake teardown) before MCP-recover could fire. Surface it
                # so an orphan recovered by another path isn't invisible (#667).
                _log(
                    "mcp-bind: %s was unbound ~%ds then went disconnected before "
                    "MCP-recover deadline — recovered/torn-down elsewhere (#667)",
                    snap.agent_name, int(now - state.mcp_unbound_since),
                )
            state.mcp_unbound_since = 0.0
            return False

        try:
            status = self._mcp_bind_status_fn(snap.agent_name) or {}
        except Exception as exc:
            _warn("watchdog mcp-bind status failed for %s: %s", snap.agent_name, type(exc).__name__)
            return False

        # Not checkable this phase (heartbeat disabled / no gateway epoch yet) —
        # NOT unhealthy; clear any clock and move on.
        if not status.get("checkable"):
            state.mcp_unbound_since = 0.0
            return False
        # Healthy: a current-epoch MCP success exists.
        if status.get("bound"):
            state.mcp_unbound_since = 0.0
            return False

        # An external replacement can complete between sweeps. A new session
        # or launch cannot inherit its predecessor's outage deadline. An epoch
        # bump without a new probe retains the last known launch identity.
        probe = status.get("probe_request") or {}
        launch_id = probe.get("launch_id", "")
        if state.mcp_identity_known and (
            state.mcp_session is not snap.session
            or (launch_id and launch_id != state.mcp_launch_id)
        ):
            state.mcp_unbound_since = 0.0
        state.mcp_identity_known = True
        state.mcp_session = snap.session
        if launch_id:
            state.mcp_launch_id = launch_id

        # Unbound for the current epoch — track a *sustained* outage.
        if state.mcp_unbound_since == 0.0:
            state.mcp_unbound_since = now
            _log(
                "mcp-bind: %s unbound for current gateway epoch — starting "
                "MCP-recover clock (#667 diag)",
                snap.agent_name,
            )
            return False
        unbound_for = now - state.mcp_unbound_since

        hb = max(int(status.get("heartbeat_interval", 0) or 0), 0)
        deadline = max(DEFAULT_MCP_UNBOUND_FLOOR, DEFAULT_MCP_UNBOUND_HEARTBEAT_MULT * hb)

        # Per-agent grace after a recovery: the fresh session needs time to come
        # up and emit its first heartbeat before it could be flagged again.
        if state.mcp_recovered_at and (now - state.mcp_recovered_at) < deadline:
            return False
        if unbound_for < deadline:
            return False

        # Global backstop against a fleet restart storm (e.g. if a detection bug
        # ever flagged many agents at once): cap the MCP-recover rate fleet-wide.
        if (
            self._last_mcp_recover_at
            and (now - self._last_mcp_recover_at) < DEFAULT_MCP_RECOVER_MIN_INTERVAL
        ):
            _warn(
                "watchdog: %s MCP-unbound for %ds but global recover rate-limit "
                "active — deferring", snap.agent_name, int(unbound_for),
            )
            return False

        reason = (
            f"MCP transport unbound for current gateway epoch ~{int(unbound_for)}s "
            f"(no successful MCP round-trip; deadline {deadline}s) — force-fresh recover"
        )
        # #663 phase-2: CORROBORATE with the active-probe signal. The recovery is
        # already decided by the passive sustained-unbound machinery above; this
        # only enriches the reason/audit when the agent also ignored its
        # launch-time mcp_probe directive past the probe deadline. It never
        # triggers recovery on its own and never shortens the deadline.
        probe = status.get("probe_request") or {}
        if (
            probe.get("current")
            and not probe.get("fulfilled")
            and (probe.get("age_sec") or 0) >= DEFAULT_MCP_PROBE_DEADLINE
        ):
            reason += (
                f"; missed requested probe (launch_id={probe.get('launch_id')}, "
                f"nonce={probe.get('nonce')}, ~{int(probe.get('age_sec') or 0)}s "
                "unanswered) — corroborates wedge"
            )
        async with AsyncExitStack() as held:
            if await self._reconnect_mcp(snap, status, held):
                state.mcp_unbound_since = 0.0
                return False
            _warn("watchdog MCP-recovering %s: %s", snap.agent_name, reason)
            try:
                fired = await self._attempt_mcp_recovery(
                    snap, status, reason, lambda at: self._record_mcp_attempt(state, at), now=now,
                )
            except Exception as exc:
                _warn("watchdog MCP recovery failed for %s: %s", snap.agent_name, type(exc).__name__)
                return False
        if not fired:
            return False

        # Successful recovery resets progress tracking; an under-lock skip
        # neither reports success nor consumes the retry/rate-limit budget.
        state.last_progress_at = now
        state.warned = False
        state.last_progress_turns = 0
        state.last_progress_activity = ""
        if self._alert_fn:
            try:
                await self._alert_fn(
                    snap.agent_name,
                    f"🔧 Auto-recovered {snap.agent_name}: MCP transport was wedged "
                    f"(unbound from the gateway ~{int(unbound_for)}s) — force-fresh "
                    f"relaunched. (#663)",
                )
            except Exception as exc:
                _warn(
                    "watchdog mcp-recover alert failed for %s: %s",
                    snap.agent_name, type(exc).__name__,
                )
        return True

    # ── Status ───────────────────────────────────────────────

    def status(self) -> dict:
        """Return current watchdog state for diagnostics."""
        now = time.time()
        sessions = {}
        for key, state in self._states.items():
            agent_name, label = key
            stale_s = now - state.last_progress_at
            display_key = f"{agent_name}/{label}" if label else agent_name
            sessions[display_key] = {
                "agent_name": agent_name,
                "label": label,
                "last_progress_turns": state.last_progress_turns,
                "last_progress_activity": state.last_progress_activity,
                "stale_seconds": round(stale_s, 1),
                "warned": state.warned,
                "transition_state": state.transition_state,
                "transition_age": (
                    round(now - state.transition_since, 1)
                    if state.transition_since else 0.0
                ),
                "transition_warned": state.transition_warned,
            }
        tmux_liveness = {
            agent_name: {
                "session_name": state.session_name,
                "missing": bool(state.missing_since),
                "dead_registered_seconds": (
                    round(now - state.missing_since, 1)
                    if state.missing_since else 0.0
                ),
                "mismatch_logged": state.mismatch_logged,
                "notification_latched": state.notified,
                "notification_attempts": state.notification_attempts,
                "healthy_seconds": (
                    round(now - state.healthy_since, 1)
                    if state.healthy_since else 0.0
                ),
            }
            for agent_name, state in self._tmux_liveness_states.items()
        }
        login_walls = {
            agent_name: {
                "first_seen_at": state.first_seen_at,
                "last_seen_at": state.last_seen_at,
                "confirmed": state.confirmed,
                "session_name": state.session_name,
                "shared_credentials": state.shared_credentials,
                "url_found": bool(state.url),
                "single_notification_latched": state.single_notified,
                "single_notification_attempts": state.single_notification_attempts,
            }
            for agent_name, state in self._login_wall_states.items()
        }
        incident = self._login_wall_incident
        return {
            "running": self._running,
            "check_interval": self._interval,
            "scheduler_alert": {
                "check_failures": self.scheduler_check_failures,
                "notification_attempts": self._scheduler_notify_attempts,
                "notification_latched": self._scheduler_stale_notified or self._scheduler_notify_attempts >= 3,
                "stale_alert_undelivered": self.stale_alert_undelivered,
            },
            "agents": sessions,  # kept as "agents" for API compat
            "tmux_liveness": tmux_liveness,
            "login_walls": login_walls,
            "login_wall_incident": (
                {
                    "agents": list(incident.agents),
                    "uncertain_agents": list(incident.uncertain_agents),
                    "hold_agent": incident.hold_agent,
                    "hold_session_name": incident.hold_session_name,
                    "url_found": bool(incident.url),
                    "freeze_succeeded": incident.freeze_succeeded,
                    "freeze_error": incident.freeze_error,
                    "notification_latched": incident.notified,
                    "notification_attempts": incident.notification_attempts,
                }
                if incident is not None
                else None
            ),
        }
