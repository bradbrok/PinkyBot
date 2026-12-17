"""A positive paste receipt and the end of its consuming turn are separate facts."""

import asyncio
import json
import sqlite3
from unittest.mock import AsyncMock, MagicMock

import pytest

from pinky_daemon import api
from pinky_daemon.agent_registry import AgentRegistry
from pinky_daemon.scheduler import AgentScheduler, ScheduleWakeReceipt
from pinky_daemon.tmux_session import _QueuedTurn
from pinky_daemon.tmux_transcript import TmuxTranscriptTailer
from pinky_daemon.turn_response import TurnResponse
from pinky_daemon.wake_prompt import WakeReason
from tests.test_codex_scheduler_idle_receipt import (
    _append,
    _complete,
    _paste,
    _read,
    _schedule_fire,
    _start,
)
from tests.test_codex_scheduler_idle_receipt import (
    harness as harness,
)
from tests.test_scheduler_busy_bound import (
    NOW,
    accept_fire,
    assert_owed_context,
    fire,
    pasted_fire,
    pasted_line,
    same_schedule_fire,
    session,
    unpasted_line,
)
from tests.test_scheduler_busy_bound import (
    clock as clock,
)
from tests.test_scheduler_busy_bound import (
    wake_context_app as wake_context_app,
)
from tests.test_scheduler_busy_bound import (
    wake_context_clock as wake_context_clock,
)
from tests.test_tmux_fold_remove_consumption import _emit_fold_chain, _emit_live, _queue_entry


def interrupted_line(row):
    return (
        f"- {row.name} (pending #{row.id}, fired_at={row.fired_at}): "
        "reached the previous session, but that turn failed or was cut off by the restart. "
        "It may not have run. Check before redoing."
    )


@pytest.fixture
async def pane(tmp_path, monkeypatch, clock):
    ss, tmux = session(tmp_path)
    monkeypatch.setattr(ss, "_context_lock_path", lambda: tmp_path / "absent.lock")
    path = tmp_path / "transcript.jsonl"
    path.touch()
    ss._tailer = TmuxTranscriptTailer(path, ss._handle_turn_complete, on_entry=ss._on_transcript_entry)
    try:
        yield ss, tmux, path
    finally:
        await ss.disconnect()


async def deliver(pane, registry, row, *, busy=True):
    ss, tmux, path = pane
    if busy:
        # A different prompt owns the FIFO head when the busy bound expires.
        await ss._deliver_turn(_QueuedTurn(prompt="running", internal=True))
        assert ss._scheduler_pane_busy()
    else:
        ss._inflight_tool_calls.clear()
        ss._config.live_status_fn = lambda: {"status": "idle", "last_updated": NOW}
        assert not ss._scheduler_pane_busy()
    durable = ScheduleWakeReceipt(registry, row.schedule_id, row.fired_at)
    receipt = await ss.send_scheduler_prompt(
        row.prompt, on_accept=durable.accept, busy_deliver_at=row.fired_at + 600,
    )
    await asyncio.wait_for(asyncio.gather(*ss._scheduler_delivery_tasks), timeout=3)
    tmux.paste_text.assert_awaited_with(row.prompt, enter=True)
    assert not receipt.done()
    if busy:
        _emit_fold_chain(ss, path, row.prompt, attachment_first=False)
    else:
        _emit_live(ss, path, {"type": "user", "message": {"role": "user", "content": row.prompt}})
    assert receipt.done() and receipt.result() is True
    assert registry.get_schedule_wake_by_fire(row.schedule_id, row.fired_at).accepted_at == NOW


async def test_interrupted_fold_is_advisory_on_every_restart(pane, wake_context_app):
    ss, tmux, _ = pane
    registry = wake_context_app.state.agents
    row = fire(registry, at=NOW - 700)
    await deliver(pane, registry, row)
    await ss.disconnect()
    # The retained session can later see a Stop belonging to the replacement.
    await ss._handle_turn_complete(TurnResponse(text="replacement"))
    for reason in WakeReason:
        text = wake_context_app.state._build_streaming_wake_context("worker", reason)
        assert text.splitlines().count(interrupted_line(row)) == 1
        assert row.prompt not in text
    assert not registry.list_pending_schedule_wakes("worker", include_parked=True)
    wake = AsyncMock()
    restarted = AgentScheduler(registry, wake_callback=wake)
    await restarted._replay_pending_locked("worker")
    wake.assert_not_awaited()
    assert tmux.paste_text.await_count == 2  # Original prompt and a single busy paste.


