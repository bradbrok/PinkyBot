"""Regression tests for failed writes on the shared agents connection."""

import sqlite3
import threading
from concurrent.futures import ThreadPoolExecutor

import pytest

from pinky_daemon.agent_registry import AgentRegistry
from tests.test_scheduler_busy_bound import NOW, fire


@pytest.fixture
def registry(tmp_path):
    store = AgentRegistry(str(tmp_path / "agents.db"))
    try:
        store.register("worker")
        store._db.execute("PRAGMA busy_timeout=50")
        yield store
    finally:
        store._db.rollback()
        store.close()


@pytest.fixture
def reader(registry):
    connection = sqlite3.connect(registry._db_path, timeout=0.05)
    try:
        yield connection
    finally:
        connection.close()


def assert_released(registry, reader, sql, args, expected):
    assert not registry._db.in_transaction
    assert registry._db.execute(sql, args).fetchone() == expected
    assert reader.execute(sql, args).fetchone() == expected
    reader.execute("BEGIN IMMEDIATE")
    reader.rollback()


@pytest.mark.parametrize("by_fire", [True, False], ids=["exact-fire", "pending-id"])
@pytest.mark.parametrize("failure", ["commit", "statement"])
def test_failed_confirmation_keeps_fire_pending(registry, reader, by_fire, failure):
    wake = fire(registry)
    query = """SELECT w.accepted_at, s.last_delivered, s.last_accepted_fired_at
               FROM pending_schedule_wakes w JOIN agent_schedules s ON s.id=w.schedule_id
               WHERE w.id=?"""
    args = (wake.id,)
    initial = (0, 0, 0)
    if failure == "commit":
        reader.execute("BEGIN")
        assert reader.execute(query, args).fetchone() == initial
        error, message = sqlite3.OperationalError, "locked"
    else:
        # The schedule update succeeds before the wake update fails.
        reader.execute("""CREATE TRIGGER refuse_receipt BEFORE UPDATE ON pending_schedule_wakes
                          BEGIN SELECT RAISE(ABORT, 'receipt refused'); END""")
        error, message = sqlite3.IntegrityError, "receipt refused"

    def confirm():
        if by_fire:
            return registry.confirm_pending_schedule_wake_by_fire(
                wake.schedule_id, wake.fired_at, delivered_at=NOW + 10,
            )
        return registry.confirm_pending_schedule_wake(wake.id, delivered_at=NOW + 10)

    with pytest.raises(error, match=message):
        confirm()
    reader.rollback()
    assert_released(registry, reader, query, args, initial)
    if failure == "statement":
        reader.execute("DROP TRIGGER refuse_receipt")
    assert confirm()
    assert reader.execute(query, args).fetchone() == (NOW + 10, NOW + 10, wake.fired_at)


def test_failed_nested_schedule_write_rolls_back_outer_acceptance(registry, reader, monkeypatch):
    wake = fire(registry)
    reader.execute("""CREATE TRIGGER refuse_fire BEFORE UPDATE OF last_run ON agent_schedules
                      BEGIN SELECT RAISE(ABORT, 'fire refused'); END""")

    def fail_during_release(*args):
        assert registry._db.in_transaction
        registry.update_schedule_last_run(wake.schedule_id, NOW + 20)

    monkeypatch.setattr(registry, "_release_drain_parked_locked", fail_during_release)
    with pytest.raises(sqlite3.IntegrityError, match="fire refused"):
        registry.confirm_pending_schedule_wake(wake.id, delivered_at=NOW + 10)
    assert_released(
        registry, reader,
        "SELECT accepted_at FROM pending_schedule_wakes WHERE id=?", (wake.id,), (0,),
    )
    assert reader.execute(
        "SELECT last_run, last_delivered FROM agent_schedules WHERE id=?", (wake.schedule_id,),
    ).fetchone() == (0, 0)


def test_failing_writer_cannot_rollback_another_threads_schedule(registry, reader, monkeypatch):
    wake = fire(registry)
    reader.execute("""CREATE TRIGGER refuse_wake BEFORE UPDATE ON pending_schedule_wakes
                      BEGIN SELECT RAISE(ROLLBACK, 'wake refused'); END""")
    # Hold a successful writer between its UPDATE and COMMIT. The second writer
    # must wait on the lock before its trigger can roll back a transaction.
    updated = threading.Event()
    second_attempt = threading.Event()
    lock = registry._rmw_lock
    commit = registry._db.commit

    class ObservedLock:
        def __enter__(self):
            if not lock.acquire(blocking=False):
                second_attempt.set()
                lock.acquire()
            return self

        def __exit__(self, *args):
            lock.release()

    def pause_commit():
        updated.set()
        assert second_attempt.wait(5)
        commit()

    def fail_confirmation():
        try:
            registry.confirm_pending_schedule_wake(wake.id)
        finally:
            second_attempt.set()

    monkeypatch.setattr(registry, "_rmw_lock", ObservedLock())
    monkeypatch.setattr(registry._db, "commit", pause_commit)
    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(registry.update_schedule_last_run, wake.schedule_id, NOW + 20)
        assert updated.wait(5)
        second = pool.submit(fail_confirmation)
        assert first.result(timeout=5)
        with pytest.raises(sqlite3.IntegrityError, match="wake refused"):
            second.result(timeout=5)
    assert_released(
        registry, reader,
        "SELECT last_run FROM agent_schedules WHERE id=?", (wake.schedule_id,), (NOW + 20,),
    )
