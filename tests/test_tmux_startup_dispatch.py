"""A cold start can own a pane only once it dispatches new-session."""

import asyncio
import shutil
import subprocess
import threading
from pathlib import Path
from unittest.mock import AsyncMock, Mock

import pytest

from pinky_daemon import api
from pinky_daemon import tmux_session as tm
from pinky_daemon.command_runner import RunuserCommandRunner
from pinky_daemon.transport_state import SessionState
from tests.recovery_test_support import closure_value
from tests.tmux_env_support import LaunchRecorder
from tests.tmux_socket_support import private_socket


@pytest.fixture
async def managed(tmp_path, monkeypatch):
    binary = shutil.which("tmux")
    if not binary:
        pytest.skip("tmux unavailable")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr(api, "SHARED_MCP_ENABLED", False)
    monkeypatch.setattr(tm, "_seed_claude_trust_file", lambda *_: False)
    app = api.create_api(db_path=str(tmp_path / "test.db"), default_working_dir=str(tmp_path))
    for name, runtime in (("sample", "codex_cli"), ("codex-sample", "claude_sdk")):
        (tmp_path / name).mkdir()
        app.state.agents.register(
            name, runtime=runtime, transport="tmux", working_dir=str(tmp_path / name),
        )

    sessions = []
    initialize = tm.TmuxSession.__init__
    factory = tm.production_tmux_control

    def init(session, *args, **kwargs):
        initialize(session, *args, **kwargs)
        session._skip_wake_prompt_for_tests = True
        session._prepare_tmux_spawn = Mock()
        session._build_claude_cmd = Mock(return_value="/bin/sleep 90")
        session._build_repl_env = Mock(return_value={})
        session._start_tailer = AsyncMock()
        sessions.append(session)

    with private_socket() as socket:
        def control(name, **kwargs):
            kwargs.update(socket_name="test-launch", socket_path=socket, tmux_binary=binary)
            ctrl = factory(name, **kwargs)
            ctrl._run_raw = AsyncMock(wraps=ctrl._run_raw)
            return ctrl

        monkeypatch.setattr(tm, "production_tmux_control", control)
        monkeypatch.setattr(tm.TmuxSession, "__init__", init)
        env = tm.tmux_server_env.client_environment({"HOME": str(tmp_path), "PATH": "/usr/bin:/bin"})

        def client(*args, check=True):
            return subprocess.run(
                [binary, "-S", socket, "-f", "/dev/null", *args],
                env=env, capture_output=True, text=True, check=check, timeout=5,
            ).stdout.splitlines()

        def pane(session):
            rows = client(
                "list-panes", "-a", "-F", "#{session_name} #{pane_id} #{pane_pid} #{pane_dead}",
            )
            return next((r for r in rows if r.startswith(session._session_name + " ")), None)

        client("new-session", "-d", "-s", "anchor", "exec /bin/sleep 90")
        try:
            yield app, sessions, pane
        finally:
            try:
                for session in sessions:
                    if session.state == SessionState.CONNECTED:
                        await session.disconnect(kill_tmux=False)
                app.state.agents.close()
            finally:
                client("kill-server", check=False)


def commands(session):
    return [call.args[0] for call in session._tmux._run_raw.await_args_list]


async def interrupt_refusal(candidate, first, monkeypatch, release, budget, failure):
    """Interrupt the losing launch at the real reply or in its cleanup worker."""
    loop = asyncio.get_running_loop()
    run = candidate._tmux._run

    async def observe(command, *args, **kwargs):
        result = await run(command, *args, **kwargs)
        if command == "new-session":
            assert result.returncode == 1
            assert result.stderr.strip() == f"duplicate session: {candidate._session_name}"
            if failure == "queued_cancel":
                loop.call_soon(asyncio.current_task().cancel)
        return result

    monkeypatch.setattr(candidate._tmux, "_run", observe)
    if failure == "queued_cancel":
        release.set()
        return

    cleaning, finish = asyncio.Event(), threading.Event()
    cancel_env = tm.tmux_launch_env.cancel_env

    def pause_cleanup(scope, nonce):
        loop.call_soon_threadsafe(cleaning.set)
        assert finish.wait(10)
        return cancel_env(scope, nonce)

    monkeypatch.setattr(tm.tmux_launch_env, "cancel_env", pause_cleanup)
    release.set()
    try:
        await asyncio.wait_for(cleaning.wait(), 10)
        if failure == "cleanup_timeout":
            budget.reschedule(loop.time())
        else:
            first.cancel()
        # Deliver the timeout or cancellation while the worker is paused.
        await asyncio.sleep(0)
    finally:
        finish.set()


