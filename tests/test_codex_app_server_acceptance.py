"""Pin scheduled wake acceptance to the app-server reader during backpressure."""

import asyncio
import json
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from pinky_daemon.agent_registry import AgentRegistry
from pinky_daemon.scheduler import AgentScheduler, ScheduleWakeReceipt
from pinky_daemon.transport_state import SessionState
from tests.test_codex_app_server import _feed, _settle, make_client
from tests.test_codex_session import _plain_session
from tests.test_scheduler_busy_bound import fire

pytestmark = pytest.mark.asyncio


@pytest.fixture(params=["0", "1"], ids=["recovery-off", "recovery-on"])
def ledger(request, tmp_path, monkeypatch):
    monkeypatch.setenv("PINKY_RESUME_FAILSAFE", request.param)
    registry = AgentRegistry(str(tmp_path / "registry.db"))
    registry.register("worker", working_dir=str(tmp_path / "worker"))
    try:
        yield registry
    finally:
        registry.close()


@asynccontextmanager
async def worker(tmp_path):
    session = _plain_session(working_dir=str(tmp_path))
    session._use_app_server = True
    client, reader, writer = make_client(notification_handler=session._on_appserver_notification)
    client.set_transport_closed_handler(session._on_appserver_transport_closed)
    session._app_client = client
    session._app_proc = SimpleNamespace(
        returncode=None, kill=Mock(), wait=AsyncMock(return_value=0),
    )
    session._state_machine._state = SessionState.CONNECTED
    session._start_worker()
    try:
        yield session, reader, writer
    finally:
        await session.disconnect()
        await client.close()


async def start(session, reader, writer, prompt, accept, *, block=False):
    delivery = await session.send_scheduler_prompt(prompt, on_accept=accept)
    await _settle()
    thread, = writer.frames()
    assert thread["method"] == "thread/start"
    release = asyncio.Event()
    if block:
        writer.drain = release.wait
    _feed(reader, {"id": thread["id"], "result": {"thread": {"id": "thread"}}})
    await _settle()
    _, turn = writer.frames()
    assert turn["method"] == "turn/start"
    assert not delivery.done()
    return delivery, turn["id"], release


def reply(reader, request_id, *, response="success", burst=False):
    if response == "success":
        _feed(reader, {"id": request_id, "result": {"turn": {"id": "current"}}})
    elif response == "bare":
        _feed(reader, {"id": request_id})
    elif response == "error":
        _feed(reader, {"id": request_id, "error": {"code": -1, "message": "rejected"}})
    else:
        # An unrelated success must never count as the missing reply.
        _feed(reader, {"id": request_id + 1, "result": {"turn": {"id": "other"}}})
    if burst:
        delta = {"method": "item/agentMessage/delta", "params": {"turnId": "current", "delta": "x"}}
        reader.feed_data((json.dumps(delta) + "\n").encode() * 4097)


def complete(reader):
    _feed(reader, {"method": "turn/completed", "params": {
        "threadId": "thread", "turn": {"id": "current", "status": "completed"},
    }})


@pytest.mark.parametrize("edge", ["eof", "cancel", "disconnect"])
@pytest.mark.parametrize("burst", [False, True], ids=["quiet", "burst"])
@pytest.mark.parametrize("response", ["success", "bare", "error", "missing"])
async def test_blocked_drain_replay_depends_on_reply(ledger, tmp_path, edge, burst, response):
    row = fire(ledger)
    owner = ScheduleWakeReceipt(ledger, row.schedule_id, row.fired_at)
    confirm = Mock(wraps=ledger.confirm_pending_schedule_wake_by_fire)
    ledger.confirm_pending_schedule_wake_by_fire = confirm
    async with worker(tmp_path) as (session, reader, first):
        task = session._worker_task
        delivery, rid, _ = await start(session, reader, first, row.prompt, owner.accept, block=True)
        reply(reader, rid, response=response, burst=burst)
        if edge == "eof":
            reader.feed_eof()
        # Let the reader process the whole chunk before the writer can unwind.
        await asyncio.sleep(0)
        received = delivery.done() and delivery.result()
        if edge == "cancel":
            task.cancel()
        elif edge == "disconnect":
            await session.disconnect()
        await asyncio.wait_for(task, 2)

    stored = ledger.get_schedule_wake_by_fire(row.schedule_id, row.fired_at)
    pending = {r.id for r in ledger.list_pending_schedule_wakes("worker")}
    accepted = response in ("success", "bare")
    confirms = confirm.call_count

    async with worker(tmp_path) as (fresh, reader, second):
        async def replay(agent, session_id, prompt, *, schedule_receipt):
            assert (schedule_receipt.schedule_id, schedule_receipt.fired_at) == (
                row.schedule_id, row.fired_at,
            )
            receipt, rid, _ = await start(fresh, reader, second, prompt, schedule_receipt.accept)
            reply(reader, rid)
            complete(reader)
            return await receipt

        scheduler = AgentScheduler(ledger, wake_callback=replay)
        await asyncio.wait_for(scheduler._replay_pending_locked("worker"), 2)

    prompts = [
        frame["params"]["input"][0]["text"]
        for frame in first.frames() + second.frames() if frame["method"] == "turn/start"
    ]
    assert prompts == [row.prompt] * (1 if accepted else 2)
    assert received is accepted and delivery.result() is accepted
    assert confirms == int(accepted)
    assert bool(stored.accepted_at) is accepted
    assert stored.turn_ended_at == (0 if accepted else None)
    assert (row.id in pending) is not accepted


async def test_success_is_durable_before_drain_then_finishes_once(ledger, tmp_path):
    row = fire(ledger)
    owner = ScheduleWakeReceipt(ledger, row.schedule_id, row.fired_at)
    confirm = Mock(wraps=ledger.confirm_pending_schedule_wake_by_fire)
    ledger.confirm_pending_schedule_wake_by_fire = confirm
    async with worker(tmp_path) as (session, reader, writer):
        delivery, rid, release = await start(
            session, reader, writer, row.prompt, owner.accept, block=True,
        )
        reply(reader, rid)
        reply(reader, rid)
        await asyncio.sleep(0)
        stored = ledger.get_schedule_wake_by_fire(row.schedule_id, row.fired_at)
        assert stored.accepted_at > 0 and stored.turn_ended_at == 0
        assert delivery.result() is True
        release.set()
        await _settle()
        complete(reader)
        await _settle()
        assert ledger.get_schedule_wake_by_fire(row.schedule_id, row.fired_at).turn_ended_at > 0
        confirm.assert_called_once()
