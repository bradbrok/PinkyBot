"""Only the pre-launch probe may wait for a tmux server to finish starting."""

from unittest.mock import AsyncMock, Mock

import pytest

from pinky_daemon import tmux_session
from pinky_daemon.api import create_api
from pinky_daemon.codex_tmux_session import CodexTmuxSession
from pinky_daemon.streaming_session import StreamingSessionConfig
from pinky_daemon.tmux_session import TmuxCommandResult, _TmuxControl
from pinky_daemon.transport_state import SessionState

MISSING = TmuxCommandResult(1, "", "can't find session: target\n")
EMPTY = TmuxCommandResult(0, "", "")
OTHER = TmuxCommandResult(0, "other\n", "")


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
    session._skip_wake_prompt_for_tests = True
    session._prepare_tmux_spawn = Mock()
    session._build_claude_cmd = Mock(return_value="true")
    session._build_repl_env = Mock(return_value={})
    session._start_tailer = AsyncMock()
    monkeypatch.setattr(tmux_session, "_seed_claude_trust_file", lambda *_: False)
    sleep = AsyncMock()
    monkeypatch.setattr(tmux_session, "_async_sleep", sleep)
    return session, control, sleep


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
