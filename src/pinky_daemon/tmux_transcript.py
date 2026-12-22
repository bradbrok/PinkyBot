"""Tmux transcript tailer — response capture pipeline for ``TmuxSession``.

PR8b of the #486 sequence. Closes the response-capture gap left open by
PR8a (#495). Design proposal: ``docs/design/tmux-response-pipeline.md``.

## What this module does

Claude Code's interactive REPL appends one JSONL entry per event to
``~/.claude/projects/<encoded-cwd>/<session-id>.jsonl``. Inside that
stream are:

- ``{"type": "user", ...}`` — inbound prompt or tool result
- ``{"type": "assistant", "message": {"content": [...]}, ...}`` — one
  model API call's output. Multiple of these can appear inside a single
  conversational turn (tool-use loops).
- ``{"type": "system", "subtype": "stop_hook_summary", ...}`` — written
  by Claude Code itself after the configured ``Stop`` hooks complete.
  This is the authoritative turn-end marker.

``TmuxTranscriptTailer`` watches the file from a byte offset, accumulates
each assistant entry's text / thinking / tool_use blocks into a
``_TurnBuffer``, and fires ``on_turn_complete(TurnResponse)`` when it
sees a ``stop_hook_summary`` entry.

## Hybrid wake model

The tailer normally polls at ``_FALLBACK_POLL_SEC`` so it makes progress
even without external signals. ``wake()`` short-circuits the poll —
callers wire that to a ``Stop`` hook that POSTs to the daemon, giving
near-zero latency on turn-end while keeping the file as single source of
truth. See module docstring in ``tmux_session.py`` and the design doc
for the full rationale.

## Why this is its own module (not folded into TmuxSession)

Two reasons:

1. **Reuse.** Context-budget watchdog and conversation-store backfill
   both need to read the same transcripts. A standalone tailer is the
   shared primitive; ``TmuxSession`` is one consumer.
2. **Testability.** The tailer is a pure function of (file content, wake
   events) → callback invocations. Unit-testable without any tmux /
   claude / asyncio session setup.
"""

from __future__ import annotations

import asyncio
import inspect
import json
import os
import re
import sys
import time
from pathlib import Path
from typing import Awaitable, Callable

from pinky_daemon.isolated_files import open_owned_transcript
from pinky_daemon.turn_response import INTERRUPTED, TurnResponse


def _log(msg: str) -> None:
    print(msg, file=sys.stderr, flush=True)


# Fallback poll cadence when no external ``wake()`` arrives. Cheap — stat'ing
# a file is microseconds. Bounded so a missed Stop hook doesn't strand a
# response forever (worst case the user perceives this much latency).
_FALLBACK_POLL_SEC = 2.0

# Tight poll cadence used during an in-flight turn (between send_keys and the
# next stop_hook_summary). We want low latency here; the Stop-hook wake
# normally short-circuits this entirely, but if the hook is misconfigured we
# still want sub-second response. Bounded below by what stat()/read are happy
# to do on a hot file.
_ACTIVE_POLL_SEC = 0.2

# Retired-file discovery tolerates mtime granularity and small writer-clock skew.
_RETIRE_DISCOVERY_ALLOWANCE_SEC = 2.0

# Sentinel path used by ``_start_tailer`` when the transcript JSONL
# doesn't exist yet (cold-start). The tailer's ``read_once`` treats
# the non-existent file as "no data" and waits; once the SessionStart
# hook reports the real path, ``set_transcript_path`` swaps to it.
#
# Defined as a module-level constant (issue #563) so the placeholder→real
# transition can be detected reliably in ``TmuxSession.set_transcript_path``:
# the seek-to-byte-0 behavior only applies on that first transition, not
# on subsequent real→real swaps (compact-resume protected by #496).
_PLACEHOLDER_TRANSCRIPT_PATH = Path("/dev/null/no-transcript-yet")


def claude_project_slug(working_dir: str | Path) -> str:
    """Encode a working directory with the transcript discovery slug algorithm."""
    return re.sub(r"[^a-zA-Z0-9]", "-", str(working_dir))


# A freshly-bound transcript path may be reported before Claude Code creates
# the JSONL.  During that brief gap discovery keeps returning the previous
# session's stale file.  Keep the #291 guard, but rate-limit its operator log
# so active polling cannot flood the journal at 5 lines/second.
_STALE_DISCOVERY_LOG_INTERVAL_SEC = 30.0

# A SessionStart bind can legitimately precede Claude Code creating the JSONL:
# CC writes a session transcript lazily on its first turn.  Seconds of absence
# are normal; minutes of absence means the session has never taken a turn and
# receipt-backed delivery cannot make progress.  Report that distinct state
# once per bind so the transport can force a harmless turn to create the file.
_BOUND_PATH_MATERIALIZE_GRACE_SEC = 5 * 60

# Max bytes read per ``_read_and_dispatch`` invocation. Bounds memory if the
# transcript path ever points at something pathologically large (per
# Pushok's PR #496 round-1 Case 4a: the daemon endpoint's docstring claims
# path validation that the code doesn't actually enforce, so an attacker
# with a valid HMAC could point the tailer at /var/log/system.log and OOM
# the daemon via a single uncapped fh.read()). 10 MiB is generous for one
# turn's worth of transcript (typical turn = a few KB to a few hundred KB)
# while keeping single-read memory bounded. Excess data stays on disk and
# is picked up by the next loop iteration.
_MAX_READ_CHUNK_BYTES = 10 * 1024 * 1024


