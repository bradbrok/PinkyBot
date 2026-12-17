"""Exercise submission races with the real JSON-RPC reader and a fixture ledger."""

import asyncio
import gc
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from pinky_daemon import codex_session
from pinky_daemon.agent_registry import AgentRegistry
from pinky_daemon.api_readiness import ApiReadiness, DeferredPrompt
from pinky_daemon.scheduler import ScheduleWakeReceipt
from tests.test_codex_app_server import _feed, _settle, make_client
from tests.test_codex_session import _patch_ensure, _plain_session
from tests.test_scheduler_busy_bound import fire

pytestmark = pytest.mark.asyncio


class Turn:
    def __init__(self, tmp_path):
        self.api = SimpleNamespace(started=True, should_exit=False)
        self.gate = ApiReadiness()
        self.gate.attach(self.api)
        self.session = _plain_session(working_dir=str(tmp_path), api_readiness=self.gate)
        self.session._use_app_server = True
        self.session._terminalize_dead = AsyncMock()
        self.client, self.reader, self.writer = make_client(
            notification_handler=self.session._on_appserver_notification,
        )
        self.client.set_transport_closed_handler(self.session._on_appserver_transport_closed)
        _patch_ensure(self.session, self.client)
        self.registry = AgentRegistry(str(tmp_path / "registry.db"))
        self.registry.register("worker", working_dir=str(tmp_path / "worker"))
        self.row = fire(self.registry)
        owner = ScheduleWakeReceipt(self.registry, self.row.schedule_id, self.row.fired_at)
        self.confirm = Mock(wraps=self.registry.confirm_pending_schedule_wake_by_fire)
        self.registry.confirm_pending_schedule_wake_by_fire = self.confirm
        self.accept = owner.accept
        self.render = Mock(return_value=self.row.prompt)
        self.delivery = asyncio.get_running_loop().create_future()
        self.task = None

    def methods(self):
        return [frame["method"] for frame in self.writer.frames()]

    def reply(self, **result):
        _feed(self.reader, {"id": self.writer.frames()[-1]["id"], "result": result})

    def overflow(self, *, with_id=True):
        params = {"threadId": "thr", "delta": "x"}
        if with_id:
            params["turnId"] = "current"
        for _ in range(codex_session.APP_SERVER_EARLY_EVENT_LIMIT + 1):
            _feed(self.reader, {"method": "item/agentMessage/delta", "params": params})

    async def begin(self, *, resume=False, thread_only=False):
        if resume:
            self.session.codex_session_id = "thr"
        self.task = asyncio.create_task(self.session._exec_codex(
            DeferredPrompt("preview", self.render),
            scheduler_delivery=self.delivery, scheduler_accept=self.accept,
        ))
        await _settle()
        assert self.methods() == ["thread/resume" if resume else "thread/start"]
        self.waiter = self.session._turn_done
        if not thread_only:
            self.reply(thread={"id": "thr"})
            await _settle()
            assert self.methods()[-1] == "turn/start"

    def assert_accepted_once(self):
        assert self.methods() == ["thread/start", "turn/start"]
        assert self.delivery.result() is True
        self.confirm.assert_called_once()
        stored = self.registry.get_schedule_wake_by_fire(self.row.schedule_id, self.row.fired_at)
        assert stored.accepted_at > 0 and stored.turn_ended_at == 0
        assert self.row.id not in {r.id for r in self.registry.list_pending_schedule_wakes("worker")}


@pytest.fixture(params=["0", "1"], ids=["recovery-off", "recovery-on"])
async def turn(request, tmp_path, monkeypatch):
    monkeypatch.setenv("PINKY_RESUME_FAILSAFE", request.param)
    monkeypatch.setattr(codex_session, "APP_SERVER_EARLY_EVENT_LIMIT", 3)
    case = Turn(tmp_path)
    try:
        yield case
    finally:
        if case.task is not None:
            case.task.cancel()
            await asyncio.gather(case.task, return_exceptions=True)
        await case.client.close()
        await case.gate.close()
        case.registry.close()


async def test_cancel_after_start_reply_keeps_acceptance(turn):
    await turn.begin()
    # Registered after the RPC waiter, so cancellation follows its wake-up.
    pending, = turn.client._pending.values()
    pending.add_done_callback(lambda _: turn.task.cancel())
    turn.reply(turn={"id": "current"})
    with pytest.raises(asyncio.CancelledError):
        await turn.task
    turn.assert_accepted_once()
    assert turn.waiter.done()


async def test_cancel_after_rpc_error_leaves_no_unobserved_exception(turn):
    loop = asyncio.get_running_loop()
    previous = loop.get_exception_handler()
    errors = []
    loop.set_exception_handler(lambda _, context: errors.append(context["message"]))
    try:
        await turn.begin()
        pending, = turn.client._pending.values()
        pending.add_done_callback(lambda _: turn.task.cancel())
        _feed(turn.reader, {
            "id": turn.writer.frames()[-1]["id"], "error": {"code": -1, "message": "rejected"},
        })
        await asyncio.gather(turn.task, return_exceptions=True)
        del pending
        turn.task = None
        await _settle()
        gc.collect()
        await _settle()
        assert errors == []
        assert turn.delivery.result() is False
        assert turn.waiter.done()
    finally:
        loop.set_exception_handler(previous)


