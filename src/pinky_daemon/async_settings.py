"""Offload serialized settings work while retaining its cancellation lifetime."""

import asyncio


async def run_settings_worker(function, /, *args, **kwargs):
    """Settle an in-flight worker before propagating caller cancellation."""
    worker = asyncio.create_task(asyncio.to_thread(function, *args, **kwargs))
    try:
        return await asyncio.shield(worker)
    except asyncio.CancelledError:
        while not worker.done():
            try:
                await asyncio.shield(worker)
            except asyncio.CancelledError:
                continue
            except Exception:
                break
        if not worker.cancelled():
            worker.exception()
        raise