# ──────────────────────────────────────────────────────────────────────────
# _TurnBuffer — accumulates assistant content between stop_hook_summary
# boundaries
# ──────────────────────────────────────────────────────────────────────────


def _is_interrupt_row(entry: dict) -> bool:
    """True for the row Claude Code writes when the main turn is interrupted.

    A prompt that merely quotes the marker carries an ``origin`` or plain text.
    """
    if entry.get("type") != "user" or entry.get("isSidechain") or entry.get("origin"):
        return False
    message = entry.get("message")
    content = message.get("content") if isinstance(message, dict) else None
    return (
        isinstance(content, list)
        and len(content) == 1
        and isinstance(content[0], dict)
        and content[0].get("text") in (
            "[Request interrupted by user]", "[Request interrupted by user for tool use]",
        )
    )


class _TurnBuffer:
    """In-progress accumulator for one conversational turn.

    Fed one transcript entry at a time. ``feed`` returns True iff the
    entry was a ``stop_hook_summary`` or, with ``close_on_interrupt``, the
    interrupt row of an open turn (i.e. the turn is now over and the caller
    should ``drain()``). Otherwise the entry is either accumulated
    (assistant) or ignored (everything else).

    Drain resets the buffer for the next turn.
    """

    def __init__(self) -> None:
        self._text_blocks: list[str] = []
        self._thinking_blocks: list[str] = []
        self._tool_uses: list[dict] = []
        self._last_stop_reason: str = ""
        self._last_usage: dict = {}
        self._last_model: str = ""
        self._assistant_count: int = 0
        self._turn_started_at: float | None = None  # epoch seconds
        self._turn_ended_at: float | None = None
        # Monotonic counter bumped each time an assistant entry carries a
        # real usage block. Lets the tailer detect "this entry refreshed
        # the usage snapshot" without re-parsing the entry — the hook for
        # mid-turn context surfacing. Never reset by drain(): callers
        # compare before/after values, not absolutes.
        self._usage_seq: int = 0
        self.close_on_interrupt: bool = True
        self._interrupted: bool = False
        # ``promptId`` of the prompt whose turn has not ended yet.
        self.open_prompt_id: str = ""

    def feed(self, entry: dict) -> bool:
        """Process one transcript entry. Return True iff this closes a turn."""
        etype = entry.get("type", "")

        # Track wall-clock by harvesting the first usable timestamp.
        ts = _parse_ts(entry.get("timestamp", ""))
        if ts is not None and self._turn_started_at is None:
            self._turn_started_at = ts

        if etype == "assistant":
            self._consume_assistant(entry)
            return False
        if etype == "system" and entry.get("subtype") == "stop_hook_summary":
            self._turn_ended_at = ts
            return True
        if _is_interrupt_row(entry):
            self._interrupted = self.close_on_interrupt and bool(
                self.open_prompt_id or not self.is_empty
            )
            return self._interrupted
        if etype == "user" and not entry.get("isSidechain"):
            self.open_prompt_id = entry.get("promptId") or ""
        # user / attachment / queue-operation / ai-title / last-prompt — ignore.
        # These either don't carry response data (queue-op, ai-title) or are
        # inputs we don't echo back through the response callback.
        return False

    def _consume_assistant(self, entry: dict) -> None:
        msg = entry.get("message") or {}
        if not isinstance(msg, dict):
            return
        self._assistant_count += 1
        for block in msg.get("content") or []:
            if not isinstance(block, dict):
                continue
            btype = block.get("type")
            if btype == "text":
                txt = block.get("text") or ""
                if txt:
                    self._text_blocks.append(txt)
            elif btype == "thinking":
                txt = block.get("thinking") or ""
                if txt:
                    self._thinking_blocks.append(txt)
            elif btype == "tool_use":
                self._tool_uses.append({
                    "name": block.get("name", ""),
                    "input": block.get("input", {}),
                    "id": block.get("id", ""),
                })
            # tool_result blocks appear on user-role entries; we don't see
            # them here. Unknown block types are silently skipped — schema
            # drift defense per design doc Risk #1.
        # Last assistant entry wins for stop_reason / usage. Per turn,
        # the *final* assistant entry carries the user-visible stop_reason
        # (the in-loop ones tend to be tool_use); usage is cumulative
        # so the last one is the right snapshot.
        sr = msg.get("stop_reason")
        if sr:
            self._last_stop_reason = sr
        # Non-empty guard: synthetic/error rows can carry ``"usage": {}``
        # — letting that overwrite would erase the last real snapshot
        # right before drain() ships it in the TurnResponse.
        usage = msg.get("usage")
        if isinstance(usage, dict) and usage:
            self._last_usage = usage
            self._usage_seq += 1
        # Capture the model that produced this turn. The configured model
        # (``config.model``) can be empty when the agent relies on Claude
        # Code's default, so the transcript's own ``model`` field is the
        # authoritative per-turn source for cost pricing (#648). Synthetic
        # placeholder rows ("<synthetic>") carry no real usage, so prefer
        # the last entry that actually reported usage.
        model = msg.get("model")
        if model and model != "<synthetic>":
            self._last_model = model

    def drain(self, prevented_continuation: bool = False) -> TurnResponse:
        """Snapshot + reset for the next turn.

        An interrupted turn has no reply: its partial content is dropped.
        """
        duration_ms = 0
        if self._turn_started_at is not None and self._turn_ended_at is not None:
            duration_ms = max(0, int((self._turn_ended_at - self._turn_started_at) * 1000))

        resp = TurnResponse(
            text="\n".join(self._text_blocks),
            thinking="\n".join(self._thinking_blocks),
            tool_uses=list(self._tool_uses),
            stop_reason=self._last_stop_reason,
            usage=dict(self._last_usage),
            model=self._last_model,
            prevented_continuation=prevented_continuation,
            duration_ms=duration_ms,
            assistant_entry_count=self._assistant_count,
        )
        if self._interrupted:
            resp = TurnResponse(stop_reason=INTERRUPTED)

        self._text_blocks.clear()
        self._thinking_blocks.clear()
        self._tool_uses.clear()
        self._last_stop_reason = ""
        self._last_usage = {}
        self._last_model = ""
        self._assistant_count = 0
        self._turn_started_at = None
        self._turn_ended_at = None
        self._interrupted = False
        self.open_prompt_id = ""

        return resp

    @property
    def interrupted(self) -> bool:
        """True iff the entry that just closed the turn was its interrupt row."""
        return self._interrupted

    @property
    def usage_seq(self) -> int:
        """Bumped per assistant entry that carried a real usage block."""
        return self._usage_seq

    @property
    def last_usage(self) -> dict:
        """Most recent usage block seen this turn ({} after drain)."""
        return self._last_usage

    @property
    def is_empty(self) -> bool:
        """True iff nothing has been fed since the last drain.

        Useful for the tailer's catch-up path: if a stop_hook_summary
        appears and the buffer is empty (e.g. cold-start replay of an
        already-fired turn), the tailer can skip firing the callback to
        avoid emitting empty TurnResponses to the broker.
        """
        return self._assistant_count == 0 and not self._text_blocks


