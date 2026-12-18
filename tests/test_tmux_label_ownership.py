"""The main label has priority when labels share a tmux target."""

import asyncio
import json
import os
import shlex
from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi import HTTPException

from pinky_daemon import api
from pinky_daemon.auth import SESSION_COOKIE_NAME, create_session_cookie
from pinky_daemon.broker import BrokerMessage
from pinky_daemon.tmux_session import TmuxSession, _TmuxControl
from pinky_daemon.transport_state import SessionState
from tests.recovery_test_support import EVENT_WAIT_TIMEOUT, closure_value, set_flags
from tests.recovery_test_support import lifecycle_harness as lifecycle_harness
from tests.test_tmux_startup_dispatch import commands
from tests.test_tmux_startup_dispatch import managed as managed


def _client(app):
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test",
        cookies={SESSION_COOKIE_NAME: create_session_cookie(os.environ["PINKY_SESSION_SECRET"])},
    )


def _assert_action(capsys, session, label, sibling, action):
    prefix = "streaming-start: tmux label conflict "
    lines = [line for line in capsys.readouterr().err.splitlines() if line.startswith(prefix)]
    assert len(lines) == 1
    assert json.loads(lines[0].removeprefix(prefix)) == {
        "agent": session.agent_name,
        "label": label,
        "sibling": sibling,
        "target": session._session_name,
        "action": action,
    }


async def _start_notes(client, broker, name, entry):
    if entry == "post":
        return await client.post(f"/agents/{name}/streaming-sessions", params={"label": "notes"})
    try:
        return await broker._ensure_session_callback(name, label="notes")
    except HTTPException as exc:
        return exc


@pytest.mark.parametrize("entry", ["post", "ensure"])
@pytest.mark.parametrize("name,delivery", [
    pytest.param("codex-sample", "forward", id="claude-forward"),
    pytest.param("codex-sample", "wake", id="claude-wake"),
    pytest.param("codex-sample", "scheduler", id="claude-scheduler"),
    pytest.param("sample", "forward", id="codex-forward"),
])
async def test_sibling_start_preserves_main_delivery(
    managed, monkeypatch, tmp_path, capsys, entry, name, delivery,
):
    app, sessions, pane = managed
    broker = app.state.broker
    inputs = {label: tmp_path / f"{label}.input" for label in ("main", "notes")}
    initialize = TmuxSession.__init__

    def record_input(session, *args, **kwargs):
        initialize(session, *args, **kwargs)
        path = inputs[session._config.label]
        session._build_claude_cmd.return_value = f"/bin/cat > {shlex.quote(str(path))}"
        session.disconnect = AsyncMock(wraps=session.disconnect)

    monkeypatch.setattr(TmuxSession, "__init__", record_input)
    main = await broker._ensure_session_callback(name)
    app.state.agents.set_working_status(name, "idle")
    before = pane(main)
    assert before and before.endswith(" 0") and main.state == SessionState.CONNECTED

    # Pause preparation while notes owns lifecycle. Release it only when the
    # main-bound request is actually waiting to acquire the same lock.
    lifecycle = closure_value(app, "_container_lifecycle_lock")(name)
    preparing, waiting, pasted = asyncio.Event(), asyncio.Event(), asyncio.Event()
    worker, acquire, paste = api.run_settings_worker, lifecycle.acquire, main._tmux.paste_text

    async def pause_prepare(*args, **kwargs):
        preparing.set()
        await waiting.wait()
        return await worker(*args, **kwargs)

    async def observe_wait():
        if preparing.is_set() and lifecycle.locked():
            waiting.set()
        return await acquire()

    async def observe_paste(*args, **kwargs):
        result = await paste(*args, **kwargs)
        if result.ok:
            pasted.set()
        return result

    monkeypatch.setattr(api, "run_settings_worker", pause_prepare)
    monkeypatch.setattr(lifecycle, "acquire", observe_wait)
    monkeypatch.setattr(main._tmux, "paste_text", observe_paste)
    marker = f"main-only-{delivery}"

    async with _client(app) as client, asyncio.timeout(EVENT_WAIT_TIMEOUT):
        async with asyncio.TaskGroup() as tasks:
            start = tasks.create_task(_start_notes(client, broker, name, entry))
            await preparing.wait()
            assert lifecycle.locked() and pane(main) == before
            if delivery == "scheduler":
                receipt = await app.state.scheduler._wake_callback(name, main.id, marker)
                assert isinstance(receipt, asyncio.Future)
            else:
                data = {"json": {"content": marker}} if delivery == "forward" else {
                    "params": {"prompt": marker}
                }
                response = await client.post(f"/agents/{name}/{delivery}", **data)
                assert response.status_code == 200 and response.json()["sent"], response.text
        await pasted.wait()
        while not any(marker.encode() in p.read_bytes() for p in inputs.values() if p.exists()):
            await asyncio.sleep(0.01)

    result = start.result()
    if entry == "post":
        assert result.status_code == 409, result.text
        detail = result.json()["detail"]
    else:
        assert isinstance(result, HTTPException) and result.status_code == 409
        detail = result.detail
    assert detail == (
        f"Session label 'notes' would share tmux session '{main._session_name}' "
        "with label 'main'; extra labels are not supported on this transport"
    )
    assert broker.get_streaming_session(name) is main and main.state == SessionState.CONNECTED
    assert broker.get_streaming_session(name, "notes") is None
    assert pane(main) == before  # session name, pane id, PID and dead flag
    assert marker.encode() in inputs["main"].read_bytes()
    assert not inputs["notes"].exists() or inputs["notes"].read_bytes() == b""
    _, candidate = sessions
    candidate.disconnect.assert_awaited_once_with(kill_tmux=False)
    assert not commands(candidate)
    assert "kill-session" not in commands(main)
    _assert_action(capsys, main, "notes", "main", "refuse")


