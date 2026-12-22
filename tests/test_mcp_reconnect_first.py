"""A dead MCP bind is first repaired in the open pane, then by a relaunch (#1354).

Pane and transcript shapes below were recorded from Claude Code 2.1.355.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
import uvicorn
from mcp import ClientSession
from mcp.client.sse import sse_client
from mcp.client.streamable_http import streamablehttp_client

from pinky_daemon import shared_mcp, tmux_session
from pinky_daemon.api import create_api
from pinky_daemon.codex_tmux_session import CodexTmuxSession
from pinky_daemon.session_watchdog import (
    DEFAULT_MCP_RECOVER_MIN_INTERVAL,
    SessionWatchdog,
    WatchdogConfig,
    _AgentState,
)
from pinky_daemon.streaming_session import StreamingSessionConfig
from pinky_daemon.tmux_session import TmuxSession, _InflightMeta, _QueuedTurn
from pinky_daemon.tmux_transcript import TmuxTranscriptTailer
from pinky_daemon.transport_state import SessionState
from tests.test_session_watchdog import _conn_snap
from tests.test_tmux_session import _make_mock_tmux, _ok

RULE = "─" * 60
FOOTER = "  ⏵⏵ bypass permissions on (shift+tab to cycle)"


def composer(text="", footer=FOOTER, above="⏺ ok"):
    return "\n".join([above, "", RULE, f"❯\xa0{text}", RULE, footer, ""])


IDLE = composer()
MODAL = "\n".join(["❯ /mcp reconnect all", "▔" * 60, "  MCP servers", "  3 servers", "",
                   "  ✽ Reconnecting 3 MCP servers…"])
RECONNECTED = composer(above="❯ /mcp reconnect all\n  ⎿  Reconnected 3 of 3 MCP servers")
FAILED = composer(above="❯ /mcp reconnect all\n  ⎿  Reconnected 0 of 3 MCP servers "
                        "(3 still not connected · run /mcp to check)")
NOTHING_TO_DO = composer(above="❯ /mcp reconnect all\n  ⎿  No MCP servers need reconnecting")
PERMISSION = "\n".join([RULE, " Bash command", "", " Do you want to proceed?", " ❯ 1. Yes", "   2. No",
                        "", " tab to amend · esc to cancel"])
SPINNER = "✳ Tinkering… (12s)"


# ── Watchdog: when the rung runs and what follows it ──────────


class Harness:
    def __init__(self, outcome):
        self.outcome, self.epoch, self.events, self.alerts = outcome, "e1", [], []
        self.watchdog = SessionWatchdog(
            streaming_sessions_fn=dict,
            mcp_bind_status_fn=lambda name: {
                "checkable": True, "bound": False, "heartbeat_interval": 60, "gateway_epoch": self.epoch,
            },
            mcp_reconnect_fn=self.reconnect,
            mcp_recover_fn=self.relaunch,
            alert_fn=self.alert,
        )

    @contextlib.asynccontextmanager
    async def reconnect(self, name, session):
        self.events.append("reconnect")
        if isinstance(self.outcome, Exception):
            raise self.outcome
        yield self.outcome
        self.events.append("pane released")

    async def relaunch(self, name, label, reason, expected):
        self.events.append("relaunch")

    async def alert(self, name, message):
        self.alerts.append(message)

    async def evaluate(self, *, name="sample", state=None, now=10_000.0):
        state = state or _AgentState(mcp_unbound_since=now - 5_000)
        fired = await self.watchdog._evaluate_mcp_bind(
            _conn_snap(name), state, WatchdogConfig(mcp_recover=True), now)
        return fired, state


@pytest.mark.asyncio
async def test_a_reconnected_pane_is_not_relaunched(capsys):
    h = Harness(True)
    fired, state = await h.evaluate()
    assert fired is False
    assert h.events == ["reconnect", "pane released"]
    assert state.mcp_unbound_since == 0.0
    assert h.watchdog._last_mcp_recover_at == 0.0, "a repair in place spends no relaunch budget"
    assert h.alerts == []
    # Like the relaunch's own line, this does not depend on a logger's level.
    [line] = [line for line in capsys.readouterr().err.splitlines() if "MCP-recovered" in line]
    assert "sample/main" in line and "no relaunch" in line


@pytest.mark.asyncio
async def test_a_failed_reconnect_relaunches_while_the_pane_is_still_held():
    h = Harness(False)
    fired, _ = await h.evaluate()
    assert fired is True
    assert h.events == ["reconnect", "relaunch", "pane released"]
    assert h.watchdog._last_mcp_recover_at > 0
    assert len(h.alerts) == 1


@pytest.mark.asyncio
async def test_an_error_in_the_rung_falls_through_to_the_relaunch():
    h = Harness(RuntimeError("tmux went away"))
    fired, _ = await h.evaluate()
    assert fired is True
    assert h.events == ["reconnect", "relaunch"]


@pytest.mark.asyncio
async def test_the_rung_is_tried_once_per_agent_and_gateway_epoch():
    h = Harness(True)
    await h.evaluate()
    await h.evaluate(now=20_000.0)
    assert h.events == ["reconnect", "pane released", "relaunch"]
    h.events.clear()
    h.watchdog._last_mcp_recover_at = 0.0
    await h.evaluate(name="other", now=30_000.0)
    h.epoch = "e2"
    await h.evaluate(now=40_000.0)
    assert h.events == ["reconnect", "pane released"] * 2


@pytest.mark.asyncio
async def test_the_global_rate_limit_and_the_grace_come_before_the_rung():
    h = Harness(True)
    h.watchdog._last_mcp_recover_at = 10_000.0 - DEFAULT_MCP_RECOVER_MIN_INTERVAL + 1
    await h.evaluate()
    h.watchdog._last_mcp_recover_at = 0.0
    await h.evaluate(state=_AgentState(mcp_unbound_since=1.0, mcp_recovered_at=9_990.0))
    assert h.events == []


# ── Pane: what is typed, and when ─────────────────────────────


class Pane:
    """A pane whose screen the test sets; typing the command shows ``after``."""

    def __init__(self, screen=IDLE, after=RECONNECTED, frames=None):
        self.screen, self.after, self.frames = screen, after, frames
        self.typed, self.pasted_into = [], []
        self.on_command = lambda: None
        self.tmux = _make_mock_tmux()
        self.tmux.capture_pane = AsyncMock(side_effect=self._capture)
        self.tmux.send_keys = AsyncMock(side_effect=self._send_keys)
        self.tmux.paste_text = AsyncMock(side_effect=self._paste)

    async def _capture(self, **kwargs):
        if self.frames:
            self.screen = self.frames.pop(0)
        return SimpleNamespace(ok=True, stdout=self.screen, stderr="", returncode=0)

    async def _send_keys(self, text, *, enter=True):
        self.typed.append((text, enter))
        self.screen = self.after
        self.on_command()
        return _ok()

    async def _paste(self, text, *, enter=True, **kwargs):
        self.pasted_into.append((text, self.screen))
        return _ok()


@pytest.fixture
def fast(monkeypatch):
    monkeypatch.setattr(tmux_session, "_REPL_COMMAND_SETTLE_SEC", 0)
    monkeypatch.setattr(tmux_session, "_PANE_LIVENESS_SAMPLE_GAP_SEC", 0)
    monkeypatch.setattr(tmux_session, "_MCP_RECONNECT_POLL_SEC", 0.01)


def make_session(tmp_path, pane, *, cls=TmuxSession, version="2.1.284", **config):
    session = cls(
        StreamingSessionConfig(agent_name="sample", working_dir=str(tmp_path), **config),
        tmux_control=pane.tmux,
    )
    session._skip_wake_prompt_for_tests = True
    session._state_machine._state = SessionState.CONNECTED
    if version:
        session._on_transcript_entry({"type": "mode", "version": version})
    return session


def handshake(pane):
    """The gateway's view: this agent's client completes a handshake when the command runs."""
    seen = []
    pane.on_command = lambda: seen.append(time.time())
    return lambda since: any(at >= since for at in seen)


COMMAND = [("/mcp reconnect all", True)]


@pytest.mark.asyncio
async def test_an_idle_pane_reconnects_on_a_handshake_made_after_the_command(tmp_path, fast):
    pane = Pane()
    session = make_session(tmp_path, pane)
    async with session.reconnect_mcp(handshake(pane), window=1) as ok:
        assert ok is True
    assert pane.typed == COMMAND


@pytest.mark.asyncio
async def test_typing_alone_or_an_older_handshake_is_not_success(tmp_path, fast):
    pane = Pane(after=FAILED)
    session = make_session(tmp_path, pane)
    before = time.time()
    async with session.reconnect_mcp(lambda since: since <= before, window=0.05) as ok:
        assert ok is False
    assert pane.typed == COMMAND


@pytest.mark.parametrize("live", [True, False])
@pytest.mark.asyncio
async def test_nothing_to_reconnect_counts_only_with_a_live_session(tmp_path, fast, live):
    """The client may have come back by itself; then it opens no new session."""
    pane = Pane(after=NOTHING_TO_DO)
    session = make_session(tmp_path, pane)
    async with session.reconnect_mcp(lambda since: live and since == 0, window=0.05) as ok:
        assert ok is live


@pytest.mark.parametrize("screen", [
    composer("half a thought"),
    composer("first line\n  second line"),
    composer("\n  second line"),
    composer(footer=FOOTER + " · esc to interrupt"),
    PERMISSION,
    MODAL,
    composer().replace("❯\xa0", "!\xa0"),
    "",
], ids=["typed text", "two lines", "text on line two", "running", "permission", "dialog", "shell mode", "blank"])
@pytest.mark.asyncio
async def test_nothing_is_typed_unless_the_prompt_is_free(tmp_path, fast, screen):
    pane = Pane(screen=screen)
    session = make_session(tmp_path, pane)
    async with session.reconnect_mcp(lambda since: True, window=0.05) as ok:
        assert ok is False
    assert pane.typed == []


@pytest.mark.asyncio
async def test_nothing_is_typed_while_the_screen_is_moving(tmp_path, fast):
    pane = Pane(frames=[composer(above=SPINNER), composer(above=SPINNER.replace("12", "13"))])
    session = make_session(tmp_path, pane)
    async with session.reconnect_mcp(lambda since: True, window=0.05) as ok:
        assert ok is False
    assert pane.typed == []


@pytest.mark.parametrize("case", ["old cli", "unknown cli", "provider", "codex", "asleep", "turn in flight"])
@pytest.mark.asyncio
async def test_sessions_that_keep_the_relaunch_path(tmp_path, fast, case):
    pane = Pane()
    session = make_session(
        tmp_path, pane,
        cls=CodexTmuxSession if case == "codex" else TmuxSession,
        version={"old cli": "2.1.283", "unknown cli": ""}.get(case, "2.1.355"),
        provider_url="http://127.0.0.1:9" if case == "provider" else "",
    )
    if case == "asleep":
        session._state_machine._state = SessionState.IDLE_SLEEPING
    if case == "turn in flight":
        turn = _QueuedTurn(prompt="hi")
        session._inflight_metas.append(_InflightMeta(
            meta={}, completion_event=None, internal=False, dispatched_at=time.time(), turn=turn))
    async with session.reconnect_mcp(lambda since: True, window=0.05) as ok:
        assert ok is False
        if case in ("old cli", "unknown cli", "provider", "codex"):
            assert not session._mcp_reconnect_lock.locked(), "these relaunch exactly as before"
    assert pane.typed == []


@pytest.mark.asyncio
async def test_a_relaunch_forgets_the_cli_version(tmp_path):
    session = make_session(tmp_path, Pane(), version="2.1.355")
    session._state_machine._state = SessionState.UNINITIALIZED
    await session.connect()
    try:
        assert session._pane_cli_version == ""
    finally:
        await session.disconnect()


# ── A message that arrives meanwhile ──────────────────────────


async def until(condition, timeout=3.0):
    async with asyncio.timeout(timeout):
        while not condition():
            await asyncio.sleep(0.01)


@pytest.mark.asyncio
async def test_a_message_waits_until_the_dialog_has_closed(tmp_path, fast):
    """Claude Code drops text pasted into its reconnect dialog."""
    pane = Pane(after=MODAL)
    session = make_session(tmp_path, pane)
    ready = handshake(pane)
    worker = asyncio.create_task(session._message_worker())
    try:
        async def recover():
            async with session.reconnect_mcp(ready, window=2) as ok:
                return ok

        rung = asyncio.create_task(recover())
        await until(lambda: pane.typed)
        assert await session.send("arrived meanwhile", chat_id="1", message_id="m1")
        await asyncio.sleep(0.1)
        assert not rung.done() and pane.pasted_into == []
        pane.screen = RECONNECTED
        assert await rung is True
        await until(lambda: pane.pasted_into)
        await asyncio.sleep(0.05)
        assert pane.pasted_into == [("arrived meanwhile", RECONNECTED)]
    finally:
        worker.cancel()


@pytest.mark.asyncio
async def test_a_message_reaches_the_new_session_once_after_a_failed_reconnect(tmp_path, fast):
    pane = Pane()
    session = make_session(tmp_path, pane)
    session._state_machine._state = SessionState.UNINITIALIZED
    await session.connect()
    session._on_transcript_entry({"type": "mode", "version": "2.1.355"})
    pane.after = FAILED
    pane.typed.clear()
    try:
        async def message():
            await until(lambda: pane.typed)
            await session.send("arrived meanwhile", chat_id="1", message_id="m1")

        sender = asyncio.create_task(message())
        async with session.reconnect_mcp(lambda since: False, window=0.2) as ok:
            await sender
            await asyncio.sleep(0.05)  # the relaunch may have to wait for the lifecycle lock
            assert ok is False and pane.pasted_into == []
            assert session._inflight_turn is not None, "the worker already took it off the queue"

            def fresh_pane():
                pane.screen = "new session"

            await session.restart_transport(configure=fresh_pane)
            assert pane.pasted_into == []
        await until(lambda: pane.pasted_into)
        await asyncio.sleep(0.05)
        assert pane.pasted_into == [("arrived meanwhile", "new session")]
    finally:
        await session.disconnect()


@pytest.mark.asyncio
async def test_a_live_model_switch_is_not_blocked_during_the_relaunch(tmp_path, fast):
    """It can hold the agent's lifecycle lock, which the relaunch needs next."""
    session = make_session(tmp_path, Pane(after=FAILED))
    async with session.reconnect_mcp(lambda since: False, window=0.02) as ok:
        assert ok is False
        async with asyncio.timeout(1):
            await session.apply_model_live("claude-haiku-4-5")