@pytest.mark.parametrize("busy", [True, False], ids=["fold", "idle"])
async def test_turn_end_survives_reconfirmation_and_reopen(
    pane, wake_context_app, clock, busy,
):
    registry = wake_context_app.state.agents
    row = fire(registry, at=NOW - 700)
    await deliver(pane, registry, row, busy=busy)
    clock.now += 5
    await pane[0]._handle_turn_complete(TurnResponse(text="done"))
    assert registry.confirm_pending_schedule_wake(row.id)
    accept_fire(registry, row)
    await pane[0].disconnect()
    assert_owed_context(wake_context_app, [row], [], commit=True)
    reopened = AgentRegistry(registry._db_path)
    try:
        stored = reopened.get_schedule_wake_by_fire(row.schedule_id, row.fired_at)
        assert stored.accepted_at == NOW
        assert getattr(stored, "turn_ended_at", None) == clock.now
    finally:
        reopened.close()


async def test_daemon_restart_keeps_unfinished_one_shot(pane, tmp_path, wake_context_clock):
    db = str(tmp_path / "api.db")
    registry = AgentRegistry(api._derive_api_store_manifest(db)["agents"].path)
    try:
        registry.register("worker")
        row = fire(registry, at=NOW - 700)
        assert registry.update_schedule(row.schedule_id, one_shot=True)
        assert registry.toggle_schedule(row.schedule_id, False)
        await deliver(pane, registry, row)
    finally:
        registry.close()
    app = api.create_api(default_working_dir=str(tmp_path), db_path=db)
    try:
        assert_owed_context(app, [row], [interrupted_line(row)], commit=False)
        assert not app.state.agents.list_pending_schedule_wakes("worker")
    finally:
        app.state.agents.close()


async def test_only_strictly_later_recurring_acceptance_hides_interruption(
    pane, wake_context_app,
):
    registry = wake_context_app.state.agents
    row = fire(registry, at=NOW - 700)
    await deliver(pane, registry, row)
    # Accounting can confirm the exact same receipt again, through either path.
    assert registry.confirm_pending_schedule_wake(row.id)
    accept_fire(registry, row)
    assert registry.get_schedule(row.schedule_id).last_accepted_fired_at == row.fired_at
    assert_owed_context(wake_context_app, [row], [interrupted_line(row)], commit=False)
    later = same_schedule_fire(registry, row, row.fired_at + 60)
    accept_fire(registry, later)
    assert_owed_context(wake_context_app, [row, later], [], commit=True)


async def test_interruption_window_begins_at_acceptance(pane, wake_context_app, wake_context_clock):
    registry = wake_context_app.state.agents
    row = fire(registry, at=NOW - 700)
    await deliver(pane, registry, row)
    wake_context_clock.now = NOW + api.ABANDONED_PASTE_OWED_WINDOW_SECONDS - 1
    assert_owed_context(wake_context_app, [row], [interrupted_line(row)], commit=False)
    wake_context_clock.now += 1
    assert_owed_context(wake_context_app, [row], [], commit=True)


async def test_dequeue_after_stop_belongs_to_the_next_turn(pane, wake_context_app):
    ss, _, path = pane
    registry = wake_context_app.state.agents
    row = fire(registry, at=NOW - 700)
    durable = ScheduleWakeReceipt(registry, row.schedule_id, row.fired_at)
    receipt = await ss.send_scheduler_prompt(
        row.prompt, on_accept=durable.accept, busy_deliver_at=NOW - 1,
    )
    await asyncio.wait_for(asyncio.gather(*ss._scheduler_delivery_tasks), timeout=3)
    _emit_live(ss, path, _queue_entry("enqueue", row.prompt))
    await ss._handle_turn_complete(TurnResponse(text="previous turn"))
    assert not receipt.done()
    _emit_live(ss, path, _queue_entry("dequeue"))
    assert receipt.result() is True
    assert_owed_context(wake_context_app, [row], [interrupted_line(row)], commit=False)
    # The preceding Stop already popped the routing entry.
    await ss._handle_turn_complete(TurnResponse(text="scheduled turn"))
    assert_owed_context(wake_context_app, [row], [], commit=False)