@pytest.mark.parametrize("mode", ["b", "a"], ids=["failsafe", "rebuild"])
@pytest.mark.parametrize("name", ["codex-sample", "sample"], ids=["claude", "codex"])
@pytest.mark.parametrize("entry", ["post", "ensure"])
async def test_interrupted_cleanup_cannot_reap_main(
    managed, monkeypatch, capsys, mode, name, entry,
):
    app, sessions, pane = managed
    set_flags(monkeypatch, mode)
    broker = app.state.broker
    debts = closure_value(app, "_candidate_cleanup_debts")
    key = (name, "notes")
    cleaning = asyncio.Event()
    initialize, kill = TmuxSession.__init__, _TmuxControl.kill_session

    def fail_first(session, *args, **kwargs):
        initialize(session, *args, **kwargs)
        if len(sessions) == 1:
            session._build_claude_cmd.return_value = "/usr/bin/false"

    async def pause_cleanup(control):
        # Let spawn rollback finish, then interrupt strict API cleanup once.
        if key in debts and not cleaning.is_set():
            assert control is sessions[0]._tmux
            cleaning.set()
            await asyncio.Event().wait()
        return await kill(control)

    monkeypatch.setattr(TmuxSession, "__init__", fail_first)
    monkeypatch.setattr(_TmuxControl, "kill_session", pause_cleanup)
    first = asyncio.create_task(broker._ensure_session_callback(name, label="notes"))
    try:
        await asyncio.wait_for(cleaning.wait(), EVENT_WAIT_TIMEOUT)
        failed, = sessions
        assert not pane(failed) and commands(failed).count("kill-session") == 1
        first.cancel()
        with pytest.raises(RuntimeError, match="died immediately"):
            await first
        assert debts[key] is failed and broker.get_streaming_session(*key) is None
    finally:
        if not first.done():
            first.cancel()
        await asyncio.gather(first, return_exceptions=True)

    main = await broker._ensure_session_callback(name)
    before = pane(main)
    assert before and before.endswith(" 0")
    previous = commands(failed)
    async with _client(app) as client, asyncio.timeout(EVENT_WAIT_TIMEOUT):
        result = await _start_notes(client, broker, name, entry)
    assert isinstance(result, (httpx.Response, HTTPException)) and result.status_code == 409
    assert broker.get_streaming_session(name) is main and main.state == SessionState.CONNECTED
    assert pane(main) == before
    assert commands(failed) == previous and "kill-session" not in commands(main)
    assert key not in debts and broker.get_streaming_session(*key) is None
    _assert_action(capsys, main, "notes", "main", "refuse")


