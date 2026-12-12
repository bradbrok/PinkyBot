"""Policy snapshots and asynchronous settings workers respect lifecycle boundaries."""

import asyncio
import sqlite3
import threading
from pathlib import Path

import pytest

from pinky_daemon import agent_registry as registry_module
from pinky_daemon import tmux_session as tmux_module
from pinky_daemon.transport_state import SessionState
from tests.isolated_policy_support import closure
from tests.isolated_policy_support import daemon as daemon
from tests.test_tmux_policy_recovery import _prepare

pytestmark = pytest.mark.real_auth


def _observe_rows(registry, monkeypatch, worker_id, read, observations):
    original = registry._row_to_agent

    def decode(row):
        agent = original(row)
        if worker_id and threading.get_ident() == worker_id[0]:
            observations.append((agent.enabled, agent.disallowed_tools.copy()))
            read.set()
        return agent

    monkeypatch.setattr(registry, "_row_to_agent", decode)


async def test_refresh_snapshot_ignores_rolled_back_restrictive_setting(
    daemon, tmp_path, monkeypatch
):
    d = daemon("off")
    session, _ = await _prepare(d, tmp_path, monkeypatch)
    staged, release, read = threading.Event(), threading.Event(), threading.Event()
    worker_id, observations, errors = [], [], []
    _observe_rows(d.agents, monkeypatch, worker_id, read, observations)

    def transaction():
        try:
            with d.agents._rmw_lock:
                d.agents.update("tenant", _commit=False, disallowed_tools=["Read"])
                staged.set()
                assert release.wait(5)
                d.agents._db.rollback()
        except BaseException as exc:
            errors.append(exc)
            d.agents._db.rollback()

    def refresh():
        worker_id.append(threading.get_ident())
        return session._config.disallowed_tools_refresh()

    writer = threading.Thread(target=transaction)
    task = None
    writer.start()
    try:
        assert await asyncio.to_thread(staged.wait, 2)
        task = asyncio.create_task(asyncio.to_thread(refresh))
        assert await asyncio.to_thread(read.wait, 2)
        release.set()
        actual = await task
    finally:
        release.set()
        await asyncio.to_thread(writer.join, 5)
        if task is not None:
            await asyncio.gather(task, return_exceptions=True)
    assert not writer.is_alive() and not errors
    assert d.agents.get("tenant").disallowed_tools == []
    assert "Read" not in actual, f"Returned uncommitted policy; observed rows: {observations}"


@pytest.mark.parametrize("operation", ["retire", "restore"])
async def test_refresh_eligibility_ignores_uncommitted_lifecycle_change(
    daemon, tmp_path, monkeypatch, operation
):
    d = daemon("off")
    session, _ = await _prepare(d, tmp_path, monkeypatch)
    initially_enabled = operation == "retire"
    if not initially_enabled:
        assert d.agents.retire("tenant")
    staged, release = threading.Event(), threading.Event()
    errors, writer_id = [], []
    original_commit = d.agents._db.commit

    def controlled_commit():
        if writer_id and threading.get_ident() == writer_id[0]:
            staged.set()
            assert release.wait(5)
        return original_commit()

    monkeypatch.setattr(d.agents._db, "commit", controlled_commit)

    def transaction():
        writer_id.append(threading.get_ident())
        try:
            assert getattr(d.agents, operation)("tenant")
        except BaseException as exc:
            errors.append(exc)
            d.agents._db.rollback()

    writer = threading.Thread(target=transaction)
    writer.start()
    try:
        assert await asyncio.to_thread(staged.wait, 2)
        try:
            await asyncio.to_thread(session._config.disallowed_tools_refresh)
        except RuntimeError:
            observed_enabled = False
        else:
            observed_enabled = True
    finally:
        release.set()
        await asyncio.to_thread(writer.join, 5)
    assert not writer.is_alive() and not errors
    assert d.agents.get("tenant").enabled is not initially_enabled
    assert observed_enabled is initially_enabled


@pytest.mark.parametrize("enabled", [True, False], ids=["success", "disabled"])
async def test_refresh_uses_read_only_connections_and_closes_them(
    daemon, tmp_path, monkeypatch, enabled
):
    d = daemon("off")
    session, _ = await _prepare(d, tmp_path, monkeypatch)
    d.agents.update("tenant", enabled=enabled)
    opened, shared_reads = [], []
    original = registry_module.open_store_connection

    def checked_open(*args, **kwargs):
        assert args[2].endswith("?mode=ro") and kwargs["uri"] is True
        connection = original(*args, **kwargs)
        opened.append(connection)
        with pytest.raises(sqlite3.OperationalError, match="readonly|read.only"):
            connection.execute("CREATE TABLE readonly_probe (id INTEGER)")
        connection.rollback()
        return connection

    def shared_get(name):
        shared_reads.append(name)
        raise AssertionError("Policy refresh used the shared connection")

    monkeypatch.setattr(registry_module, "open_store_connection", checked_open)
    monkeypatch.setattr(d.agents, "get", shared_get)
    if enabled:
        assert await asyncio.to_thread(session._config.disallowed_tools_refresh)
    else:
        with pytest.raises(RuntimeError, match="missing or disabled"):
            await asyncio.to_thread(session._config.disallowed_tools_refresh)
    assert not shared_reads and len(opened) == 1
    for connection in opened:
        with pytest.raises(sqlite3.ProgrammingError, match="closed"):
            connection.execute("SELECT 1")