async def test_interrupted_line_preserves_existing_owed_lines_and_transport_defaults(
    pane, wake_context_app,
):
    registry = wake_context_app.state.agents
    lost = fire(registry, at=NOW - 800, name="unconfirmed")
    pasted_fire(registry, lost)
    row = fire(registry, at=NOW - 700)
    await deliver(pane, registry, row)
    other = fire(registry, at=NOW - 600, name="untracked")
    assert ScheduleWakeReceipt(registry, other.schedule_id, other.fired_at).accept()
    late = fire(registry, at=NOW - 550, name="late")
    probe = ScheduleWakeReceipt(registry, late.schedule_id, late.fired_at)
    turn = _QueuedTurn(prompt=late.prompt, scheduler_accept=probe.accept)
    assert pane[0]._mark_transport_accepted(turn, evidence="idle_phantom_probe")
    waiting = fire(registry, at=NOW - 500, name="waiting")
    for commit in (False, True):
        assert_owed_context(
            wake_context_app, [lost, row, other, late, waiting],
            [pasted_line(lost), interrupted_line(row), unpasted_line(waiting)], commit=commit,
        )


async def test_migration_does_not_reclassify_old_acceptances(pane, tmp_path, wake_context_clock):
    db = str(tmp_path / "api.db")
    path = api._derive_api_store_manifest(db)["agents"].path
    with sqlite3.connect(path) as old:
        old.execute("""CREATE TABLE pending_schedule_wakes (
            id INTEGER PRIMARY KEY, schedule_id INTEGER NOT NULL, agent_name TEXT NOT NULL,
            schedule_name TEXT, prompt TEXT, fired_at REAL, created_at REAL, accepted_at REAL DEFAULT 0,
            pasted_at REAL DEFAULT 0, pasted_session_id TEXT DEFAULT '', UNIQUE(schedule_id, fired_at))""")
        old.execute(
            "INSERT INTO pending_schedule_wakes VALUES (1, 90, 'worker', 'old', '', ?, ?, ?, ?, 's')",
            (NOW - 800, NOW - 800, NOW, NOW - 5),
        )
    app = api.create_api(default_working_dir=str(tmp_path), db_path=db)
    registry = app.state.agents
    try:
        registry.register("worker")
        legacy = registry.get_schedule_wake_by_fire(90, NOW - 800)
        assert registry.confirm_pending_schedule_wake(legacy.id)
        row = fire(registry, at=NOW - 700)
        await deliver(pane, registry, row)
        assert_owed_context(app, [legacy, row], [interrupted_line(row)], commit=True)
    finally:
        registry.close()


@pytest.mark.parametrize("reason", ["stop_failure:unavailable", "turn_aborted", "error"])
async def test_failed_or_interrupted_stop_leaves_wake_unfinished(pane, wake_context_app, reason):
    registry = wake_context_app.state.agents
    row = fire(registry, at=NOW - 700)
    await deliver(pane, registry, row)
    ss = pane[0]
    if reason.startswith("stop_failure:"):
        assert await ss.handle_stop_failure("unavailable")
    else:
        await ss._handle_turn_complete(TurnResponse(stop_reason=reason))
    # A later, unrelated success must not clear the warning.
    await ss._handle_turn_complete(TurnResponse(stop_reason="end_turn"))
    assert_owed_context(wake_context_app, [row], [interrupted_line(row)], commit=False)