async def test_interrupted_debt_retirement_is_retried_without_killing(lifecycle_harness):
    h = lifecycle_harness
    broker = h.app.state.broker
    key = ("sample", "notes")
    debt = h.seed(("claude_sdk", "tmux"), label="notes")
    broker.unregister_streaming("sample", label="notes")
    main = h.seed(("claude_sdk", "tmux"))
    debts = closure_value(h.app, "_candidate_cleanup_debts")
    debts[key] = debt
    disconnect = debt.disconnect
    debt.disconnect = AsyncMock(side_effect=RuntimeError("cleanup interrupted"))
    with pytest.raises(RuntimeError, match="cleanup interrupted"):
        await broker._ensure_session_callback("sample", label="notes")
    assert debts[key] is debt
    debt.disconnect.assert_awaited_once_with(kill_tmux=False)
    debt.disconnect = disconnect
    with pytest.raises(HTTPException) as caught:
        await broker._ensure_session_callback("sample", label="notes")
    assert caught.value.status_code == 409 and key not in debts
    assert broker.get_streaming_session("sample") is main
    debt._tmux.kill_session.assert_not_awaited()


@pytest.mark.parametrize("state", [SessionState.IDLE_SLEEPING, SessionState.CONNECTED])
@pytest.mark.parametrize("entry,mode,label", [
    ("container", "off", "notes"), ("container", "b", "notes"), ("container", "a", "notes"),
    ("rebuild", "a", "notes"), ("rebuild", "a", ""),
])
async def test_main_retires_tmux_sibling(
    lifecycle_harness, monkeypatch, capsys, entry, mode, label, state,
):
    h = lifecycle_harness
    set_flags(monkeypatch, mode)
    broker = h.app.state.broker
    if entry == "rebuild":
        h.seed(("claude_sdk", "sdk"))
    notes = h.seed(("claude_sdk", "tmux"), label=label)
    notes._state_machine._state = state
    disconnect = notes.disconnect
    retirements = []

    async def retire(**kwargs):
        retirements.append((broker.get_streaming_session("sample", label), kwargs))
        await disconnect(**kwargs)

    monkeypatch.setattr(notes, "disconnect", retire)
    if entry == "container":
        lifecycle = closure_value(h.app, "_container_lifecycle")
        start = lifecycle.deps.start_session("sample")
    else:
        start = broker._ensure_session_callback("sample")
    main, = await asyncio.gather(start, return_exceptions=True)
    assert isinstance(main, TmuxSession) and main.state == SessionState.CONNECTED, main
    assert broker._streaming["sample"] == {"main": main}
    assert retirements == [(None, {"kill_tmux": False})]
    notes._tmux.kill_session.assert_not_awaited()
    _assert_action(capsys, main, "main", label, "retire")


async def test_wake_after_mapped_inbound_starts_notes(managed, capsys):
    app, _, pane = managed
    name = "codex-sample"
    broker = app.state.broker
    app.state.agents.set_channel_session(name, "channel", "notes")
    message = BrokerMessage("web", "channel", "test", "1", "private input", name)
    assert await broker._route_streaming(name, message)
    notes = broker.get_streaming_session(name, "notes")
    before = pane(notes)
    assert before and broker.get_streaming_session(name) is None
    async with _client(app) as client, asyncio.timeout(EVENT_WAIT_TIMEOUT):
        response = await client.post(f"/agents/{name}/wake", params={"prompt": "private wake"})
    assert response.status_code == 200 and response.json()["connected"], response.text
    main = broker.get_streaming_session(name)
    assert main.state == SessionState.CONNECTED
    assert broker.get_streaming_session(name, "notes") is None
    assert pane(main) and pane(main) != before
    assert "kill-session" not in commands(notes)
    _assert_action(capsys, main, "main", "notes", "retire")


async def test_non_main_conflict_logs_one_escaped_record(lifecycle_harness, capsys):
    h = lifecycle_harness
    sibling = h.seed(("claude_sdk", "tmux"), label="notes")
    label = "other\nlabel\r\x1b[1m"
    with pytest.raises(HTTPException) as caught:
        await h.app.state.broker._ensure_session_callback("sample", label=label)
    assert caught.value.status_code == 409
    assert h.app.state.broker._streaming["sample"] == {"notes": sibling}
    sibling._tmux.kill_session.assert_not_awaited()
    _assert_action(capsys, sibling, label, "notes", "refuse")
