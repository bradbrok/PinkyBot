"""Regression tests for failed writes on the shared agents connection."""

import ast
import asyncio
import inspect
import sqlite3
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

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
    assert _race_confirmation(
        registry, reader, monkeypatch, wake, registry.update_schedule_last_run,
        wake.schedule_id, NOW + 20,
    )
    assert_released(
        registry, reader,
        "SELECT last_run FROM agent_schedules WHERE id=?", (wake.schedule_id,), (NOW + 20,),
    )


def _race_confirmation(registry, reader, monkeypatch, wake, write, *args):
    reader.execute("""CREATE TRIGGER refuse_wake BEFORE UPDATE ON pending_schedule_wakes
                      BEGIN SELECT RAISE(ROLLBACK, 'wake refused'); END""")
    # Hold a successful writer between its write and COMMIT. The second writer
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
        first = pool.submit(write, *args)
        assert updated.wait(5)
        second = pool.submit(fail_confirmation)
        result = first.result(timeout=5)
        with pytest.raises(sqlite3.IntegrityError, match="wake refused"):
            second.result(timeout=5)
    return result


def test_single_statement_commit_failure_releases_connection(registry, reader):
    query = "SELECT value FROM system_settings WHERE key=?"
    args = ("fixture.setting",)
    reader.execute("BEGIN")
    assert reader.execute(query, args).fetchone() is None
    with pytest.raises(sqlite3.OperationalError, match="locked"):
        registry.set_setting(*args, "pending")
    reader.rollback()
    assert_released(registry, reader, query, args, None)
    registry.set_setting(*args, "committed")
    assert reader.execute(query, args).fetchone() == ("committed",)


def test_failed_session_update_rolls_back_label(registry, reader):
    reader.execute("""CREATE TRIGGER refuse_session BEFORE UPDATE OF streaming_session_id ON agents
                      BEGIN SELECT RAISE(ABORT, 'session refused'); END""")
    with pytest.raises(sqlite3.IntegrityError, match="session refused"):
        registry.set_streaming_session_id("worker", "session")
    assert_released(
        registry, reader,
        "SELECT session_id FROM streaming_session_labels WHERE agent_name=?",
        ("worker",), None,
    )


def test_signing_key_commit_failure_releases_connection(registry, reader):
    query = "SELECT COUNT(*) FROM agent_signing_keys WHERE agent_name=?"
    args = ("fixture",)
    reader.execute("BEGIN")
    assert reader.execute(query, args).fetchone() == (0,)
    with pytest.raises(sqlite3.OperationalError, match="locked"):
        registry.get_or_create_signing_key(*args)
    reader.rollback()
    assert_released(registry, reader, query, args, (0,))


def test_heartbeat_prune_failure_preserves_first_commit(registry, reader):
    reader.execute("""CREATE TRIGGER refuse_prune BEFORE DELETE ON agent_heartbeats
                      BEGIN SELECT RAISE(ABORT, 'prune refused'); END""")
    for _ in range(100):
        registry.record_heartbeat("worker")
    with pytest.raises(sqlite3.IntegrityError, match="prune refused"):
        registry.record_heartbeat("worker")
    assert_released(
        registry, reader,
        "SELECT COUNT(*) FROM agent_heartbeats WHERE agent_name=?", ("worker",), (101,),
    )


def test_setting_survives_concurrent_failed_confirmation(registry, reader, monkeypatch):
    wake = fire(registry)
    _race_confirmation(
        registry, reader, monkeypatch, wake, registry.set_setting, "fixture.setting", "saved",
    )
    assert_released(
        registry, reader,
        "SELECT value FROM system_settings WHERE key=?", ("fixture.setting",), ("saved",),
    )


def test_signing_key_survives_concurrent_failed_confirmation(registry, reader, monkeypatch):
    wake = fire(registry)
    _race_confirmation(
        registry, reader, monkeypatch, wake, registry.get_or_create_signing_key, "fixture",
    )
    assert_released(
        registry, reader,
        "SELECT COUNT(*) FROM agent_signing_keys WHERE agent_name=?", ("fixture",), (1,),
    )


def test_registry_commits_have_a_guard_or_an_existing_locked_transaction():
    # Only construction reaches these methods in production.
    startup = {
        "_init_tables": "__init__",  # create schema
        "_migrate": "_init_tables",  # upgrade schema
        "_backfill_runtime_from_provider_url": "_migrate",  # legacy provider conversion
        "_migrate_agent_costs_schema": "_migrate",  # usage table rebuild
        "_seed_models": "_migrate",  # initial model catalog
    }
    transactions = {
        "_insert_agent_row",  # workspace creation must succeed before publishing the row
        "_update_existing_registration",  # register owns the lock through workspace changes
        "set_slack_mention_only",  # purge tagged threads before changing the policy
        "_token_change_transaction",  # snapshot listeners before releasing the lock
    }
    tree = ast.parse(inspect.getsource(AgentRegistry))
    parents = {child: node for node in ast.walk(tree) for child in ast.iter_child_nodes(node)}

    def scope(node):
        contexts = set()
        while not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            node = parents[node]
            if isinstance(node, ast.With):
                contexts.update(ast.unparse(item.context_expr) for item in node.items)
        return node.name, contexts

    violations = []
    for call in (node for node in ast.walk(tree) if isinstance(node, ast.Call)):
        target = ast.unparse(call.func)
        if target == "self._db.commit":
            method, contexts = scope(call)
            if method in startup or "self._write_guard()" in contexts:
                continue
            if method in transactions and (
                "self._rmw_lock" in contexts or method == "_update_existing_registration"
            ):
                continue
            violations.append(method)
        elif isinstance(call.func, ast.Attribute) and call.func.attr in startup:
            assert scope(call)[0] == startup[call.func.attr]
        elif isinstance(call.func, ast.Attribute) and call.func.attr == "_register_locked":
            method, contexts = scope(call)
            assert method == "register" and "self._rmw_lock" in contexts
        elif isinstance(call.func, ast.Attribute) and call.func.attr == "_update_existing_registration":
            assert scope(call)[0] == "_register_locked"
        elif target in {"self._signing_keys.ensure_schema", "self._signing_keys.get_or_create_signing_key"}:
            if "self._write_guard()" not in scope(call)[1]:
                violations.append(scope(call)[0])
        elif target == "self._signing_keys.delete_signing_key":
            assert "self._token_change_transaction()" in scope(call)[1]
    assert not violations, sorted(set(violations))


