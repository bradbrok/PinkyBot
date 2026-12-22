"""Offload synchronous MCP lookups without changing the advertised tool schema."""

import asyncio
from functools import wraps

from mcp.server.fastmcp import FastMCP

MAX_CONCURRENT_READS = 8


def offload_read_tools(server: FastMCP) -> None:
    """Wrap registered sync reads once, after FastMCP has inferred their metadata."""
    slots = asyncio.Semaphore(MAX_CONCURRENT_READS)

    def finished(task: asyncio.Task) -> None:
        slots.release()
        if not task.cancelled():
            task.exception()  # Observe failures even if the request was cancelled.

    def offload(fn):
        @wraps(fn)
        async def run(*args, **kwargs):
            await slots.acquire()
            # Cancelling a request cannot stop a thread already running its body.
            # Keep the slot until the worker returns, including on cancellation.
            work = asyncio.to_thread(fn, *args, **kwargs)
            try:
                worker = asyncio.create_task(work)
            except BaseException:
                slots.release()
                work.close()
                raise
            worker.add_done_callback(finished)
            return await asyncio.shield(worker)

        return run

    for tool in server._tool_manager.list_tools():
        if not tool.is_async and tool.annotations and tool.annotations.readOnlyHint is True:
            tool.fn = offload(tool.fn)
            tool.is_async = True
