"""Applying skills must not leave an unowned main between teardown and registration."""

import asyncio

import pytest

from pinky_daemon.transport_state import SessionState
from tests.isolated_policy_support import replace_cell
from tests.recovery_test_support import EVENT_WAIT_TIMEOUT, closure_value, set_flags
from tests.recovery_test_support import lifecycle_harness as lifecycle_harness

APPLY = "/agents/sample/skills/apply"
CREATE = "/agents/sample/streaming-sessions"
MODES = ["off", "b", "a", "both", "q2"]


def _observe_wait(monkeypatch, lifecycle, task):
    """Signal either an actual wait on the outer lock or premature completion."""
    reached = asyncio.Event()
    acquire = lifecycle.acquire

    async def observe():
        if lifecycle.locked():
            reached.set()
        return await acquire()

    monkeypatch.setattr(lifecycle, "acquire", observe)
    task.add_done_callback(lambda _: reached.set())
    return reached


@pytest.mark.parametrize("mode", MODES)
@pytest.mark.parametrize("phase", ["unregistered", "connecting"])
@pytest.mark.parametrize("other", ["ensure", "apply", "create"])
async def test_apply_owns_main_until_registration(
    lifecycle_harness, monkeypatch, mode, phase, other,
):
    h = lifecycle_harness
    set_flags(monkeypatch, mode)
    old = h.seed()
    broker = h.app.state.broker
    lifecycle = closure_value(h.app, "_container_lifecycle_lock")("sample")
    locks = closure_value(h.app, "_streaming_ensure_locks")
    label_lock = locks.setdefault(("sample", "main"), asyncio.Lock())
    entered, release = asyncio.Event(), asyncio.Event()
    starts, live_counts, during = [], [], []
    disconnect = closure_value(h.app, "_disconnect_streaming_sessions_unchecked")

    def observe_locks():
        during.append((lifecycle.locked(), label_lock.locked()))

    async def teardown(name):
        observe_locks()
        result = await disconnect(name)
        observe_locks()
        if phase == "unregistered" and not entered.is_set():
            entered.set()
            await release.wait()
        return result

    replace_cell(
        monkeypatch, closure_value(h.app, "_disconnect_streaming_sessions"),
        "_disconnect_streaming_sessions_unchecked", teardown,
    )

    async def connect(session):
        observe_locks()
        starts.append(session)
        live_counts.append(sum(not client.closed.is_set() for client in h.clients))
        if phase == "connecting" and not entered.is_set():
            entered.set()
            await release.wait()

    h.control.start_hook = connect
    tasks = [asyncio.create_task(h.client.post(APPLY))]
    try:
        # Both guard wrappers and the fenced connect may enter the same scope
        # again. Bound progress without relying on a particular scheduling delay.
        async with asyncio.timeout(EVENT_WAIT_TIMEOUT):
            await entered.wait()
            assert broker.get_streaming_session("sample") is None
            if other == "ensure":
                request = broker._ensure_session_callback("sample")
            else:
                request = h.client.post(APPLY if other == "apply" else CREATE)
            second = asyncio.create_task(request)
            tasks.append(second)
            await _observe_wait(monkeypatch, lifecycle, second).wait()
            waited = not second.done()
            release.set()
            applied, result = await asyncio.gather(*tasks)
    finally:
        release.set()
        for task in tasks:
            if not task.done():
                task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    assert applied.status_code == 200 and applied.json()["session_restarted"]
    expected = 2 if other == "apply" else 1
    assert len(starts) == expected, "each apply must own exactly one launch"
    assert live_counts == [1] * expected, "two live clients for main"
    current = broker.get_streaming_session("sample")
    assert current is starts[-1] and current is not old
    assert current.state == SessionState.CONNECTED
    assert all(client.closed.is_set() for client in h.clients[:-1])
    if other == "ensure":
        assert result is current
    elif other == "apply":
        assert result.status_code == 200
        assert result.json() == applied.json()
    else:
        assert result.status_code == 409, result.text
    assert waited, "second request passed through the registration gap"
    assert during == [(True, True)] * (3 * expected)
    assert not lifecycle.locked() and not label_lock.locked()


async def test_apply_rechecks_registered_main_under_lock(lifecycle_harness, monkeypatch):
    h = lifecycle_harness
    set_flags(monkeypatch, "off")
    main = h.seed()
    broker = h.app.state.broker
    lifecycle = closure_value(h.app, "_container_lifecycle_lock")("sample")
    async with asyncio.timeout(EVENT_WAIT_TIMEOUT):
        async with lifecycle:
            apply = asyncio.create_task(h.client.post(APPLY))
            await _observe_wait(monkeypatch, lifecycle, apply).wait()
            broker.unregister_streaming("sample")
        response = await apply
    assert response.status_code == 200 and not response.json()["session_restarted"]
    assert h.sessions == [main] and main.state == SessionState.CONNECTED


async def test_apply_during_unrelated_first_boot_skips_restart(lifecycle_harness, monkeypatch):
    h = lifecycle_harness
    set_flags(monkeypatch, "off")
    h.app.state.agents.register("sample", transport="sdk")
    entered, release = asyncio.Event(), asyncio.Event()

    async def pause(session):
        entered.set()
        await release.wait()

    h.control.start_hook = pause
    broker = h.app.state.broker
    async with asyncio.timeout(EVENT_WAIT_TIMEOUT):
        boot = asyncio.create_task(broker._ensure_session_callback("sample"))
        try:
            await entered.wait()
            response = await h.client.post(APPLY)
            assert response.status_code == 200 and not response.json()["session_restarted"]
        finally:
            release.set()
            await boot
    assert h.sessions == [broker.get_streaming_session("sample")]


async def test_two_applies_during_disconnect_never_overlap_clients(lifecycle_harness, monkeypatch):
    h = lifecycle_harness
    set_flags(monkeypatch, "off")
    old = h.seed()
    disconnect = old.disconnect
    entered, release = asyncio.Event(), asyncio.Event()
    lifecycle = closure_value(h.app, "_container_lifecycle_lock")("sample")
    live_counts = []

    async def pause_old_disconnect(*args, **kwargs):
        if not entered.is_set():
            entered.set()
            await release.wait()
        await disconnect(*args, **kwargs)

    async def observe_start(session):
        live_counts.append(sum(not client.closed.is_set() for client in h.clients))

    h.control.start_hook = observe_start
    monkeypatch.setattr(old, "disconnect", pause_old_disconnect)
    async with asyncio.timeout(EVENT_WAIT_TIMEOUT):
        first = asyncio.create_task(h.client.post(APPLY))
        try:
            await entered.wait()
            assert h.app.state.broker.get_streaming_session("sample") is old
            second = asyncio.create_task(h.client.post(APPLY))
            await _observe_wait(monkeypatch, lifecycle, second).wait()
        finally:
            release.set()
        responses = await asyncio.gather(first, second)
    assert all(r.status_code == 200 and r.json()["session_restarted"] for r in responses)
    assert live_counts == [1, 1]
    assert h.app.state.broker.get_streaming_session("sample") is h.sessions[-1]
