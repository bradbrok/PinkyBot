"""A create request must decide whether the label is free under the startup locks."""

import asyncio

import pytest

from pinky_daemon.transport_state import SessionState
from tests.recovery_test_support import EVENT_WAIT_TIMEOUT, closure_value, set_flags
from tests.recovery_test_support import lifecycle_harness as lifecycle_harness

CREATE = "/agents/sample/streaming-sessions"
pytestmark = pytest.mark.parametrize(
    "mode", ["off", "b", "a"], ids=["default", "failsafe", "rebuild"],
)


@pytest.mark.parametrize("outcome", ["registered", "failed", "other_label"])
async def test_create_during_cold_start(lifecycle_harness, monkeypatch, tmp_path, mode, outcome):
    h = lifecycle_harness
    set_flags(monkeypatch, mode)
    h.app.state.agents.register("sample", runtime="claude_sdk", working_dir=str(tmp_path))
    broker = h.app.state.broker
    label = "notes" if outcome == "other_label" else "main"
    label_locks = closure_value(h.app, "_streaming_ensure_locks")
    lifecycle = closure_value(h.app, "_container_lifecycle_lock")("sample")
    entered, release, attempted = asyncio.Event(), asyncio.Event(), asyncio.Event()
    starts, checks = [], []

    async def start(session):
        starts.append(session._config.label)
        if len(starts) == 1:
            entered.set()
            await release.wait()
            if outcome == "failed":
                raise RuntimeError("first boot failed")

    h.control.start_hook = start
    first = asyncio.create_task(broker._ensure_session_callback("sample"))
    post = None
    try:
        await asyncio.wait_for(entered.wait(), EVENT_WAIT_TIMEOUT)
        assert broker.get_streaming_session("sample") is None
        acquire = lifecycle.acquire
        listed = broker.list_streaming_sessions

        async def observe_acquire():
            attempted.set()
            return await acquire()

        def observe_check(name):
            # A lifecycle-only wait can mask a missing label lock.
            attempted.set()
            lock = label_locks.get((name, label))
            checks.append((lifecycle.locked(), lock is not None and lock.locked()))
            return listed(name)

        monkeypatch.setattr(lifecycle, "acquire", observe_acquire)
        monkeypatch.setattr(broker, "list_streaming_sessions", observe_check)
        post = asyncio.create_task(h.client.post(CREATE, params={"label": label}))
        await asyncio.wait_for(attempted.wait(), EVENT_WAIT_TIMEOUT)
        assert not checks, "POST checked the label before the first boot released lifecycle"
        assert not post.done()
        assert starts == ["main"]
        release.set()
        if outcome == "failed":
            with pytest.raises(RuntimeError, match="first boot failed"):
                await asyncio.wait_for(first, EVENT_WAIT_TIMEOUT)
        else:
            original = await asyncio.wait_for(first, EVENT_WAIT_TIMEOUT)
            assert broker.get_streaming_session("sample") is original

        response = await asyncio.wait_for(post, EVENT_WAIT_TIMEOUT)
        if outcome == "registered":
            assert response.status_code == 409, response.text
            assert response.json()["detail"] == "Streaming session 'main' already exists for sample"
            assert starts == ["main"]
        else:
            assert response.status_code == 200, response.text
            assert response.json() == {"created": True, "agent": "sample", "label": label}
            assert starts == ["main", label]
        current = broker.get_streaming_session("sample", label)
        assert current is h.sessions[-1] and current.state == SessionState.CONNECTED
        assert len(h.clients) == len(starts)
        assert checks == [(True, True)], "POST must hold both lifecycle and the label lock"
    finally:
        release.set()
        tasks = [first] if post is None else [first, post]
        for task in tasks:
            if not task.done():
                task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


async def test_registered_label_missing_from_listing(lifecycle_harness, monkeypatch, mode):
    h = lifecycle_harness
    set_flags(monkeypatch, mode)
    existing = h.seed()
    broker = h.app.state.broker
    monkeypatch.setattr(broker, "list_streaming_sessions", lambda name: [])
    response = await asyncio.wait_for(h.client.post(CREATE), EVENT_WAIT_TIMEOUT)
    assert response.status_code == 409, response.text
    assert response.json()["detail"] == "Streaming session 'main' already exists for sample"
    assert broker.get_streaming_session("sample") is existing
    assert len(h.clients) == 1