def _parse_ts(raw: str) -> float | None:
    """Parse an ISO8601 timestamp into epoch seconds. ``None`` on failure."""
    if not raw:
        return None
    # Claude Code uses Z-suffixed UTC ISO8601 (e.g. "2026-05-14T05:03:16.161Z").
    # Strip the trailing Z; the rest is fromisoformat-compatible on 3.11+.
    s = raw[:-1] if raw.endswith("Z") else raw
    try:
        import datetime as _dt
        return _dt.datetime.fromisoformat(s).replace(tzinfo=_dt.timezone.utc).timestamp()
    except (ValueError, TypeError):
        return None


# ──────────────────────────────────────────────────────────────────────────
# TmuxTranscriptTailer — file watcher + parser + dispatcher
# ──────────────────────────────────────────────────────────────────────────


# Callback type. Async so consumers (e.g. TmuxSession._handle_turn_complete)
# can do async work like awaiting the response_callback / cost_callback /
# conversation_store writes without forcing a sync bridge.
TurnCallback = Callable[[TurnResponse], Awaitable[None]]
EntryCallback = Callable[..., None]
_BoundEntryCallback = Callable[[dict, int, tuple[int, int]], None]


def _bind_entry_callback(
    callback: EntryCallback | None,
) -> _BoundEntryCallback | None:
    """Bind legacy entry-only or provenance-aware callback arity once."""
    if callback is None:
        return None
    try:
        inspect.signature(callback).bind(
            {},
            entry_offset=0,
            source_identity=(0, 0),
        )
    except (TypeError, ValueError):
        return lambda entry, _entry_offset, _source_identity: callback(entry)
    return lambda entry, entry_offset, source_identity: callback(
        entry,
        entry_offset=entry_offset,
        source_identity=source_identity,
    )


