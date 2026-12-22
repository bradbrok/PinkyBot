"""Exercise registered tools through FastMCP, including the shared caller context."""

import asyncio
import inspect
import io
import json
import threading
from unittest.mock import Mock

import pytest
from mcp.server.fastmcp.exceptions import ToolError

from pinky_daemon import shared_mcp
from pinky_daemon.isolated_policy import ALL_TOOL_GATES
from pinky_memory import server as memory
from pinky_outreach import server as outreach
from pinky_self import server as self_server


@pytest.mark.parametrize("module", [self_server, outreach])
async def test_registration_changes_only_sync_read_dispatch(module, monkeypatch):
    monkeypatch.setattr(outreach, "TelegramAdapter", Mock())
    options = {
        self_server: dict(tool_gates=ALL_TOOL_GATES),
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


def test_memory_handlers_remain_inline():
    # Keep compound memory writes and store shutdown ordered with reads.
    server = memory.create_server(store_factory=Mock(), cross_agent_authorizer=lambda _: True)
    tools = server._tool_manager.list_tools()
    assert any(t.annotations and t.annotations.readOnlyHint for t in tools)
    for tool in tools:
        assert not tool.is_async, tool.name
        assert not inspect.iscoroutinefunction(tool.fn), tool.name


async def test_task_creation_failure_releases_the_slot(monkeypatch):
    from pinky_daemon import mcp_reads

    monkeypatch.setattr(mcp_reads, "MAX_CONCURRENT_READS", 1)
    server = self_server.create_server()
    pending = []

    def reject(coro):
        pending.append(coro)
        raise RuntimeError("worker unavailable")

    try:
        with monkeypatch.context() as patch:
            patch.setattr(asyncio, "create_task", reject)
            with pytest.raises(ToolError, match="worker unavailable"):
                await _call(server, "first", "check_inbox")
        result = await asyncio.wait_for(_call(server, "second", "check_inbox"), 2)
        assert "deprecated" in result
        assert inspect.getcoroutinestate(pending[0]) == inspect.CORO_CLOSED
    finally:
        for coro in pending:
            coro.close()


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
