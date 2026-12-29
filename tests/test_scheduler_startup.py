"""Cron recovery across a closed and reopened SQLite registry."""

import time
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from pinky_daemon import agent_registry, api, scheduler
from pinky_daemon.agent_registry import AgentRegistry
from pinky_daemon.scheduler import AgentScheduler
from tests.test_schedule_fire_trace import rows as trace_rows
from tests.test_scheduler_busy_bound import assert_owed_context
from tests.test_scheduler_survival import until

KEY = "scheduler_last_cron_minute"
NOW = int(datetime.fromisoformat("2026-12-28T22:03:00+00:00").timestamp())
DUE = NOW - 180
LATE = "[Late wake: due 2026-12-28 14:00 PST, the daemon was down]\n"
MISSED = "missed while the daemon was down, not fired"


@pytest.fixture
async def boot(tmp_path, monkeypatch):
    db = str(tmp_path / "registry.db")
    b = SimpleNamespace(now=NOW - 8 * 3600, fired=[], send=AsyncMock(return_value=True))
    for module in (scheduler, agent_registry, api):
        monkeypatch.setattr(module, "time", SimpleNamespace(**{**vars(time), "time": lambda: b.now}))
    b.reg = AgentRegistry(db)
    b.reg.register("worker", working_dir=str(tmp_path / "worker"))
    b.reg.set_setting(KEY, str(b.now))
    b.engine = None

    async def wake(name, session_id, prompt):
        b.fired.append(prompt)
        return True

    def add(name, cron="0 14 * * *", **kwargs):
        return b.reg.add_schedule("worker", cron, name=name, prompt=name, **kwargs)

    async def reopen(now=NOW, **kwargs):
        if b.engine:
            await b.engine.stop()
        b.reg.close()
        b.now = now
        b.reg = AgentRegistry(db)
        b.engine = AgentScheduler(
            b.reg, wake_callback=wake, direct_send_callback=b.send, tick_interval=3600, **kwargs,
        )
        return b.engine

    async def start(now=NOW, **kwargs):
        engine = await reopen(now, **kwargs)
        await engine.start()
        await until(
            lambda: engine.last_tick_completed_at is not None
            and not engine._pending_replay_tasks and not engine._schedule_delivery_tasks
        )

    b.add, b.reopen, b.start = add, reopen, start
    try:
        yield b
    finally:
        if b.engine:
            await b.engine.stop()
        b.reg.close()


async def test_latest_slot_claimed_at_restart_once_across_two_boots(boot):
    row = boot.add("hourly", "0 * * * *")
    boot.reg.delete_setting(KEY)
    await boot.start(DUE - 7201)
    assert not boot.fired and boot.reg.get_setting(KEY) == str(DUE - 7260)
    await boot.start()
    assert boot.fired == [LATE + "hourly"]
    assert boot.reg.get_schedule(row.id).last_run == NOW
    fire, = boot.reg.list_schedule_wake_ledger()
    assert fire.fired_at == fire.accepted_at == NOW
    assert fire.prompt == LATE + "hourly"
    trace, = trace_rows(boot.reg)
    assert trace["fire_id"] == fire.id
    assert trace["scheduled_minute"] == "2026-12-28T14:00:00-08:00"
    assert trace["late_fire"] and trace["lateness_s"] == 180
    await boot.start(NOW + 60)
    assert boot.fired == [LATE + "hourly"]


@pytest.mark.parametrize("delay", [60, 120, 121, 180])
async def test_recovered_one_shot_late_line_and_disable(boot, delay):
    once = boot.add("one\ntwo", one_shot=True)
    await boot.start(DUE + delay)
    assert boot.fired == [(LATE if delay > 120 else "") + once.prompt]
    assert not boot.reg.get_schedule(once.id).enabled


