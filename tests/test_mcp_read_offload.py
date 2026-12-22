"""Exercise registered tools through FastMCP, including the shared caller context."""

import asyncio
import inspect
import io
import json
import threading
from unittest.mock import Mock

import pytest

from pinky_daemon import shared_mcp
from pinky_daemon.isolated_policy import ALL_TOOL_GATES
from pinky_memory import server as memory
from pinky_memory.store import ReflectionStore
from pinky_memory.types import Reflection
from pinky_outreach import server as outreach
from pinky_self import server as self_server
from tests.test_mcp_read_only_hints import MEMORY_READS


@pytest.mark.parametrize("module", [self_server, memory, outreach])
async def test_registration_changes_only_sync_read_dispatch(module, monkeypatch):
    monkeypatch.setattr(outreach, "TelegramAdapter", Mock())
    options = {
        self_server: dict(tool_gates=ALL_TOOL_GATES),
        memory: dict(store_factory=Mock(), cross_agent_authorizer=lambda _: True),
        outreach: dict(telegram_token="fixture"),
    }
    server = module.create_server(**options[module])
    monkeypatch.setattr(module, "offload_read_tools", lambda _: None, raising=False)
    original = module.create_server(**options[module])

    async def advertised(s):
        return [t.model_dump_json(by_alias=True) for t in await s.list_tools()]

    assert await advertised(server) == await advertised(original)
    for tool in server._tool_manager.list_tools():
        before = original._tool_manager.get_tool(tool.name)
        offloaded = bool(
            before.annotations and before.annotations.readOnlyHint and not before.is_async
        )
        assert tool.is_async == (before.is_async or offloaded), tool.name
        assert inspect.iscoroutinefunction(tool.fn) == tool.is_async
        assert inspect.unwrap(tool.fn).__code__ is before.fn.__code__, tool.name
        if not offloaded:
            assert tool.fn.__code__ is before.fn.__code__, tool.name


async def _call(server, caller, name, **args):
    token = shared_mcp._current_agent.set(caller)
    try:
        return await server._tool_manager.call_tool(name, args)
    finally:
        shared_mcp._current_agent.reset(token)


async def test_slow_lookup_does_not_block_another_caller(monkeypatch):
    server = self_server.create_server(tool_gates=["schedule"])
    loop = asyncio.get_running_loop()
    loop_thread = threading.get_ident()
    entered = asyncio.Event()
    release = threading.Event()

    def get(request, timeout):
        caller = request.selector.split("/")[2]
        if caller == "slow":
            loop.call_soon_threadsafe(entered.set)
            if threading.get_ident() != loop_thread:
                assert release.wait(10)
        row = {"id": 1, "name": caller, "enabled": True, "cron": "* * * * *"}
        return io.BytesIO(json.dumps({"schedules": [row]}).encode())

    monkeypatch.setattr(self_server.urllib.request, "urlopen", get)
    slow = asyncio.create_task(_call(server, "slow", "list_my_schedules"))
    try:
        await asyncio.wait_for(entered.wait(), 5)
        fast = await asyncio.wait_for(_call(server, "fast", "list_my_schedules"), 5)
        assert "fast:" in fast
        assert not slow.done()
    finally:
        release.set()
        result = await slow
    assert "slow:" in result


async def test_shared_memory_reads_keep_their_caller(tmp_path):
    barrier = threading.Barrier(2, timeout=5)
    loop_thread = threading.get_ident()
    stores = {}
    workers = set()

    def factory(caller):
        workers.add(threading.get_ident())
        if threading.get_ident() != loop_thread:
            barrier.wait()
        return stores[caller]

    server = memory.create_server(store_factory=factory)
    try:
        for caller in ("first", "second"):
            store = ReflectionStore(str(tmp_path / f"{caller}.db"))
            stores[caller] = store
            store.insert(Reflection(content=caller))
        results = await asyncio.gather(*(_call(server, c, "memory_query") for c in stores))
        assert [json.loads(r)["reflections"][0]["content"] for r in results] == list(stores)
        assert loop_thread not in workers
        assert len(workers) == 2
    finally:
        for store in stores.values():
            store.close()


@pytest.mark.parametrize("name", MEMORY_READS)
async def test_read_waits_for_transaction_and_holds_one_lock(tmp_path, name):
    store = ReflectionStore(str(tmp_path / "store.db"))
    server = memory.create_server(store=store)
    loop = asyncio.get_running_loop()
    started = asyncio.Event()
    original_lock = store._lock
    outer_reads = 0

    class ObservedLock:
        depth = 0

        def __enter__(self):
            nonlocal outer_reads
            loop.call_soon_threadsafe(started.set)
            original_lock.acquire()
            if self.depth == 0:
                outer_reads += 1
            self.depth += 1

        def __exit__(self, *args):
            self.depth -= 1
            original_lock.release()

    try:
        store.insert(Reflection(id="first", content="committed"))
        store.insert(Reflection(id="second", content="neighbor"))
        store.create_link("first", "second", 0.9)
        store.kg_add("project", "uses", "library")
        store._lock = ObservedLock()
        with original_lock:
            store._conn.execute("UPDATE reflections SET content = 'pending'")
            store._conn.execute("DELETE FROM kg_triples")
            assert store._conn.in_transaction
            read = asyncio.create_task(_call(server, "fixture", name, **MEMORY_READS[name]))
            read.add_done_callback(lambda _: started.set())
            try:
                await asyncio.wait_for(started.wait(), 5)
                waited = not read.done()
            finally:
                store._conn.rollback()
        result = await asyncio.wait_for(read, 5)
        assert waited
        assert outer_reads == 1
        assert result == await _call(server, "fixture", name, **MEMORY_READS[name])
    finally:
        store._lock = original_lock
        store.close()


async def test_cancelled_read_keeps_its_slot_until_the_worker_finishes(monkeypatch):
    from pinky_daemon import mcp_reads

    monkeypatch.setattr(mcp_reads, "MAX_CONCURRENT_READS", 1)
    server = self_server.create_server(tool_gates=["schedule"])
    loop = asyncio.get_running_loop()
    entered = asyncio.Event()
    release = threading.Event()
    calls = []
    submissions = []
    to_thread = asyncio.to_thread

    def submit(fn, *args, **kwargs):
        submissions.append(fn.__name__)
        return to_thread(fn, *args, **kwargs)

    monkeypatch.setattr(asyncio, "to_thread", submit)

    def get(request, timeout):
        calls.append(request.selector)
        if len(calls) == 1:
            loop.call_soon_threadsafe(entered.set)
            assert release.wait(10)
        return io.BytesIO(b'{"schedules": []}')

    monkeypatch.setattr(self_server.urllib.request, "urlopen", get)
    first = asyncio.create_task(_call(server, "first", "list_my_schedules"))
    try:
        await asyncio.wait_for(entered.wait(), 5)
        first.cancel()
        with pytest.raises(asyncio.CancelledError):
            await first
        second = asyncio.create_task(_call(server, "second", "get_schedule", schedule_id=1))
        await asyncio.sleep(0)
        assert submissions == ["list_my_schedules"]
    finally:
        release.set()
    assert "not found" in await asyncio.wait_for(second, 5)
    assert submissions == ["list_my_schedules", "get_schedule"]
    assert len(calls) == 2
