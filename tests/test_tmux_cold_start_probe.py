"""Only the pre-launch probe may wait for a tmux server to finish starting."""

import asyncio
from unittest.mock import AsyncMock, Mock

import pytest

from pinky_daemon import api, tmux_session
from pinky_daemon.api import create_api
from pinky_daemon.codex_tmux_session import CodexTmuxSession
from pinky_daemon.streaming_session import StreamingSessionConfig
from pinky_daemon.tmux_session import TmuxCommandResult, _TmuxControl
from pinky_daemon.transport_state import SessionState

MISSING = TmuxCommandResult(1, "", "can't find session: target\n")
EMPTY = TmuxCommandResult(0, "", "")
OTHER = TmuxCommandResult(0, "other\n", "")


def _stub_launch(session):
    session._skip_wake_prompt_for_tests = True
    session._prepare_tmux_spawn = Mock()
    session._build_claude_cmd = Mock(return_value="true")
    session._build_repl_env = Mock(return_value={})
    session._start_tailer = AsyncMock()


@pytest.fixture
def boot(tmp_path, monkeypatch):
    socket = tmp_path / "socket"
    socket.touch()
    control = _TmuxControl("target", socket_path=str(socket))
    control._run = AsyncMock()
    control.new_session = AsyncMock(return_value=TmuxCommandResult(0, "", ""))
    control.kill_session = AsyncMock()
    session = CodexTmuxSession(
        StreamingSessionConfig(agent_name="sample", working_dir=str(tmp_path)),
        tmux_control=control,
    )
    _stub_launch(session)
    monkeypatch.setattr(tmux_session, "_seed_claude_trust_file", lambda *_: False)
    sleep = AsyncMock()
    monkeypatch.setattr(tmux_session, "_async_sleep", sleep)
    return session, control, sleep


@pytest.fixture
async def startup(boot, tmp_path, monkeypatch):
    other, control, _ = boot
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(api, "SHARED_MCP_ENABLED", False)
    monkeypatch.setenv("PINKY_MCP_READINESS_CAP_SEC", "0")
    monkeypatch.setenv("PINKY_LOG_ROTATION", "off")
    app = create_api(db_path=str(tmp_path / "test.db"), default_working_dir=str(tmp_path))
    app.state.agents.register(
        "sample", runtime="codex_cli", transport="tmux", working_dir=str(tmp_path),
    )
    app.state.agents.set_main_agent("sample")
    app.state.agents.set_owner_notification_destinations([{
        "platform": "slack", "account_id": "workspace", "conversation_id": "inbox",
        "principal_id": "owner",
    }])
    send = AsyncMock(return_value={"sent": True})
    monkeypatch.setattr(app.state.broker, "_send_callback", send)
    sessions = []
    initialize = CodexTmuxSession.__init__

    def init(session, *args, **kwargs):
        initialize(session, *args, tmux_control=control, **kwargs)
        _stub_launch(session)
        sessions.append(session)

    monkeypatch.setattr(CodexTmuxSession, "__init__", init)
    try:
        yield app, sessions, send
    finally:
        for session in [*sessions, other]:
            if session.state == SessionState.CONNECTED:
                await session.disconnect(kill_tmux=False)
        app.state.agents.close()


async def test_cold_start_waits_for_verified_absence(boot, capsys):
    session, control, sleep = boot
    control._run.side_effect = [MISSING, EMPTY, MISSING, OTHER, TmuxCommandResult(0, "", "")]
    try:
        await session.connect()
        assert session.state == SessionState.CONNECTED
        assert [call.args[0] for call in control._run.await_args_list] == [
            "has-session", "list-sessions", "has-session", "list-sessions", "has-session",
        ]
        assert sleep.await_args_list[0].args[0] > 0
        control.new_session.assert_awaited_once()
        control.kill_session.assert_not_awaited()
        assert "ERROR" not in capsys.readouterr().err
    finally:
        await session.disconnect(kill_tmux=False)


async def test_persistent_ambiguity_fails_boot_once(boot, capsys):
    session, control, sleep = boot
    control._run.side_effect = [MISSING, EMPTY] * 3
    with pytest.raises(RuntimeError, match="without verified absence") as failure:
        await session.connect()
    assert session.state == SessionState.DEAD
    assert [call.args[0] for call in control._run.await_args_list] == [
        "has-session", "list-sessions",
    ] * 3
    delays = [call.args[0] for call in sleep.await_args_list]
    assert len(delays) == 2 and 0 < delays[0] < delays[1] and sum(delays) == 5
    session._prepare_tmux_spawn.assert_not_called()
    control.new_session.assert_not_awaited()
    control.kill_session.assert_not_awaited()
    errors = [line for line in capsys.readouterr().err.splitlines() if "ERROR" in line]
    assert len(errors) == 1
    assert session.agent_name in errors[0] and str(failure.value) in errors[0]