async def test_live_one_shot_crash_at_claim_commit(boot, monkeypatch):
    once = boot.add("once", "* * * * *", one_shot=True)
    claim = boot.reg.claim_schedule_fire

    def crash(*args, **kwargs):
        assert claim(*args, **kwargs)[0]
        raise RuntimeError("process exit")

    monkeypatch.setattr(boot.reg, "claim_schedule_fire", crash)
    with pytest.raises(RuntimeError, match="process exit"):
        await AgentScheduler(boot.reg)._check_schedules(NOW - 60)
    await boot.start()
    assert not boot.reg.get_schedule(once.id).enabled
    assert boot.fired == ["once"]
    assert len(boot.reg.list_schedule_wake_ledger()) == 1


async def test_direct_sends_and_expired_one_shots(boot, capsys):
    recurring = boot.add("direct", direct_send=True, target_channel="test")
    missed = boot.add("direct-once", direct_send=True, target_channel="test", one_shot=True)
    expired = boot.add("expired", "3 8 * * *", one_shot=True)
    future = boot.add("future", "4 14 * * *", one_shot=True)
    boot.add("inside", "4 8 * * *", one_shot=True)
    await boot.start()
    assert len(boot.fired) == 1 and boot.fired[0].endswith("\ninside")
    boot.send.assert_not_awaited()
    assert boot.reg.get_schedule(recurring.id).enabled
    assert boot.reg.get_schedule(future.id).enabled
    assert f"schedule={recurring.id}" in capsys.readouterr().err
    for schedule, slot in [(missed, DUE), (expired, NOW - 6 * 3600)]:
        saved = boot.reg.get_schedule(schedule.id)
        assert not saved.enabled and not saved.last_run
        row = boot.reg.get_schedule_wake_by_fire(saved.id, slot)
        assert row.ledger_state == "abandoned" and row.abandoned_at == NOW
        assert row.last_error == MISSED and not row.attempts
    await boot.start(NOW + 10)
    await boot.engine._replay_pending_locked("worker")
    assert len(boot.fired) == 1 and not boot.reg.list_pending_schedule_wakes()
    boot.send.assert_not_awaited()
    health, = boot.reg.get_pending_schedule_wake_health()
    assert health["count"] == health["drain_parked_count"] == 0
    assert health["abandoned_count"] == 2
    assert len(boot.reg.list_schedule_wake_ledger(state="abandoned")) == 2


async def test_nearby_recurrence_current_priority_and_direct_current(boot, capsys):
    near = boot.add("soon", "0,8 14 * * *")
    boot.add("later", "0,9 14 * * *")
    boot.add("current", "0,3 14 * * *")
    boot.add("send", "0,3 14 * * *", direct_send=True, target_channel="test")
    await boot.start()
    assert boot.fired == [LATE + "later", "current"]
    boot.send.assert_awaited_once()
    assert not boot.reg.get_schedule(near.id).last_run
    assert capsys.readouterr().err.count(f"schedule={near.id} ") == 1


async def test_existing_debt_precedes_new_claim_and_busy_defers_both(boot):
    owed = boot.add("owed")
    boot.reg.persist_schedule_wake(
        owed.id, agent_name="worker", schedule_name=owed.name, prompt="original",
        fired_at=NOW - 60,
    )
    boot.add("next")
    busy = Mock(return_value=True)
    await boot.start(delivery_busy_fn=busy)
    assert not boot.fired
    assert [row.prompt for row in boot.reg.list_pending_schedule_wakes()] == [
        "original", LATE + "next",
    ]
    busy.return_value = False
    await boot.engine._replay_pending_for_agent("worker")
    assert boot.fired == ["original", LATE + "next"]


@pytest.mark.parametrize("terminal", [True, False])
async def test_only_nonterminal_debt_prevents_recovery(boot, terminal):
    schedule = boot.add("periodic")
    row, _ = boot.reg.persist_schedule_wake(
        schedule.id, agent_name="worker", schedule_name=schedule.name,
        prompt="old", fired_at=DUE - 60,
    )
    if terminal:
        assert boot.reg.park_pending_schedule_wake(row.id)
    else:
        assert boot.reg.drain_park_pending_schedule_wake(row.id)
    await boot.start()
    assert boot.fired == ([LATE + "periodic"] if terminal else [])
    assert len(boot.reg.list_schedule_wake_ledger()) == (2 if terminal else 1)