@pytest.mark.parametrize("fence", [None, "PINKY_RESUME_FAILSAFE", "PINKY_SESSION_CLASS_REBUILD"])
@pytest.mark.parametrize("failure", [
    "cancel", "timeout", "duplicate", "cleanup_cancel", "cleanup_timeout", "queued_cancel",
])
async def test_staging_race_preserves_registered_peer(managed, monkeypatch, fence, failure):
    app, sessions, pane = managed
    broker = app.state.broker
    if fence:
        monkeypatch.setenv(fence, "1")
    loop = asyncio.get_running_loop()
    entered, done = asyncio.Event(), asyncio.Event()
    release = threading.Event()
    stage = tm.tmux_launch_env.stage_env
    paths = []

    def pause_first(*args, **kwargs):
        result = stage(*args, **kwargs)
        if not paths:
            paths.append(Path(result["path"]))
            loop.call_soon_threadsafe(entered.set)
            try:
                assert release.wait(30)
            finally:
                loop.call_soon_threadsafe(done.set)
        return result

    # Expire only the first spawn's budget once the peer has registered.
    timeout = asyncio.timeout
    budgets = []

    def observe_timeout(delay):
        budget = timeout(delay)
        if delay == tm._COLD_START_TIMEOUT_SEC:
            budgets.append(budget)
        return budget

    monkeypatch.setattr(asyncio, "timeout", observe_timeout)
    monkeypatch.setattr(tm.tmux_launch_env, "stage_env", pause_first)
    persist = Mock(wraps=tm._persist_tmux_spawn_cleanup_debt)
    monkeypatch.setattr(tm, "_persist_tmux_spawn_cleanup_debt", persist)
    first = asyncio.create_task(broker._ensure_session_callback("sample"))
    try:
        await asyncio.wait_for(entered.wait(), 10)
        candidate, = sessions
        assert commands(candidate)[:2] == ["has-session", "list-sessions"]
        assert not pane(candidate) and paths[0].is_file()
        if fence:
            peer = await broker._ensure_session_callback("codex-sample")
            assert candidate._config.working_dir != peer._config.working_dir
        else:
            # Launch a competing owner independently of the label lock.
            await closure_value(app, "_start_streaming_session")(
                "sample", label="main",
                resume_id=app.state.agents.get_streaming_session_id("sample", label="main"),
            )
            peer = broker._streaming["sample"]["main"]
        assert candidate is not peer and candidate._session_name == peer._session_name
        before = pane(peer)
        assert before and before.endswith(" 0") and peer.state == SessionState.CONNECTED

        debts = closure_value(app, "_candidate_cleanup_debts")
        observed = []
        disconnect = candidate.disconnect

        async def cleanup(**kwargs):
            observed.append(debts.get(("sample", "main")))
            await disconnect(**kwargs)

        candidate.disconnect = cleanup
        interrupted_refusal = failure in {"cleanup_cancel", "cleanup_timeout", "queued_cancel"}
        if interrupted_refusal:
            await interrupt_refusal(
                candidate, first, monkeypatch, release, budgets[0], failure,
            )
        elif failure == "cancel":
            first.cancel()
        elif failure == "timeout":
            budgets[0].reschedule(loop.time())

        if failure.endswith("cancel"):
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(first, 10)
        elif failure.endswith("timeout"):
            with pytest.raises(RuntimeError, match="cold-start timed out") as error:
                await asyncio.wait_for(first, 10)
            assert isinstance(error.value.__cause__, TimeoutError)
        else:
            release.set()
            with pytest.raises(RuntimeError) as error:
                await asyncio.wait_for(first, 10)
            assert str(error.value) == (
                f"tmux new-session failed: rc=1 stderr='duplicate session: {peer._session_name}'"
            )
        if not fence and not interrupted_refusal:
            # Only the outer connect timeout automatically disconnects an
            # unfenced candidate. Exercise that same cleanup decision here.
            await api._disconnect_failed_startup(candidate)
        assert candidate.state == SessionState.DEAD
        assert broker._streaming[peer.agent_name]["main"] is peer
        assert peer.state == SessionState.CONNECTED
        dispatched = interrupted_refusal or failure == "duplicate"
        assert commands(candidate).count("new-session") == int(dispatched)
        assert not paths[0].exists()
        assert pane(peer) == before
        assert "kill-session" not in commands(candidate)
        persist.assert_not_called()
        assert observed == ([] if interrupted_refusal and not fence else [None])
        assert not debts
        assert not candidate._spawn_cleanup_debt_path().exists()
    finally:
        release.set()
        if not first.done():
            first.cancel()
        await asyncio.gather(first, return_exceptions=True)
        if entered.is_set():
            await asyncio.wait_for(done.wait(), 10)