@pytest.mark.asyncio
async def test_the_command_waits_for_a_live_model_switch_to_finish(tmp_path, fast):
    pane = Pane()
    session = make_session(tmp_path, pane)

    async def recover():
        async with session.reconnect_mcp(handshake(pane), window=1) as ok:
            return ok

    async with session._repl_control_lock:
        rung = asyncio.create_task(recover())
        await asyncio.sleep(0.05)
        assert pane.typed == []
    assert await rung is True


@pytest.mark.parametrize("turn", [
    _QueuedTurn(prompt="internal", internal=True, completion_event=asyncio.Event()),
    _QueuedTurn(prompt="partly pasted", pane_delivery_started=True),
], ids=["internal", "already pasting"])
@pytest.mark.asyncio
async def test_other_turns_in_hand_are_settled_as_before(tmp_path, fast, turn):
    session = make_session(tmp_path, Pane(after=FAILED))
    async with session.reconnect_mcp(lambda since: False, window=0.02):
        session._inflight_turn = turn
        await session.disconnect()
    assert session._inflight_turn is None and session._message_queue.empty()


# ── The command's own output is not a turn ────────────────────


@pytest.mark.asyncio
async def test_the_commands_transcript_rows_are_no_turn_reply_or_activity(tmp_path):
    replies = []

    async def reply(*args, **kwargs):
        replies.append(args)

    session = make_session(tmp_path, Pane())
    session._response_callback = reply
    path = tmp_path / "transcript.jsonl"
    path.write_text("")
    session._tailer = TmuxTranscriptTailer(
        transcript_path=path, on_turn_complete=session._handle_turn_complete,
        on_entry=session._on_transcript_entry,
    )
    before = {k: v for k, v in session.stats.items() if k != "state_entered_at"}
    last_active = session.last_active
    rows = [
        {"type": "file-history-snapshot"},
        *({"type": "user", "version": "2.1.355", "message": {"role": "user", "content": text}} for text in (
            "<local-command-caveat>The command below was run directly in Claude Code.</local-command-caveat>",
            "<command-name>/mcp</command-name>\n            <command-message>mcp</command-message>\n"
            "            <command-args>reconnect all</command-args>",
            "<local-command-stdout>Reconnected 3 of 3 MCP servers</local-command-stdout>",
        )),
    ]

    path.write_text("".join(json.dumps(row) + "\n" for row in rows))
    await session._tailer._read_and_dispatch()
    assert session._pane_cli_version == "2.1.355", "the rows were read"
    assert replies == []
    assert {k: v for k, v in session.stats.items() if k != "state_entered_at"} == before
    assert session.last_active == last_active


