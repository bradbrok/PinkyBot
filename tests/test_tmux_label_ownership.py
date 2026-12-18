"""A second label must never take over a registered label's tmux pane."""

import asyncio
import os
import shlex
from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi import HTTPException

from pinky_daemon import api
from pinky_daemon.auth import SESSION_COOKIE_NAME, create_session_cookie
from pinky_daemon.tmux_session import TmuxSession
from pinky_daemon.transport_state import SessionState
from tests.recovery_test_support import EVENT_WAIT_TIMEOUT, closure_value, set_flags
from tests.recovery_test_support import lifecycle_harness as lifecycle_harness
from tests.test_tmux_startup_dispatch import commands
from tests.test_tmux_startup_dispatch import managed as managed


@pytest.mark.parametrize("entry", ["post", "ensure"])
@pytest.mark.parametrize("name,delivery", [
    pytest.param("codex-sample", "forward", id="claude-forward"),
    pytest.param("codex-sample", "wake", id="claude-wake"),
    pytest.param("codex-sample", "scheduler", id="claude-scheduler"),
    pytest.param("sample", "forward", id="codex-forward"),
])
async def test_sibling_start_preserves_main_delivery(
    managed, monkeypatch, tmp_path, entry, name, delivery,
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

    async def start_notes():
        if entry == "post":
            return await client.post(f"/agents/{name}/streaming-sessions", params={"label": "notes"})
        try:
            return await broker._ensure_session_callback(name, label="notes")
        except HTTPException as exc:
            return exc

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test",
        cookies={SESSION_COOKIE_NAME: create_session_cookie(os.environ["PINKY_SESSION_SECRET"])},
    ) as client, asyncio.timeout(EVENT_WAIT_TIMEOUT):
        async with asyncio.TaskGroup() as tasks:
            start = tasks.create_task(start_notes())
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


@pytest.mark.parametrize("entry,mode", [
    ("container", "off"), ("container", "b"), ("container", "a"), ("rebuild", "a"),
])
async def test_main_start_respects_sleeping_sibling(lifecycle_harness, monkeypatch, entry, mode):
    h = lifecycle_harness
    set_flags(monkeypatch, mode)
    broker = h.app.state.broker
    if entry == "rebuild":
        h.seed(("claude_sdk", "sdk"))
    notes = h.seed(("claude_sdk", "tmux"), label="notes")
    notes._state_machine._state = SessionState.IDLE_SLEEPING
    registered = dict(broker._streaming["sample"])
    try:
        if entry == "container":
            lifecycle = closure_value(h.app, "_container_lifecycle")
            await lifecycle.deps.start_session("sample")
        else:
            await broker._ensure_session_callback("sample")
    except HTTPException as exc:
        assert exc.status_code == 409
        assert exc.detail == (
            "Session label 'main' would share tmux session 'pinky-sample' "
            "with label 'notes'; extra labels are not supported on this transport"
        )
    else:
        raise AssertionError("Main started over the registered notes target")
    assert broker._streaming["sample"] == registered
    assert not h.trace
    for session in h.sessions:
        if isinstance(session, TmuxSession):
            session._tmux.kill_session.assert_not_awaited()