@pytest.mark.parametrize("rc, stderr", [
    (1, "command failed"),
    (1, "duplicate session: other"),
    (1, "warning\nduplicate session: pinky-codex-sample"),
    (1, "duplicate session: pinky-codex-sample\nwarning"),
    (125, "duplicate session: pinky-codex-sample"),
])
async def test_uncertain_dispatch_failure_reaps_live_child(managed, monkeypatch, rc, stderr):
    app, sessions, pane = managed
    monkeypatch.setenv("PINKY_RESUME_FAILSAFE", "1")
    run = tm._TmuxControl._run

    async def intercept(control, command, *args, **kwargs):
        result = await run(control, command, *args, **kwargs)
        if command == "new-session":
            # Model a runner reporting failure after tmux created the child.
            assert result.ok and pane(sessions[0])
            return tm.TmuxCommandResult(rc, "", stderr)
        return result

    monkeypatch.setattr(tm._TmuxControl, "_run", intercept)
    with pytest.raises(RuntimeError) as error:
        await app.state.broker._ensure_session_callback("sample")
    assert str(error.value) == f"tmux new-session failed: rc={rc} stderr={stderr!r}"
    session, = sessions
    assert not session._preserve_tmux_on_startup_cleanup
    assert not pane(session) and commands(session).count("kill-session") == 1


async def test_cancel_after_dispatch_rolls_back_live_child(managed, monkeypatch):
    app, sessions, pane = managed
    dispatched = asyncio.Event()
    marks = []
    verify = tm.tmux_server_env.ServerConfig.verify
    run = tm._TmuxControl._run

    async def observe_verify(config, *args, **kwargs):
        marks.append(sessions[0]._preserve_tmux_on_startup_cleanup)
        await verify(config, *args, **kwargs)

    async def intercept(control, command, *args, **kwargs):
        if command == "new-session":
            marks.append(sessions[0]._preserve_tmux_on_startup_cleanup)
        result = await run(control, command, *args, **kwargs)
        if command == "new-session" and result.ok:
            dispatched.set()
            await asyncio.Event().wait()
        return result

    monkeypatch.setattr(tm.tmux_server_env.ServerConfig, "verify", observe_verify)
    monkeypatch.setattr(tm._TmuxControl, "_run", intercept)
    task = asyncio.create_task(app.state.broker._ensure_session_callback("sample"))
    try:
        await asyncio.wait_for(dispatched.wait(), 10)
        session, = sessions
        assert pane(session)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert not pane(session) and commands(session).count("kill-session") == 1
        assert not session._spawn_cleanup_debt_path().exists()
        assert marks == [True, False]
    finally:
        if not task.done():
            task.cancel()
        await asyncio.gather(task, return_exceptions=True)


@pytest.mark.parametrize("phase", ["verify", "stage"])
async def test_pre_dispatch_failure_keeps_original_error_and_cleans_payload(
    managed, monkeypatch, phase,
):
    app, sessions, _ = managed
    failure = RuntimeError("preparation failed")
    paths = []
    stage = tm.tmux_launch_env.stage_env

    def fail_after_publish(*args, **kwargs):
        paths.append(Path(stage(*args, **kwargs)["path"]))
        assert paths[0].is_file()
        raise failure

    if phase == "verify":
        monkeypatch.setattr(tm.tmux_server_env.ServerConfig, "verify", AsyncMock(side_effect=failure))
    else:
        monkeypatch.setattr(tm.tmux_launch_env, "stage_env", fail_after_publish)
    with pytest.raises(RuntimeError) as caught:
        await app.state.broker._ensure_session_callback("sample")
    session, = sessions
    assert caught.value is failure and "new-session" not in commands(session)
    assert len(paths) == int(phase == "stage") and not any(p.exists() for p in paths)
    assert session._preserve_tmux_on_startup_cleanup


async def test_raising_callback_never_sends_and_removes_staged_file(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    control = tm._TmuxControl("target")
    control._run = AsyncMock()
    failure = RuntimeError("handoff failed")
    paths = []

    def reject():
        paths.extend(tmp_path.rglob("env-*.json"))
        raise failure

    with pytest.raises(RuntimeError) as caught:
        await control.new_session(
            cwd=str(tmp_path), command="true", env={"TEST": "value"}, before_dispatch=reject,
        )
    assert caught.value is failure
    control._run.assert_not_awaited()
    assert len(paths) == 1 and not paths[0].exists()


async def test_runner_staging_hands_off_once_without_yielding(tmp_path):
    recorder = LaunchRecorder(tmp_path)
    runner = RunuserCommandRunner("test", inner=recorder)
    control = tm._TmuxControl("target", command_runner=runner)
    events = []
    run = control._run

    def handoff():
        assert list(tmp_path.rglob("env-*.json"))
        events.append("handoff")
        asyncio.get_running_loop().call_soon(events.append, "yield")

    async def dispatch(*args, **kwargs):
        events.append(args[0])
        return await run(*args, **kwargs)

    def observe_reply(result):
        assert result.ok
        events.append("reply")

    control._run = dispatch
    result = await control.new_session(
        cwd=str(tmp_path), command="true", env={"TEST": "value"},
        before_dispatch=handoff, on_dispatch_result=observe_reply,
    )
    await tm._cleanup_launch_env(result.launch_env)
    assert events == ["handoff", "new-session", "reply", "yield"]
    assert len(recorder.tmux_calls) == 1 and not list(tmp_path.rglob("env-*.json"))