async def test_empty_listing_still_raises_for_running_session(boot, tmp_path):
    session, control, sleep = boot
    session._state_machine._state = SessionState.CONNECTED
    control._run.side_effect = [MISSING, EMPTY]
    app = create_api(db_path=str(tmp_path / "test.db"), default_working_dir=str(tmp_path))
    try:
        app.state.agents.register(
            session.agent_name, runtime="codex_cli", transport="tmux", working_dir=str(tmp_path),
        )
        with pytest.raises(RuntimeError, match="without verified absence"):
            await app.state.watchdog._tmux_liveness_fn(session.agent_name, "main", session)
        assert session.state == SessionState.CONNECTED
        assert control._run.await_count == 2
        sleep.assert_not_awaited()
    finally:
        app.state.agents.close()


@pytest.mark.parametrize("fenced,retry", [(False, 1), (False, 2), (True, 1)])
async def test_pane_created_during_backoff_survives(startup, boot, monkeypatch, capsys, fenced, retry):
    app, sessions, send = startup
    other, control, sleep = boot
    if fenced:
        monkeypatch.setenv("PINKY_RESUME_FAILSAFE", "1")
    waiting, resume = asyncio.Event(), asyncio.Event()

    async def pause(delay):
        if delay == (1 if retry == 1 else 4):
            waiting.set()
            await resume.wait()

    sleep.side_effect = pause
    # The first candidate sees empty listings. The second sees verified
    # absence, launches, and passes its post-launch check before the retry.
    ok = TmuxCommandResult(0, "", "")
    control._run.side_effect = [MISSING, EMPTY] * retry + [MISSING, OTHER, ok, ok, ok]
    control.kill_session.return_value = ok
    broker = app.state.broker
    first = asyncio.create_task(broker._ensure_session_callback("sample"))
    try:
        await asyncio.wait_for(waiting.wait(), 5)
        if fenced:
            # The API serializes creates here. Start an independent owner.
            await other.connect()
        else:
            create = next(
                r.endpoint for r in app.routes
                if r.path == "/agents/{name}/streaming-sessions" and "POST" in r.methods
            )
            await create(name="sample")
            other = broker._streaming["sample"]["main"]
        assert other is not sessions[0] and other.state == SessionState.CONNECTED
        resume.set()
        outcome, = await asyncio.gather(first, return_exceptions=True)
        control.kill_session.assert_not_awaited()
        control.new_session.assert_awaited_once()
        assert isinstance(outcome, RuntimeError)
        assert sessions[0].state == SessionState.DEAD and other.state == SessionState.CONNECTED
        assert await other._tmux.has_session()
        if not fenced:
            assert broker._streaming["sample"]["main"] is other
        assert capsys.readouterr().err.count("ERROR tmux[sample]") == 1
        send.assert_not_awaited()
    finally:
        resume.set()
        await asyncio.gather(first, return_exceptions=True)


@pytest.mark.parametrize("exhausted", [True, False])
async def test_startup_alert_only_on_exhaustion(startup, boot, exhausted, monkeypatch):
    app, sessions, send = startup
    _, control, _ = boot
    monkeypatch.setenv("PINKY_RESUME_FAILSAFE", "1")
    if exhausted:
        control._run.side_effect = [MISSING, EMPTY] * 3
    else:
        control._run.side_effect = [MISSING, EMPTY, MISSING, OTHER, TmuxCommandResult(0, "", "")]
    async with app.router.lifespan_context(app):
        session, = sessions
        if exhausted:
            assert session.state == SessionState.DEAD and control._run.await_count == 6
            send.assert_awaited_once()
            name, platform, destination, message = send.await_args.args
            assert (name, platform, destination) == ("sample", "slack", "inbox")
            assert send.await_args.kwargs["account_id"] == "workspace"
            assert name in message and "tmux" in message
            control.new_session.assert_not_awaited()
        else:
            assert session.state == SessionState.CONNECTED
            send.assert_not_awaited()
        control.kill_session.assert_not_awaited()


async def test_runner_error_with_same_message_is_not_retried(boot):
    session, control, sleep = boot
    error = RuntimeError("tmux has-session failed without verified absence: runner failed")
    control._run.side_effect = error
    with pytest.raises(RuntimeError) as failure:
        await session.connect()
    assert failure.value is error
    control._run.assert_awaited_once()
    sleep.assert_not_awaited()