# ── Gateway: what proves that an agent's new session is bound ─


@contextlib.asynccontextmanager
async def gateway(**kwargs):
    manager = shared_mcp.SharedMcpManager(host="127.0.0.1", port=0, api_url="http://127.0.0.1:9", **kwargs)
    server = uvicorn.Server(uvicorn.Config(manager._create_app(), host="127.0.0.1", port=0, log_level="error"))
    # Through the signal handler, the SSE library would see this server exit and
    # then close the streams of every later server in the process.
    server.capture_signals = contextlib.nullcontext
    task = asyncio.create_task(server.serve())
    await until(lambda: server.started, 10)
    try:
        yield f"http://127.0.0.1:{server.servers[0].sockets[0].getsockname()[1]}/mcp"
    finally:
        server.should_exit = server.force_exit = True
        await task


@pytest.mark.parametrize(("transport", "connect"), [("sse", sse_client), ("http/mcp", streamablehttp_client)])
@pytest.mark.asyncio
async def test_an_agent_is_bound_from_its_handshake_until_its_client_leaves(transport, connect):
    async with gateway() as base:
        started = time.time()
        ready = shared_mcp.has_ready_session
        async with connect(f"{base}/self/{transport}", headers={"X-Agent-Name": "sample"}) as streams:
            async with ClientSession(*streams[:2]) as client:
                assert not ready("sample"), "a connection alone proves nothing"
                await client.initialize()
                await client.list_tools()
                assert ready("sample") and ready("sample", started)
                assert not ready("sample", time.time() + 1)
                assert not ready("other")
                assert shared_mcp.get_probe_status("sample")["bound"] is False
        await until(lambda: not ready("sample"))