@pytest.mark.parametrize("value", [None, "bad", "0", "-60", str(NOW + 60), str(DUE - 1)])
async def test_bad_or_missing_checkpoint_only_checks_current(boot, value):
    boot.add("prior")
    boot.add("current", "3 14 * * *")
    if value is None:
        boot.reg.delete_setting(KEY)
    else:
        boot.reg.set_setting(KEY, value)
    await boot.start()
    assert boot.fired == ["current"]
    assert boot.reg.get_setting(KEY) == str(NOW)


async def test_empty_scan_writes_once_per_changed_minute_and_retries_io(boot, monkeypatch):
    engine = await boot.reopen()
    save = Mock(wraps=boot.reg.set_setting)
    monkeypatch.setattr(boot.reg, "set_setting", save)
    await engine._check_schedules(NOW + 12)
    await engine._check_schedules(NOW + 45)
    save.assert_called_once_with(KEY, str(NOW))
    save.side_effect = OSError("disk full")
    await engine._check_schedules(NOW + 65)
    assert boot.reg.get_setting(KEY) == str(NOW)
    save.side_effect = None
    await engine._check_schedules(NOW + 80)
    assert boot.reg.get_setting(KEY) == str(NOW + 60)


async def test_partial_startup_keeps_marker_and_retries_unclaimed_slot(boot, monkeypatch):
    before = boot.reg.get_setting(KEY)
    first = boot.add("first")
    boot.add("second")
    engine = await boot.reopen()
    claim = boot.reg.claim_schedule_fire

    def fail_second(*args, **kwargs):
        if kwargs["schedule_name"] == "second":
            raise OSError("unavailable")
        return claim(*args, **kwargs)

    monkeypatch.setattr(boot.reg, "claim_schedule_fire", fail_second)
    await engine.start()
    await until(lambda: engine.consecutive_tick_errors or engine.last_tick_completed_at)
    assert boot.reg.get_setting(KEY) == before
    assert boot.reg.get_schedule_wake_by_fire(first.id, NOW)
    monkeypatch.setattr(boot.reg, "claim_schedule_fire", claim)
    boot.now += 60
    await engine._check_schedules(boot.now)
    await until(lambda: not engine._pending_replay_tasks)
    assert boot.fired == [LATE + "first", LATE + "second"]
    assert boot.reg.get_setting(KEY) == str(boot.now)


async def test_creation_edit_reenable_and_last_run_fences(boot):
    changed = boot.add("edited", "30 15 * * *")
    rearmed = boot.add("rearmed", one_shot=True)
    claimed = boot.add("claimed")
    boot.add("unchanged")
    boot.now = DUE + 1
    boot.reg.update_schedule(changed.id, cron="0 14 * * *")
    boot.reg.toggle_schedule(rearmed.id, False)
    boot.reg.toggle_schedule(rearmed.id, True)
    boot.reg.update_schedule_last_run(claimed.id, DUE)
    boot.add("new", one_shot=True)
    await boot.start()
    assert boot.fired == [LATE + "unchanged"]
    assert len(boot.reg.list_schedule_wake_ledger()) == 1
    assert len(boot.reg.get_all_schedules()) == 5


async def test_stale_snapshot_loses_claim_or_abandonment(boot, monkeypatch):
    raced = boot.add("raced")
    edited = boot.add("changed", direct_send=True, one_shot=True)
    disabled = boot.add("disabled")
    await boot.reopen()
    snapshots = boot.reg.get_all_schedules()
    boot.reg.update_schedule_last_run(raced.id, NOW)
    boot.reg.update_schedule(edited.id, cron="0 15 * * *")
    boot.reg.toggle_schedule(disabled.id, False)
    monkeypatch.setattr(boot.reg, "get_all_schedules", lambda **kw: snapshots)
    await boot.engine.start()
    await until(lambda: boot.engine.last_tick_completed_at)
    assert not boot.reg.list_schedule_wake_ledger() and not trace_rows(boot.reg)
    assert boot.reg.get_schedule(edited.id).enabled