class TmuxTranscriptTailer:
    """Per-session tailer for a Claude Code JSONL transcript.

    Lifecycle:
    1. Constructor: configured with path + callback. No I/O yet.
    2. ``start()`` opens the file at the configured offset and spawns
       the background tail task. Idempotent.
    3. ``wake()`` is called from external Stop-hook handlers (or tests)
       to signal "new data available, read now."
    4. Background task loops: wait for wake_event OR poll timeout,
       read until EOF, feed entries to the buffer, fire callback on
       turn-complete.
    5. ``stop()`` cancels the task and closes the file handle.

    Offset can be persisted across daemon restarts to replay missed
    turns (or skipped, if the consumer prefers to re-resume from EOF).
    ``set_offset(0)`` re-reads the whole file from scratch — useful for
    backfill.
    """

    def __init__(
        self,
        transcript_path: Path,
        on_turn_complete: TurnCallback,
        *,
        agent_name: str = "",
        fallback_poll_sec: float = _FALLBACK_POLL_SEC,
        active_poll_sec: float = _ACTIVE_POLL_SEC,
        path_discovery: Callable[[], Path | None] | None = None,
        on_usage: Callable[[dict], None] | None = None,
        on_entry: EntryCallback | None = None,
        on_bound_path_wedge: Callable[[Path, float], None] | None = None,
        owned_projects: frozenset[Path] | None = None,
        discovery_floor: float = 0.0,
    ) -> None:
        self._path = Path(transcript_path)
        self._owned_projects = owned_projects
        self._ownership_rejection_logged = False
        # #291: wall-clock when ``_path`` was last bound via an explicit
        # ``set_transcript_path`` call. Starts at 0.0 — the "no real bind yet"
        # sentinel — so the self-heal mtime-floor (``_try_self_heal_repoint``)
        # is UNRESTRICTED at cold start: the placeholder→fresh discovery is
        # exactly what #515 is for, and at genuine cold start there is no live
        # session yet to clobber to (any pre-existing JSONL is bound directly by
        # ``_start_tailer`` and so already exists → self-heal never fires). The
        # floor engages the moment a real path is bound (below + the hook path):
        # from then on the self-heal refuses to repoint to any transcript OLDER
        # than the current bind — a stale previous-session file surfacing
        # because the freshly-bound JSONL hasn't hit disk yet. Re-stamped on
        # every real path change in ``set_transcript_path``.
        self._path_bound_at = 0.0
        # Discovery age is independent of the real-bind wedge clock.
        self._discovery_floor = discovery_floor
        self._on_turn_complete = on_turn_complete
        self._agent_name = agent_name or self._path.stem[:12]
        self._fallback_poll_sec = fallback_poll_sec
        self._active_poll_sec = active_poll_sec
        # #515 self-heal: when ``_path`` doesn't exist on a poll (e.g.
        # tailer still pinned to the placeholder because SessionStart
        # hook never fired), call ``path_discovery()``. If it returns a
        # Path, rebind via ``set_transcript_path(path, seek_to_start=True)``.
        # This makes the tailer correct without dependence on the
        # SessionStart hook firing at all. See ``TmuxSession._discover_transcript_path``.
        self._path_discovery = path_discovery
        self._on_bound_path_wedge = on_bound_path_wedge
        self._bound_path_ever_materialized = self._path.exists()
        self._bound_path_wedge_reported = False
        # Mid-turn usage hook: invoked (sync) with the usage dict every
        # time an assistant entry carries a fresh usage block — i.e. once
        # per API call inside the turn's tool loop, not just at turn end.
        # This is what keeps the context gauge live during long agentic
        # turns: before it, usage sat in the buffer until the closing
        # stop_hook_summary and the gauge showed the PREVIOUS turn's
        # value for the whole in-flight turn. Sync on purpose — an await
        # here would add a mid-chunk suspension point and reopen the
        # transcript-swap race that ``_swap_generation`` guards around
        # turn callbacks.
        self._on_usage = on_usage
        # Raw-entry hook used by TmuxSession to observe prompt acceptance.
        # Sync so reading a chunk has no new suspension point.
        self._on_entry = _bind_entry_callback(on_entry)

        self._offset: int = 0
        # Bumped by every path-changing ``set_transcript_path``. Lets
        # ``_read_and_dispatch`` detect a concurrent swap that landed
        # while it was parked in an awaited turn callback, so it can
        # discard the rest of the old file's chunk instead of feeding it
        # into the freshly-drained buffer and adding the old chunk's
        # byte length to the NEW file's offset.
        self._swap_generation: int = 0
        self._buffer = _TurnBuffer()
        self._wake_event = asyncio.Event()
        self._task: asyncio.Task | None = None
        self._stopped = False
        self._last_stale_discovery_log_at = 0.0
        self._stats = {
            "turns_fired": 0,
            "lines_read": 0,
            "parse_errors": 0,
            "callback_errors": 0,
            "rotations": 0,
            # #515 self-heal: count successful discoveries so we can
            # surface "the tailer fell back to mtime-scan N times" in
            # diagnostics.
            "self_heal_repoints": 0,
            # #291: count self-heal discoveries we REFUSED because the
            # candidate predated the current bind (the stale-clobber guard).
            "self_heal_stale_skips": 0,
            # #984: real binds that stayed absent past the bounded grace.
            "bound_path_wedges": 0,
            # Mid-turn usage callbacks fired (one per assistant entry
            # that carried a fresh usage block).
            "usage_events": 0,
        }
        # ``_active`` flips True after we see a user entry but before we see
        # the closing stop_hook_summary. Drives the tighter poll cadence so
        # we minimise the perceived round-trip latency.
        self._active: bool = False

    # ── External API ────────────────────────────────────────────────────

    @property
    def offset(self) -> int:
        """Current byte offset. Persist this across restarts to resume."""
        return self._offset

    @property
    def transcript_path(self) -> Path:
        return self._path

    @property
    def stats(self) -> dict:
        return {
            **self._stats,
            "offset": self._offset,
            "buffer_empty": self._buffer.is_empty,
            "active": self._active,
            "running": self._task is not None and not self._task.done(),
        }

    def set_offset(self, offset: int) -> None:
        """Override the offset (e.g. for backfill or post-restart resume).

        Safe to call before ``start()``. After start, the next read uses
        the new offset.
        """
        self._offset = max(0, offset)

    @property
    def open_prompt_id(self) -> str:
        """``promptId`` of the prompt whose turn is still open ("" if none)."""
        return self._buffer.open_prompt_id

    def set_close_on_interrupt(self, enabled: bool) -> None:
        self._buffer.close_on_interrupt = enabled

    def set_owned_projects(self, projects: frozenset[Path]) -> None:
        self._owned_projects = projects
        self._ownership_rejection_logged = False

    @property
    def discovery_floor(self) -> float:
        """Retirement wall time for discovery; zero after an accepted bind."""
        return self._discovery_floor

    def set_discovery_floor(self, floor: float) -> None:
        """Scope discovery age to the current launch without changing its binding."""
        self._discovery_floor = floor

    def retire_binding(self, placeholder: Path, *, discovery_floor: float | None = None) -> None:
        """Discard the retired conversation before a fresh process is created."""
        self._path = Path(placeholder)
        self._path_bound_at = 0.0
        self._discovery_floor = time.time() if discovery_floor is None else discovery_floor
        self._bound_path_ever_materialized = False
        self._bound_path_wedge_reported = False
        self._ownership_rejection_logged = False
        self._swap_generation += 1
        self._offset = 0
        self._buffer.drain()
        self._active = False
        self._wake_event.set()

    def set_transcript_path(
        self, path: Path, *, seek_to_start: bool = False,
    ) -> None:
        """Swap the watched file. Used by the SessionStart hook to
        repoint the tailer at the canonical transcript Claude Code is
        writing to, and by the #515 self-heal mtime-scan when the
        SessionStart hook never fires.

        Seeks to end-of-file by default — Pushok's PR #496 round-1
        Case 3 fix. The previous design unconditionally reset offset to
        0, which was safe ONLY under the contract that SessionStart
        fires before any turns. If that contract is ever violated
        (compact-resume swap, daemon-restart mid-session re-fire,
        misconfigured test fixture, late-arriving hook on a session
        that already produced turns), reading from 0 would re-fire
        every historical turn's ``response_callback`` — reply-spam to
        every chat that ever talked to this agent.

        Seek-to-EOF gives the same offset==0 for a fresh file
        (size == 0) and bounds the replay risk for non-fresh.

        ``seek_to_start=True`` overrides the default and seeks to byte
        0. The self-heal discovery path uses this when transitioning
        from a placeholder (non-existent file) to a freshly-discovered
        transcript: in that case the daemon has never read any bytes
        for this session, the JSONL was created seconds ago specifically
        for this cold-start, and we want every entry from byte 0
        forward. The reply-spam risk applies to long-lived transcripts
        with prior turns, not to fresh-discovery files.

        Callers that want backfill semantics (re-read the whole file)
        can call ``set_offset(0)`` after this method — that's what the
        backfill code path is for and it's an explicit choice rather
        than an accidental side effect. ``seek_to_start`` is the
        in-method shorthand for the discovery case.

        Pushok's PR #496 round-2 Case 2': also drain the in-memory turn
        buffer. The buffer accumulates assistant entries between
        ``stop_hook_summary`` markers, so a session that was killed
        mid-turn (e.g. force_restart) can leave partial text in the
        buffer. If we swap to a new session's transcript without
        draining, the next ``stop_hook_summary`` we read would surface
        ``old_session_text + new_session_text`` as a single response,
        leaking dead-session content into the new session's first reply.
        Silent drain — no callback (we're not at a turn boundary, just
        discarding partial state, symmetric with the truncation/rotation
        path in ``_read_and_dispatch``).
        """
        if Path(path) == _PLACEHOLDER_TRANSCRIPT_PATH:
            return
        if Path(path) != self._path:
            self._path = Path(path)
            self._ownership_rejection_logged = False
            # #291: re-stamp the bind clock on every real path change so the
            # self-heal floor measures staleness against THIS bind, not a
            # stale construction-time value — the tailer instance is retained
            # across ``force_restart`` respawns, so a fresh launch rebinds
            # through here and must reset the floor.
            self._path_bound_at = time.time()
            self._bound_path_ever_materialized = self._path.exists()
            self._bound_path_wedge_reported = False
            self._swap_generation += 1
            if seek_to_start:
                self._offset = 0
            else:
                try:
                    self._offset = self._path.stat().st_size if self._path.exists() else 0
                except OSError:
                    self._offset = 0
            self._buffer.drain()
            self._stats["rotations"] += 1
            self._wake_event.set()
        elif self._path_bound_at == 0.0:
            self._path_bound_at = time.time()
            self._bound_path_ever_materialized = self._path.exists()
            self._bound_path_wedge_reported = False
        if self._path_bound_at != 0.0:
            self._discovery_floor = 0.0

    def wake(self) -> None:
        """Signal the tail loop that new data is available now.

        Idempotent — multiple wakes between reads coalesce into one
        read. Safe to call before ``start()`` (the next read will pick
        up the latched event).
        """
        self._wake_event.set()

    def drain_buffer(self) -> None:
        """Discard any in-progress turn state.

        Public counterpart of ``self._buffer.drain()`` for lifecycle
        callers (notably ``TmuxSession._stop_tailer``). Murzik's PR #496
        round-3 finding (Case 2''): the round-2 drain inside
        ``set_transcript_path`` only fires when the path actually
        changes. ``claude --continue`` after ``force_restart`` resumes
        the same JSONL path, so the path-equality guard skips the drain
        and partial assistant text from the killed session survives
        across the lifecycle restart.

        ``_stop_tailer`` is the single semantic "session ended"
        boundary that handles both the new-path and same-path cases.
        Silent drain — no callback (we're not at a turn boundary,
        just discarding stale state).
        """
        self._buffer.drain()

    async def start(self) -> None:
        """Begin tailing in the background. Idempotent."""
        if self._task is not None and not self._task.done():
            return
        self._stopped = False
        self._task = asyncio.create_task(
            self._tail_loop(), name=f"tmux_tailer:{self._agent_name}"
        )

    async def stop(self) -> None:
        """Cancel the background task. Idempotent."""
        self._stopped = True
        self._wake_event.set()  # wake the loop so it can see _stopped
        if self._task is not None:
            self._task.cancel()
            try:
                await self._task
            except (asyncio.CancelledError, Exception):
                # Cancellation is expected and any other failure during
                # shutdown is logged-and-swallowed — we're tearing down,
                # not a programmable failure mode for callers to handle.
                pass
            self._task = None

    async def read_once(self) -> int:
        """Read up to EOF, feed entries, fire callbacks. Returns number
        of new bytes consumed.

        Exposed for tests and for callers that want synchronous control
        (e.g. force a flush before recording state).
        """
        return await self._read_and_dispatch()

    def mark_active(self) -> None:
        """Hint to the tailer that a turn is in flight. Switches to the
        tighter poll cadence until the next stop_hook_summary fires.

        TmuxSession calls this from ``_deliver_turn`` after ``send-keys``
        returns.

        Note (Pushok's PR #496 round-1 Case 4b): there's a benign
        ordering race between ``mark_active()`` (sets True, called by
        the worker) and the False-flip inside ``_read_and_dispatch``
        (called by the tail loop on stop_hook_summary). If the worker
        dispatches turn N+1 before the tailer has flipped False for
        turn N, the True-set may race a False-flip and end up at the
        fallback cadence during an in-flight turn. Latency-only, not
        correctness — CPython bool stores are atomic so no torn state.
        Stop-hook wake() short-circuits the slower cadence anyway.
        Not worth a lock.
        """
        self._active = True
        self._wake_event.set()

    # ── Internals ───────────────────────────────────────────────────────

    async def _tail_loop(self) -> None:
        """Main loop: wait for wake OR poll timeout, then read+dispatch."""
        while not self._stopped:
            cadence = self._active_poll_sec if self._active else self._fallback_poll_sec
            try:
                await asyncio.wait_for(self._wake_event.wait(), timeout=cadence)
            except asyncio.TimeoutError:
                # Timeout is the normal "no wake fired — proceed to poll"
                # path; not an error. Used as control flow.
                pass
            self._wake_event.clear()
            if self._stopped:
                return
            # #515 self-heal: if the path doesn't exist and a discovery
            # callback is configured, try to find the real transcript
            # via mtime-scan and rebind. Removes the SessionStart-hook
            # dependency from the correctness path — even if the hook
            # never fires (e.g. PINKY_SESSION_SECRET stripped by tmux,
            # hook script removed, claude-code internals changed), the
            # tailer reaches the real transcript on its own.
            self._try_self_heal_repoint()
            try:
                await self._read_and_dispatch()
            except Exception as e:  # defensive — never crash the loop
                self._stats["parse_errors"] += 1
                _log(
                    f"tmux_tailer[{self._agent_name}]: read loop error "
                    f"({type(e).__name__}: {e}); continuing"
                )

    def _try_self_heal_repoint(self) -> None:
        """If the watched path doesn't exist and we have a discovery
        callback, scan for the real transcript and rebind.

        Called from ``_tail_loop`` once per poll tick. Cheap when there
        is no discovery callback (early return) and when the path
        exists (single stat). Discovery itself (an ``os.scandir`` over
        the project dir) is the dominant cost, only paid when the path
        is missing.

        Errors are swallowed and logged — a transient filesystem hiccup
        during discovery must never crash the tail loop. The next poll
        tick retries.
        """
        if self._path.exists():
            self._bound_path_ever_materialized = True
            return
        self._report_bound_path_wedge_if_due()
        if self._path_discovery is None:
            return
        try:
            discovered = self._path_discovery()
        except Exception as e:
            _log(
                f"tmux_tailer[{self._agent_name}]: path_discovery raised "
                f"({type(e).__name__}: {e}); will retry next tick"
            )
            return
        if discovered is None:
            return
        if Path(discovered) == self._path:
            return
        # #291: never repoint to a transcript whose mtime PREDATES the current
        # bind. The SessionStart hook can bind a new JSONL before it reaches
        # disk. Fresh-launch discovery excludes the pre-launch snapshot, but
        # continue launches and adopted panes have an empty snapshot. Keep
        # this independent guard so an older transcript cannot steal their
        # missing bind and leave the tailer watching a frozen file.
        # The freshly-bound session's own JSONL, once it materialises, has
        # mtime >= the bind; a strictly-older file is always a previous session
        # and never a valid heal target. Strict ``<`` (no slack): the stale
        # candidate is often the *immediately* preceding session, whose last
        # write can be only seconds before the new bind — any positive slack
        # would re-admit it. Fail-safe: if the candidate's mtime can't be read,
        # skip rather than risk the clobber.
        try:
            discovered_mtime = Path(discovered).stat().st_mtime
        except OSError:
            return
        discovery_floor = max(
            self._path_bound_at, self._discovery_floor - _RETIRE_DISCOVERY_ALLOWANCE_SEC,
        )
        if discovered_mtime < discovery_floor:
            monotonic_now = time.monotonic()
            if (
                self._last_stale_discovery_log_at == 0.0
                or monotonic_now - self._last_stale_discovery_log_at
                >= _STALE_DISCOVERY_LOG_INTERVAL_SEC
            ):
                _log(
                    f"tmux_tailer[{self._agent_name}]: self-heal SKIP stale "
                    f"discovery {discovered} (mtime {discovered_mtime:.0f} "
                    f"predates floor {discovery_floor:.0f}) — awaiting "
                    f"bound path to materialise (#291)"
                )
                self._last_stale_discovery_log_at = monotonic_now
            self._stats["self_heal_stale_skips"] += 1
            return
        _log(
            f"tmux_tailer[{self._agent_name}]: self-heal repointing "
            f"{self._path} → {discovered} (placeholder/missing path "
            f"resolved via mtime-scan)"
        )
        # ``seek_to_start=True``: this is the placeholder→real
        # transition. The discovered file was just created for this
        # cold-start session; we want every entry from byte 0. The
        # reply-spam risk that motivated default-seek-to-EOF applies
        # to long-lived transcripts with prior turns, not to fresh
        # discovery on cold-start where no bytes have been read yet.
        self.set_transcript_path(Path(discovered), seek_to_start=True)
        self._stats["self_heal_repoints"] += 1

    def _report_bound_path_wedge_if_due(self) -> None:
        """Report one never-materialized real bind after its grace expires.

        This is deliberately independent of self-heal discovery.  #291 must
        keep refusing an older transcript, and discovery may return ``None``;
        neither condition changes the fact that a real bound path has never
        existed and therefore cannot provide delivery receipts.
        """
        if (
            self._path_bound_at <= 0
            or self._bound_path_ever_materialized
            or self._bound_path_wedge_reported
        ):
            return
        bind_age = max(0.0, time.time() - self._path_bound_at)
        if bind_age < _BOUND_PATH_MATERIALIZE_GRACE_SEC:
            return

        self._bound_path_wedge_reported = True
        self._stats["bound_path_wedges"] += 1
        _log(
            f"tmux_tailer[{self._agent_name}]: BOUND_PATH_NEVER_MATERIALIZED "
            f"path={self._path} bind_age_s={bind_age:.1f}; requesting "
            "transcript-initialization turn (#984)"
        )
        if self._on_bound_path_wedge is None:
            return
        try:
            self._on_bound_path_wedge(self._path, bind_age)
        except Exception as e:
            _log(
                f"tmux_tailer[{self._agent_name}]: bound-path wedge callback "
                f"raised ({type(e).__name__}: {e})"
            )

    async def _read_and_dispatch(self) -> int:
        """Read from ``_offset`` to EOF, feed each JSONL entry, fire
        ``on_turn_complete`` per stop_hook_summary.

        Returns number of bytes consumed. Zero if file doesn't exist yet
        (cold start before claude has written anything).
        """
        if not self._path.exists():
            return 0
        # Snapshot for the mid-chunk swap check below. The only awaits in
        # this method are the turn callbacks; everything else is sync, so
        # a concurrent ``set_transcript_path`` can only land while a
        # callback is in flight.
        generation = self._swap_generation

        bytes_read = 0
        # Read bytes so offsets stay exact across UTF-8 and the opened
        # descriptor can authoritatively identify every delivered row. Buffer
        # may contain a partial trailing line if Claude Code is mid-write; we
        # only advance offset by complete lines.
        #
        # ``_MAX_READ_CHUNK_BYTES`` caps single-read memory so a pathological
        # transcript path (or attacker-pointed file via the path-update
        # endpoint) can't OOM the daemon. If more data remains after the
        # cap, the wake_event is re-armed below so the next loop iteration
        # picks it up — slower but bounded.
        try:
            if self._owned_projects is None:
                handle = self._path.open("rb")
            else:
                handle = open_owned_transcript(
                    self._path, lambda opened: opened.parent in self._owned_projects,
                )
                if handle is None:
                    raise OSError("opened transcript is outside the caller's project directory")
        except FileNotFoundError:
            return 0
        except OSError as error:
            if self._owned_projects is None:
                raise
            if not self._ownership_rejection_logged:
                _log(f"tmux_tailer[{self._agent_name}]: transcript ownership rejected: {error}")
                self._ownership_rejection_logged = True
            return 0
        with handle as fh:
            opened = os.fstat(fh.fileno())
            source_identity = (opened.st_dev, opened.st_ino)
            size = opened.st_size
            self._bound_path_ever_materialized = True
            if size < self._offset:
                # File truncated or rotated underneath us. Reset to 0 and
                # replay; downstream consumers should be idempotent against
                # repeat turns, but in practice the buffer is empty on
                # rotation so this just rebuilds state from scratch.
                _log(
                    f"tmux_tailer[{self._agent_name}]: file shrank "
                    f"({size} < {self._offset}); resetting to 0"
                )
                self._offset = 0
                self._buffer.drain()  # discard partial state
                self._stats["rotations"] += 1

            if size == self._offset:
                return 0

            fh.seek(self._offset)
            chunk = fh.read(_MAX_READ_CHUNK_BYTES)
            more_pending = (size - self._offset) > _MAX_READ_CHUNK_BYTES
            # Split into lines manually so we can detect a partial trailing
            # line (no trailing newline → don't consume).
            if not chunk:
                return 0
            if chunk.endswith(b"\n"):
                complete = chunk
                partial = b""
            else:
                last_nl = chunk.rfind(b"\n")
                if last_nl == -1:
                    # No complete line yet. Don't advance offset.
                    return 0
                complete = chunk[: last_nl + 1]
                partial = chunk[last_nl + 1:]

            for line in complete.split(b"\n")[:-1]:
                entry_offset = self._offset + bytes_read
                bytes_read += len(line) + 1
                if not line.strip():
                    continue
                self._stats["lines_read"] += 1
                try:
                    entry = json.loads(line.decode("utf-8", errors="replace"))
                except json.JSONDecodeError:
                    self._stats["parse_errors"] += 1
                    _log(
                        f"tmux_tailer[{self._agent_name}]: skipping malformed "
                        f"JSON at offset {entry_offset}"
                    )
                    continue

                if self._on_entry is not None:
                    try:
                        self._on_entry(
                            dict(entry),
                            entry_offset,
                            source_identity,
                        )
                    except Exception as e:
                        self._stats["callback_errors"] += 1
                        _log(
                            f"tmux_tailer[{self._agent_name}]: on_entry raised "
                            f"({type(e).__name__}: {e}); continuing"
                        )

                closes_turn = False
                prevented = False
                usage_seq_before = self._buffer.usage_seq
                try:
                    closes_turn = self._buffer.feed(entry)
                    if closes_turn:
                        prevented = bool(entry.get("preventedContinuation", False))
                except Exception as e:
                    self._stats["parse_errors"] += 1
                    _log(
                        f"tmux_tailer[{self._agent_name}]: feed raised "
                        f"({type(e).__name__}: {e}); skipping entry"
                    )

                # Mid-turn context surfacing: this entry refreshed the
                # usage snapshot — hand it to the consumer NOW rather
                # than letting it age in the buffer until turn end.
                # Copy so the consumer can't mutate buffer state.
                if (
                    self._on_usage is not None
                    and self._buffer.usage_seq != usage_seq_before
                ):
                    self._stats["usage_events"] += 1
                    try:
                        self._on_usage(dict(self._buffer.last_usage))
                    except Exception as e:
                        self._stats["callback_errors"] += 1
                        _log(
                            f"tmux_tailer[{self._agent_name}]: on_usage raised "
                            f"({type(e).__name__}: {e}); continuing"
                        )

                if closes_turn and (self._buffer.interrupted or not self._buffer.is_empty):
                    response = self._buffer.drain(prevented_continuation=prevented)
                    self._active = False
                    self._stats["turns_fired"] += 1
                    await self._safe_callback(response)
                    if self._swap_generation != generation:
                        # ``set_transcript_path`` swapped the watched file
                        # while the callback was awaited. The rest of this
                        # chunk belongs to the OLD file and ``_offset`` now
                        # refers to the NEW one: feeding more lines would
                        # repollute the drained buffer (#496 Case 2 leak)
                        # and the offset advance below would corrupt the
                        # new file's position. Discard and return; the
                        # swap already armed the wake event.
                        return bytes_read
                elif closes_turn:
                    # Cold-start replay: stop_hook_summary appeared but the
                    # buffer is empty (we entered mid-transcript). Drain
                    # silently to clear ts state; don't fire.
                    self._buffer.drain(prevented_continuation=prevented)
                    self._active = False

            # Advance past complete lines only. Partial line stays in the
            # file and we'll re-read it next loop.
            self._offset += len(complete)
            # ``partial`` is dropped intentionally — next read picks it up.
            _ = partial

        # If the size cap forced us to stop short of EOF, re-arm the wake
        # event so the next loop iteration picks up the remainder
        # immediately rather than waiting for the poll cadence.
        if more_pending:
            self._wake_event.set()

        return bytes_read

    async def _safe_callback(self, response: TurnResponse) -> None:
        """Invoke ``on_turn_complete`` swallowing any callback exception.

        A misbehaving callback should not strand the tailer. We log and
        increment a stat so behavior is visible.
        """
        try:
            result = self._on_turn_complete(response)
            if asyncio.iscoroutine(result):
                await result
        except Exception as e:
            self._stats["callback_errors"] += 1
            _log(
                f"tmux_tailer[{self._agent_name}]: on_turn_complete raised "
                f"({type(e).__name__}: {e}); continuing"
            )


__all__ = [
    "TmuxTranscriptTailer",
    "TurnResponse",
]