@pytest.mark.parametrize("transport", ["exec", "app-server"])
@pytest.mark.parametrize("outcome", ["cut-off", "completed", "failed", "interrupted"])
async def test_codex_receipt_needs_successful_turn_end(
    wake_context_app, clock, tmp_path, monkeypatch, transport, outcome,
):
    from tests.test_codex_session import _FakeAppClient, _patch_ensure, _plain_session

    registry = wake_context_app.state.agents
    row = fire(registry)
    durable = ScheduleWakeReceipt(registry, row.schedule_id, row.fired_at)
    ss = _plain_session(working_dir=str(tmp_path))
    ss._use_app_server = transport == "app-server"
    if ss._use_app_server:
        _patch_ensure(ss, _FakeAppClient(ss, []))
    else:
        proc = MagicMock(stderr=None, returncode=0)
        proc.stdin.drain = AsyncMock()
        proc.stdin.wait_closed = AsyncMock()
        proc.stdout = asyncio.StreamReader()
        proc.wait = AsyncMock(return_value=0)
        monkeypatch.setattr(ss, "_build_codex_env", lambda: {})
        monkeypatch.setattr(ss, "_build_codex_cmd", lambda: ["fixture"])
        monkeypatch.setattr(asyncio, "create_subprocess_exec", AsyncMock(return_value=proc))

    receipt = asyncio.get_running_loop().create_future()
    task = asyncio.create_task(ss._exec_codex(
        row.prompt, scheduler_delivery=receipt, scheduler_accept=durable.accept,
    ))
    try:
        assert await asyncio.wait_for(receipt, timeout=3) is True
        assert not task.done()
        if outcome == "cut-off":
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        else:
            if ss._use_app_server:
                await ss._on_appserver_notification("turn/completed", {"turn": {"status": outcome}})
            else:
                proc.stdout.feed_data(json.dumps({"type": "turn." + outcome}).encode() + b"\n")
                proc.stdout.feed_eof()
            result = await asyncio.wait_for(task, timeout=3)
            assert result.failed == (outcome != "completed")
    finally:
        if not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
    stored = registry.get_schedule_wake_by_fire(row.schedule_id, row.fired_at)
    assert stored.accepted_at == NOW
    assert not registry.list_pending_schedule_wakes("worker")
    if outcome == "completed":
        assert_owed_context(wake_context_app, [row], [], commit=False)
        assert getattr(stored, "turn_ended_at", None) == NOW
    else:
        assert_owed_context(wake_context_app, [row], [interrupted_line(row)], commit=False)


@pytest.mark.parametrize("reason", ["task_complete", "turn_aborted"])
async def test_codex_tmux_only_success_closes_wake(wake_context_app, tmp_path, clock, reason):
    from pinky_daemon.codex_tmux_session import CodexTmuxSession

    registry = wake_context_app.state.agents
    row = fire(registry, at=NOW - 700)
    durable = ScheduleWakeReceipt(registry, row.schedule_id, row.fired_at)
    ss, _ = session(tmp_path, CodexTmuxSession)
    try:
        receipt = await ss.send_scheduler_prompt(
            row.prompt, on_accept=durable.accept, busy_deliver_at=NOW - 1,
        )
        await asyncio.wait_for(asyncio.gather(*ss._scheduler_delivery_tasks), timeout=3)
        ss._on_transcript_entry({
            "type": "event_msg", "payload": {"type": "user_message", "message": row.prompt},
        })
        assert receipt.result() is True
        assert_owed_context(wake_context_app, [row], [interrupted_line(row)], commit=False)
        await ss._handle_turn_complete(TurnResponse(stop_reason=reason))
        expected = [] if reason == "task_complete" else [interrupted_line(row)]
        assert_owed_context(wake_context_app, [row], expected, commit=True)
    finally:
        await ss.disconnect()


async def test_blocked_commit_rolls_back_and_keeps_warning(pane, wake_context_app):
    registry = wake_context_app.state.agents
    row = fire(registry, at=NOW - 700)
    await deliver(pane, registry, row)
    db = registry._db
    db.execute("PRAGMA busy_timeout=50")
    reader = sqlite3.connect(registry._db_path, timeout=0.05)
    query = "SELECT turn_ended_at FROM pending_schedule_wakes WHERE id=?"
    try:
        reader.execute("BEGIN")
        assert reader.execute(query, (row.id,)).fetchone() == (0,)
        await pane[0]._handle_turn_complete(TurnResponse(stop_reason="end_turn"))
        reader.rollback()
        assert not db.in_transaction
        assert reader.execute(query, (row.id,)).fetchone() == (0,)
        reader.execute("BEGIN IMMEDIATE")
        reader.rollback()
        assert_owed_context(wake_context_app, [row], [interrupted_line(row)], commit=False)
    finally:
        reader.close()
        db.rollback()