async def test_abandon_failure_rolls_back_disable(boot, capsys):
    missed = boot.add("missed", one_shot=True, direct_send=True)
    before = boot.reg.get_setting(KEY)
    await boot.reopen()
    boot.reg._db.execute("""CREATE TRIGGER fail BEFORE INSERT ON pending_schedule_wakes
                            BEGIN SELECT RAISE(ABORT, 'write failure'); END""")
    await boot.engine.start()
    await until(lambda: boot.engine.consecutive_tick_errors or boot.engine.last_tick_completed_at)
    assert "write failure" in capsys.readouterr().err
    assert boot.reg.get_schedule(missed.id).enabled
    assert boot.reg.get_setting(KEY) == before
    assert not boot.reg._db.in_transaction


async def test_older_one_shot_uses_real_local_dates_and_latest_fold(boot):
    boot.now = int(datetime.fromisoformat("2026-03-07T08:00:00+00:00").timestamp())
    boot.reg.set_setting(KEY, str(boot.now))
    gap = boot.add("gap", "30 2 8 mar *", one_shot=True)
    fold = boot.add("fold", "30 1 1 nov *", one_shot=True)
    await boot.start()
    assert boot.reg.get_schedule(gap.id).enabled
    assert not boot.reg.get_schedule(fold.id).enabled
    row, = boot.reg.list_schedule_wake_ledger()
    assert row.fired_at == datetime.fromisoformat("2026-11-01T01:30:00-08:00").timestamp()


async def test_missed_one_shot_visible_before_launch_and_expires(tmp_path, boot, monkeypatch):
    db = str(tmp_path / "api.db")
    reg = AgentRegistry(api._derive_api_store_manifest(db)["agents"].path)
    try:
        reg.register("worker")
        reg.set_setting(KEY, str(boot.now))
        missed = reg.add_schedule(
            "worker", "0 14 * * *", name="reminder", direct_send=True, one_shot=True,
            target_channel="private target", prompt="private prompt",
        )
    finally:
        reg.close()
    boot.now = NOW
    app = api.create_api(default_working_dir=str(tmp_path), db_path=db)
    reg = app.state.agents
    try:
        # Stop the real boot path before it can run a poller or start a session.
        handler = next(h for h in app.router.on_startup if h.__name__ == "on_startup")
        monkeypatch.setattr(app.state.api_readiness, "start", Mock(side_effect=StopAsyncIteration))
        with pytest.raises(StopAsyncIteration):
            await handler()
        row, = reg.list_schedule_wake_ledger(state="abandoned")
        line = (
            f"- reminder (schedule #{missed.id}, due 2026-12-28 22:00 UTC): "
            f"{MISSED}; decide whether it is still needed"
        )
        boot.now += api.ABANDONED_PASTE_OWED_WINDOW_SECONDS - 1
        text = assert_owed_context(app, [row], [line], commit=False)
        assert "private prompt" not in text and "private target" not in text
        boot.now += 1
        assert_owed_context(app, [row], [], commit=True)
    finally:
        reg.close()


async def test_long_boot_recovers_only_the_gap_before_live_scan(boot, monkeypatch):
    earlier = boot.add("earlier")
    boot.add("boundary", "3 14 * * *")
    boot.add("direct", "5 14 * * *", direct_send=True, target_channel="test")
    boot.add("wake", "6 14 * * *")
    direct_once = boot.add(
        "send once", "7 14 * * *", one_shot=True, direct_send=True, target_channel="test",
    )
    once = boot.add("once", "8 14 * * *", one_shot=True)
    boot.add("near", "9,20 14 * * *")
    boot.add("current", "15 14 * * *")
    before = boot.reg.get_setting(KEY)
    engine = await boot.reopen()
    claim = Mock(wraps=boot.reg.claim_schedule_fire)
    monkeypatch.setattr(boot.reg, "claim_schedule_fire", claim)
    assert engine.prepare_startup_schedules()
    assert boot.reg.get_setting(KEY) == before
    # A session can consume earlier work while the rest are still launching.
    await engine._replay_pending_for_agent("worker")
    assert boot.fired == [LATE + "earlier"]
    boot.now += 12 * 60
    await engine.start()
    assert boot.reg.get_setting(KEY) == before
    await until(lambda: engine.last_tick_completed_at and not engine._pending_replay_tasks)
    boot.send.assert_not_awaited()
    assert boot.fired == [
        LATE + "earlier",
        "[Late wake: due 2026-12-28 14:03 PST, the daemon was down]\nboundary",
        "[Late wake: due 2026-12-28 14:06 PST, the daemon was down]\nwake",
        "[Late wake: due 2026-12-28 14:08 PST, the daemon was down]\nonce",
        "current",
    ]
    assert [call.args[0] for call in claim.call_args_list].count(earlier.id) == 1
    assert not boot.reg.get_schedule(once.id).enabled
    assert not boot.reg.get_schedule(direct_once.id).enabled
    missed, = boot.reg.list_schedule_wake_ledger(state="abandoned")
    assert missed.schedule_id == direct_once.id and missed.fired_at == NOW + 4 * 60
    assert boot.reg.get_setting(KEY) == str(boot.now)