@pytest.mark.parametrize("seed_fails", [False, True], ids=["success", "failure"])
async def test_seed_await_rechecks_owner_before_prompt_publication(
    daemon, tmp_path, monkeypatch, seed_fails
):
    d = daemon("off")
    monkeypatch.setenv("PINKY_RESUME_FAILSAFE", "1")
    session, _ = await _prepare(d, tmp_path, monkeypatch, stored=["Read"])
    prompt = Path(session._config.working_dir) / "CLAUDE.md"
    prompt.unlink(missing_ok=True)
    entered, release, finished = threading.Event(), threading.Event(), threading.Event()
    original_seed = tmux_module._seed_claude_denied_tools
    original_publish = session._prepare_spawn_callback
    publications = []

    def publish(cwd):
        publications.append(session._recovery_retired)
        return original_publish(cwd)

    session._prepare_spawn_callback = publish

    def slow_seed(*args, **kwargs):
        entered.set()
        try:
            assert release.wait(5)
            if seed_fails:
                raise OSError("settings publication unavailable")
            return original_seed(*args, **kwargs)
        finally:
            finished.set()

    monkeypatch.setattr(tmux_module, "_seed_claude_denied_tools", slow_seed)
    task = asyncio.create_task(session.connect())
    try:
        assert await asyncio.to_thread(entered.wait, 2)
        session._recovery_retired = True
        release.set()
        with pytest.raises(RuntimeError, match="retired|quiescing"):
            await task
        assert await asyncio.to_thread(finished.wait, 2)
        session._tmux.new_session.assert_not_awaited()
        assert session.state == SessionState.DEAD
        assert not publications and not prompt.exists()
    finally:
        release.set()
        if not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        assert await asyncio.to_thread(finished.wait, 2)
        await session.disconnect()


def test_non_file_registry_refreshes_hooks_and_committed_reads(tmp_path):
    registry = registry_module.AgentRegistry(db_path="")
    workspace = tmp_path / "workspace"
    try:
        registry.register("sample", working_dir=str(workspace))
        settings = workspace / ".claude" / "settings.json"
        settings.unlink()

        registry.ensure_workspace_hooks("sample")

        assert settings.is_file()
        agent = registry.get_committed("sample")
        assert agent.name == "sample" and agent.working_dir == str(workspace)
    finally:
        registry.close()


@pytest.mark.parametrize("operation", ["seed", "refresh", "hooks"])
async def test_cancelled_settings_call_settles_its_worker(daemon, tmp_path, monkeypatch, operation):
    d = daemon("off")
    session, _ = await _prepare(d, tmp_path, monkeypatch, stored=["Read"])
    entered, release, finished = threading.Event(), threading.Event(), threading.Event()
    if operation == "seed":
        original = tmux_module._seed_claude_denied_tools
    elif operation == "refresh":
        original = session._config.disallowed_tools_refresh
    else:
        original = d.agents.ensure_workspace_hooks

    def delayed(*args, **kwargs):
        entered.set()
        try:
            assert release.wait(5)
            return original(*args, **kwargs)
        finally:
            finished.set()

    if operation == "seed":
        monkeypatch.setattr(tmux_module, "_seed_claude_denied_tools", delayed)
    elif operation == "refresh":
        session._config.disallowed_tools_refresh = delayed
    else:
        monkeypatch.setattr(d.agents, "ensure_workspace_hooks", delayed)
    task = asyncio.create_task(
        closure(d.app, "_prepare_streaming_session")("tenant")
        if operation == "hooks"
        else session.connect()
    )
    release_handle = None
    try:
        assert await asyncio.to_thread(entered.wait, 2)
        task.cancel()
        release_handle = asyncio.get_running_loop().call_later(0.03, release.set)
        with pytest.raises(asyncio.CancelledError):
            await task
        assert finished.is_set(), "Caller returned before its settings worker settled"
        session._tmux.new_session.assert_not_awaited()
    finally:
        release.set()
        if release_handle is not None:
            release_handle.cancel()
        if not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        assert await asyncio.to_thread(finished.wait, 2)
        await session.disconnect()