async def test_blocked_writer_waits_once_for_three_folds(pane, wake_context_app, monkeypatch):
    ss, _, path = pane
    registry = wake_context_app.state.agents
    rows = [fire(registry, name=f"fold-{i}", at=NOW - 700 + i) for i in range(3)]
    await deliver(pane, registry, rows[0])
    for row in rows[1:]:
        owner = ScheduleWakeReceipt(registry, row.schedule_id, row.fired_at)
        receipt = await ss.send_scheduler_prompt(
            row.prompt, on_accept=owner.accept, busy_deliver_at=NOW - 1,
        )
        await asyncio.wait_for(asyncio.gather(*ss._scheduler_delivery_tasks), timeout=3)
        _emit_fold_chain(ss, path, row.prompt, attachment_first=False)
        assert receipt.result() is True

    # Count attempts under real contention rather than timing the event loop.
    registry._db.execute("PRAGMA busy_timeout=50")
    write = MagicMock(wraps=registry.mark_schedule_wake_turn_ended)
    monkeypatch.setattr(registry, "mark_schedule_wake_turn_ended", write)
    writer = sqlite3.connect(registry._db_path)
    try:
        writer.execute("BEGIN IMMEDIATE")
        await ss._handle_turn_complete(TurnResponse(stop_reason="end_turn"))
    finally:
        writer.close()
    assert write.call_count == 1
    assert not registry._db.in_transaction
    await ss._handle_turn_complete(TurnResponse(stop_reason="end_turn"))
    assert_owed_context(wake_context_app, rows, list(map(interrupted_line, rows)), commit=False)


@pytest.mark.parametrize("stale,actual", [
    ("task_complete", "turn_aborted"),
    ("task_complete", "task_complete"),
    ("turn_aborted", "task_complete"),
])
async def test_stale_codex_tmux_stop_keeps_current_receipt(harness, stale, actual):
    await _start(harness, "old")
    await _complete(harness, "old")
    _, row, owner = _schedule_fire(harness)
    _, receipt = await _paste(harness, prompt=row.prompt, on_accept=owner.accept)
    await _start(harness, "current")
    _append(harness, {"type": "user_message", "message": row.prompt})
    await _read(harness)
    assert receipt.result() is True
    for kind, turn_id in [(stale, "old"), (actual, "current")]:
        if kind == "task_complete":
            await _complete(harness, turn_id)
        else:
            _append(harness, {"type": kind, "turn_id": turn_id})
            await _read(harness)
        stored = harness.registry.get_schedule_wake_by_fire(row.schedule_id, row.fired_at)
        assert (stored.turn_ended_at > 0) == (turn_id == "current" and kind == "task_complete")


@pytest.mark.parametrize("before_reply", [False, True])
async def test_stale_app_server_completion_cannot_finish_current_wake(
    wake_context_app, clock, tmp_path, before_reply,
):
    from tests.test_codex_session import _FakeAppClient, _patch_ensure, _plain_session

    registry = wake_context_app.state.agents
    for completed_id in ("t0", "t1"):
        ss = _plain_session(working_dir=str(tmp_path))
        ss._use_app_server = True
        row = fire(registry, name=f"step-{completed_id}")
        owner = ScheduleWakeReceipt(registry, row.schedule_id, row.fired_at)
        notification = ("turn/completed", {
            "threadId": "thr-1", "turn": {"id": completed_id, "status": "completed"},
        })
        # The fixture returns t1 for turn/start.
        _patch_ensure(ss, _FakeAppClient(ss, [notification] if before_reply else []))
        receipt = asyncio.get_running_loop().create_future()
        task = asyncio.create_task(ss._exec_codex(
            row.prompt, scheduler_delivery=receipt, scheduler_accept=owner.accept,
        ))
        assert await asyncio.wait_for(receipt, 3)
        if not before_reply:
            await ss._on_appserver_notification(*notification)
        if completed_id == "t0":
            assert not ss._turn_done.done()
            assert not task.done()
            await ss._on_appserver_notification("turn/completed", {
                "threadId": "thr-1", "turn": {"id": "t1", "status": "interrupted"},
            })
        await asyncio.wait_for(task, 3)
        stored = registry.get_schedule_wake_by_fire(row.schedule_id, row.fired_at)
        assert (stored.turn_ended_at > 0) == (completed_id == "t1")