async def test_short_boot_has_no_second_recovery_pass(boot, monkeypatch):
    boot.add("prior")
    engine = await boot.reopen()
    scan = Mock(wraps=engine._scan_schedules)
    monkeypatch.setattr(engine, "_scan_schedules", scan)
    assert engine.prepare_startup_schedules()
    boot.now += 59
    await engine.start()
    await until(lambda: engine.last_tick_completed_at and not engine._pending_replay_tasks)
    assert [call.kwargs.get("startup", False) for call in scan.call_args_list] == [True, False]
    assert boot.fired == [LATE + "prior"]


async def test_three_failed_attempts_release_live_clock_and_keep_owed_replay(
    boot, monkeypatch, capsys,
):
    before = boot.reg.get_setting(KEY)
    owed = boot.add("owed", "0 16 * * *")
    boot.reg.persist_schedule_wake(
        owed.id, agent_name="worker", schedule_name=owed.name, prompt="owed", fired_at=NOW - 30,
    )
    boot.add("live", "* * * * *")
    boot.add("missed")
    engine = await boot.reopen()
    read = Mock(side_effect=[OSError("first failure"), OSError("second"), OSError("third")])
    monkeypatch.setattr(engine, "_read_cron_checkpoint", read)
    await engine.start()
    await until(lambda: engine.last_tick_completed_at or engine.consecutive_tick_errors)
    await until(lambda: not engine._pending_replay_tasks)
    assert boot.fired == ["owed"]
    assert boot.reg.get_setting(KEY) == before
    for _ in range(5):
        boot.now += 60
        await engine._check_schedules(boot.now)
        await until(lambda: not engine._schedule_delivery_tasks)
    assert read.call_count == 3
    assert boot.fired == ["owed"] + ["live"] * 5
    assert boot.reg.get_setting(KEY) == str(boot.now)
    lines = [line for line in capsys.readouterr().err.splitlines() if "STARTUP_CRON_GAVE_UP" in line]
    assert len(lines) == 1 and "first failure" in lines[0]


async def test_failed_schedule_does_not_block_recovery_of_its_neighbors(boot, monkeypatch, capsys):
    before = boot.reg.get_setting(KEY)
    boot.add("first")
    bad = boot.add("bad")
    boot.add("last")
    engine = await boot.reopen()
    claim = boot.reg.claim_schedule_fire

    def fail_one(schedule_id, **kwargs):
        if schedule_id == bad.id:
            raise OSError("bad schedule")
        return claim(schedule_id, **kwargs)

    monkeypatch.setattr(boot.reg, "claim_schedule_fire", fail_one)
    await engine.start()
    await until(lambda: engine.last_tick_completed_at or engine.consecutive_tick_errors)
    await until(lambda: not engine._pending_replay_tasks)
    assert boot.fired == [LATE + "first", LATE + "last"]
    assert boot.reg.get_setting(KEY) == before
    assert f"schedule={bad.id} failed" in capsys.readouterr().err
    monkeypatch.setattr(boot.reg, "claim_schedule_fire", claim)
    await engine._check_schedules(boot.now)
    await until(lambda: not engine._pending_replay_tasks)
    assert boot.fired == [LATE + "first", LATE + "last", LATE + "bad"]
    assert boot.reg.get_setting(KEY) == str(boot.now)