@pytest.mark.parametrize(("mount", "headers"), [
    ("messaging", {"X-Agent-Name": "sample"}),
    ("self", {"X-Agent-Name": "sample", "X-Dream-Correlation": "d1"}),
])
@pytest.mark.asyncio
async def test_other_servers_and_dream_runs_do_not_prove_the_agents_bind(mount, headers):
    async with gateway() as base:
        async with sse_client(f"{base}/{mount}/sse", headers=headers) as streams:
            async with ClientSession(*streams) as client:
                await client.initialize()
                await client.list_tools()
                assert not shared_mcp.has_ready_session("sample")


@pytest.mark.asyncio
async def test_a_new_gateway_forgets_every_session():
    async with gateway() as base:
        async with sse_client(f"{base}/self/sse", headers={"X-Agent-Name": "sample"}) as streams:
            async with ClientSession(*streams) as client:
                await client.initialize()
                await client.list_tools()
                assert shared_mcp.has_ready_session("sample")
                shared_mcp.bump_gateway_epoch()
                assert not shared_mcp.has_ready_session("sample")


# ── Daemon wiring ─────────────────────────────────────────────


@pytest.mark.parametrize("ok", [True, False])
@pytest.mark.asyncio
async def test_the_daemon_marks_the_agent_bound_only_after_a_reconnect(tmp_path, ok):
    app = create_api(db_path=str(tmp_path / "test.db"), default_working_dir=str(tmp_path))
    shared_mcp.bump_gateway_epoch()

    @contextlib.asynccontextmanager
    async def reconnect_mcp(handshaken):
        assert handshaken(0.0) is False
        yield ok

    async with app.state.watchdog._mcp_reconnect_fn("sample", SimpleNamespace(reconnect_mcp=reconnect_mcp)) as result:
        assert result is ok
    assert shared_mcp.get_probe_status("sample")["bound"] is ok


@pytest.mark.asyncio
async def test_a_session_without_a_pane_keeps_the_relaunch_path(tmp_path):
    app = create_api(db_path=str(tmp_path / "test.db"), default_working_dir=str(tmp_path))
    async with app.state.watchdog._mcp_reconnect_fn("sample", SimpleNamespace()) as result:
        assert result is False