def _outside_registry_writes(source):
    writes = []
    for call in ast.walk(ast.parse(source)):
        if not isinstance(call, ast.Call) or not isinstance(call.func, ast.Attribute):
            continue
        db = call.func.value
        if not isinstance(db, ast.Attribute) or db.attr != "_db":
            continue
        owner = ast.unparse(db.value).split(".")[-1].lstrip("_")
        if owner not in {"agents", "agent_registry", "registry"}:
            continue
        method = call.func.attr
        if method == "commit":
            writes.append((call.lineno, method))
        elif method in {"execute", "executemany", "executescript"}:
            sql = call.args[0] if call.args else None
            if isinstance(sql, ast.JoinedStr) and sql.values:
                sql = sql.values[0]
            if isinstance(sql, ast.Constant) and str(sql.value).lstrip().upper().startswith("SELECT "):
                continue
            writes.append((call.lineno, method))
    return sorted(writes)


def test_no_external_registry_writes():
    # Positive control for the old provider routes, including the formatted UPDATE.
    example = """_agents._db.execute("INSERT INTO providers (id) VALUES (?)", (key,))
_agents._db.execute(f"UPDATE providers SET {fields} WHERE id=?", args)
_agents._db.execute("DELETE FROM providers WHERE id=?", (key,))
_agents._db.commit()
_agents._db.execute("SELECT id FROM providers")
"""
    assert _outside_registry_writes(example) == [
        (1, "execute"), (2, "execute"), (3, "execute"), (4, "commit"),
    ]
    module = Path(inspect.getfile(AgentRegistry))
    violations = {}
    for path in module.parent.rglob("*.py"):
        if path == module:
            continue
        source = path.read_text(encoding="utf-8")
        if "_db" in source and (writes := _outside_registry_writes(source)):
            violations[str(path.relative_to(module.parent))] = writes
    assert not violations


@pytest.mark.parametrize("action", ["create", "update", "delete"])
def test_provider_route_holds_lock_through_commit(registry, reader, monkeypatch, action):
    from pinky_daemon.routes import providers

    monkeypatch.setattr(providers, "_agents", registry)
    wake = fire(registry)
    payload = {"name": "initial", "provider_url": "https://example.invalid"}
    if action != "create":
        initial = asyncio.run(providers.create_provider(payload))
        key = initial["id"]

    def write():
        if action == "create":
            return asyncio.run(providers.create_provider(payload))
        if action == "update":
            return asyncio.run(providers.update_provider(key, {"name": "updated"}))
        return asyncio.run(providers.delete_provider(key))

    response = _race_confirmation(registry, reader, monkeypatch, wake, write)
    if action == "delete":
        assert response == {"deleted": True, "id": key}
        expected = None
    else:
        expected = ("initial" if action == "create" else "updated",)
        assert response["name"] == expected[0]
        assert response["provider_key_set"] is False
        assert "provider_key" not in response
    assert_released(
        registry, reader, "SELECT name FROM providers WHERE id=?", (response["id"],), expected,
    )


@pytest.mark.parametrize("ids", [["skip"], ["first", "skip", "second", "first"]])
def test_import_skips_bad_rows_and_logs_after_batch(registry, reader, monkeypatch, ids):
    from pinky_daemon.migration import importer

    preview = importer.MigrationPreview()
    preview.identity.name.value = "fixture-import"
    preview.connections.items = [
        importer.ConnectionItem(allow_from=ids),
        importer.ConnectionItem(status=importer.STATUS_ERROR, allow_from=["unsupported"]),
    ]
    reader.execute("""CREATE TRIGGER refuse_user BEFORE INSERT ON approved_users
                      WHEN NEW.chat_id='skip' BEGIN SELECT RAISE(ABORT, 'skipped row'); END""")
    logs = []
    statements = []

    def record_log(message):
        if "failed to write approved user" in message:
            logs.append((message, registry._db.in_transaction))

    monkeypatch.setattr(importer, "_log", record_log)
    registry._db.set_trace_callback(statements.append)
    try:
        result = importer.apply_migration(preview, registry, None)
    finally:
        registry._db.set_trace_callback(None)
    expected = [value for value in ids if value != "skip"]
    assert not registry._db.in_transaction
    assert result.items_created["approved_users"] == len(expected)
    assert logs == [("migration: failed to write approved user skip: skipped row", False)]
    assert reader.execute(
        "SELECT chat_id FROM approved_users WHERE agent_name=? ORDER BY chat_id",
        (result.agent_name,),
    ).fetchall() == [(value,) for value in sorted(set(expected))]
    first = next(i for i, sql in enumerate(statements) if "INSERT OR IGNORE INTO approved_users" in sql)
    boundaries = [sql for sql in statements[first:] if sql in ("COMMIT", "ROLLBACK")]
    assert boundaries == (["COMMIT"] if expected else ["ROLLBACK"])