async def test_first_live_tick_in_next_minute_keeps_both_start_minute_fires(boot):
    boot.add("wake")
    boot.add("send", direct_send=True, target_channel="test")
    engine = await boot.reopen(DUE + 59)
    await engine.start()
    # Advance before yielding to the loop that start() just queued.
    boot.now = DUE + 61
    await until(lambda: engine.last_tick_completed_at and not engine._schedule_delivery_tasks)
    assert engine.last_tick_started_at == DUE + 61
    assert (boot.fired, boot.send.await_count) == (["wake"], 1)
    boot.now += 30
    await engine._check_schedules(boot.now)
    await until(lambda: not engine._schedule_delivery_tasks)
    assert boot.fired == ["wake"]
    boot.send.assert_awaited_once_with("worker", "telegram", "test", "send")


@pytest.mark.parametrize("direct", [False, True])
@pytest.mark.parametrize("change", ["edit", "re-enable"])
async def test_delayed_tick_skips_slots_before_edit_or_reenable(boot, direct, change):
    row = boot.add(
        "changed", "30 15 * * *" if change == "edit" else "0 14 * * *",
        direct_send=direct, target_channel="test",
    )
    if change == "re-enable":
        assert boot.reg.toggle_schedule(row.id, False)
    engine = await boot.reopen(DUE + 59)
    await engine.start()
    boot.now = DUE + 61
    if change == "edit":
        boot.reg.update_schedule(row.id, cron="0 14 * * *")
    else:
        assert boot.reg.toggle_schedule(row.id, True)
    await until(lambda: engine.last_tick_completed_at and not engine._schedule_delivery_tasks)
    assert not boot.fired
    boot.send.assert_not_awaited()
    assert not boot.reg.get_schedule(row.id).last_run


@pytest.mark.parametrize("direct", [False, True])
async def test_replacement_one_shot_survives_stale_live_claim(boot, monkeypatch, direct):
    row = boot.add("old", direct_send=direct, target_channel="test", one_shot=direct)
    engine = await boot.reopen(DUE + 5)
    other = AgentRegistry(boot.reg._db_path)
    try:
        read = boot.reg.get_all_schedules

        def replace_after_read(**kwargs):
            schedules = read(**kwargs)
            assert other.update_schedule(row.id, cron="30 15 * * *", prompt="new", one_shot=True)
            return schedules

        with monkeypatch.context() as patch:
            patch.setattr(boot.reg, "get_all_schedules", replace_after_read)
            await engine._check_schedules(boot.now)
        await until(lambda: not engine._schedule_delivery_tasks)
        replacement = other.get_schedule(row.id)
        assert replacement.enabled and replacement.one_shot and not replacement.last_run
        assert not boot.fired and not boot.reg.list_schedule_wake_ledger()
        boot.send.assert_not_awaited()

        boot.now = DUE + 90 * 60
        await engine._check_schedules(boot.now)
        await until(lambda: not engine._schedule_delivery_tasks)
        assert not other.get_schedule(row.id).enabled
        if direct:
            boot.send.assert_awaited_once_with("worker", "telegram", "test", "new")
        else:
            assert boot.fired == ["new"]
    finally:
        other.close()


async def test_clock_rewind_before_start_reopens_the_live_minute_once(boot):
    boot.add("crossed")
    boot.reg.delete_setting(KEY)
    engine = await boot.reopen(DUE + 60)
    assert engine.prepare_startup_schedules()
    boot.now = DUE - 1
    await engine.start()
    await until(lambda: engine.last_tick_completed_at)
    assert not boot.fired
    for now in (DUE + 61, DUE + 91):
        boot.now = now
        await engine._check_schedules(now)
        await until(lambda: not engine._schedule_delivery_tasks)
    assert boot.fired == ["crossed"]