@pytest.mark.parametrize("resume", [False, True])
@pytest.mark.parametrize("with_id", [False, True])
@pytest.mark.parametrize("reply", ["absent", "before-overflow", "after-overflow"])
async def test_thread_overflow_fails_before_render_or_submission(turn, resume, with_id, reply):
    await turn.begin(resume=resume, thread_only=True)
    if reply == "before-overflow":
        turn.reply(thread={"id": "thr"})
    turn.overflow(with_id=with_id)
    if reply == "after-overflow":
        turn.reply(thread={"id": "thr"})
    await _settle()
    assert turn.methods() == ["thread/resume" if resume else "thread/start"]
    turn.render.assert_not_called()
    assert turn.task.done() and turn.client.is_closed
    result = turn.task.result()
    assert result.failed and "overflow" in result.errors[0]
    assert turn.delivery.result() is False
    turn.confirm.assert_not_called()


async def test_shutdown_after_thread_reply_refuses_submission(turn):
    await turn.begin(thread_only=True)
    turn.reply(thread={"id": "thr"})
    # The reader resolves the reply, then shutdown runs before the submitter.
    asyncio.get_running_loop().call_soon(setattr, turn.api, "should_exit", True)
    await _settle()
    assert turn.task.result().failed and turn.delivery.result() is False
    assert turn.methods() == ["thread/start"]
    turn.render.assert_not_called()
    assert turn.waiter.cancelled()


async def test_shutdown_cannot_run_between_readiness_check_and_write(turn):
    await turn.begin(thread_only=True)
    pending, = turn.client._pending.values()
    at_shutdown = []

    def stop(_):
        turn.api.should_exit = True
        at_shutdown.extend(turn.methods())

    # The submitter runs first. A separate task would write after shutdown.
    pending.add_done_callback(stop)
    turn.reply(thread={"id": "thr"})
    await _settle()
    assert turn.api.should_exit
    assert turn.methods() == at_shutdown == ["thread/start", "turn/start"]


@pytest.mark.parametrize("reply_after_overflow", [False, True])
async def test_overflow_during_turn_request_refuses_late_ack(turn, reply_after_overflow):
    await turn.begin()
    turn.overflow()
    if reply_after_overflow:
        turn.reply(turn={"id": "current"})
    # The reader must close the connection before any further RPC can start.
    await asyncio.sleep(0)
    assert turn.client.is_closed
    result = await asyncio.wait_for(turn.task, 1)
    assert result.failed and "overflow" in result.errors[0]
    assert turn.methods() == ["thread/start", "turn/start"]
    assert turn.delivery.result() is False
    turn.confirm.assert_not_called()


@pytest.mark.parametrize("blocked_drain", [False, True])
@pytest.mark.parametrize("success", [False, True])
async def test_overflow_after_start_reply_keeps_only_success(turn, blocked_drain, success):
    await turn.begin(thread_only=True)
    if blocked_drain:
        turn.writer.drain = asyncio.Event().wait
    turn.reply(thread={"id": "thr"})
    await _settle()
    assert turn.methods()[-1] == "turn/start"
    pending, = turn.client._pending.values()
    closed = []
    pending.add_done_callback(lambda _: closed.append(turn.client.is_closed))
    if success:
        turn.reply(turn={"id": "current"})
    else:
        _feed(turn.reader, {
            "id": turn.writer.frames()[-1]["id"], "error": {"code": -1, "message": "rejected"},
        })
    turn.overflow()
    await _settle()
    assert closed == [True]
    result = await asyncio.wait_for(turn.task, 1)
    assert result.failed and "overflow" in result.errors[0]
    if success:
        turn.assert_accepted_once()
    else:
        assert turn.delivery.result() is False
        turn.confirm.assert_not_called()


@pytest.mark.parametrize("resume", [False, True])
async def test_thread_reply_during_blocked_drain_cannot_submit_after_overflow(turn, resume):
    turn.writer.drain = asyncio.Event().wait
    await turn.begin(resume=resume, thread_only=True)
    turn.reply(thread={"id": "thr"})
    turn.overflow()
    await _settle()
    assert turn.client.is_closed
    result = await asyncio.wait_for(turn.task, 1)
    assert result.failed and "overflow" in result.errors[0]
    assert turn.session.codex_session_id == "thr"
    assert turn.methods() == ["thread/resume" if resume else "thread/start"]
    turn.render.assert_not_called()
    assert turn.delivery.result() is False


@pytest.mark.parametrize("accepted", [False, True], ids=["thread-pending", "turn-accepted"])
async def test_overflow_stops_buffered_thread_notification(turn, accepted):
    await turn.begin(thread_only=not accepted)
    session = turn.session

    def handles():
        return session.codex_session_id, session.resume_handle, session._pending_resume_handle_update

    before = handles()
    dispatched = AsyncMock(wraps=session._on_appserver_notification)
    turn.client._notification_handler = dispatched
    # Queue all frames before waking the reader.
    if accepted:
        turn.reply(turn={"id": "current"})
    turn.overflow()
    _feed(turn.reader, {"method": "thread/started", "params": {"thread": {"id": "late-thread"}}})

    result = await asyncio.wait_for(turn.task, 1)
    assert result.failed and "overflow" in result.errors[0]
    assert turn.delivery.result() is accepted
    assert handles() == before
    # Resume filtering can hide a late frame after dispatch. The reader must stop first.
    assert "thread/started" not in [call.args[0] for call in dispatched.await_args_list]
