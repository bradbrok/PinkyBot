"""Exercise turn ownership through the real app-server notification handler."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from pinky_daemon import codex_session
from pinky_daemon.codex_app_server import CodexAppServerError
from tests.test_codex_session import _FakeAppClient, _patch_ensure, _plain_session

pytestmark = pytest.mark.asyncio


def completed(turn_id, status="completed"):
    turn = {"status": status}
    if turn_id:
        turn["id"] = turn_id
    return "turn/completed", {"threadId": "thr-1", "turn": turn}


def error(turn_id, retry=False):
    return "error", {
        "threadId": "thr-1", "turnId": turn_id, "willRetry": retry,
        "error": {"message": "fixture failure"},
    }


def delta(turn_id, text):
    data = {"delta": text}
    if turn_id:
        data["turnId"] = turn_id
    return "item/agentMessage/delta", data


def item(turn_id, text):
    return "item/completed", {
        "turnId": turn_id,
        "item": {"type": "agentMessage", "id": "item", "text": text},
    }


def usage(turn_id, tokens):
    return "thread/tokenUsage/updated", {
        "turnId": turn_id, "tokenUsage": {"last": {"inputTokens": tokens}},
    }


@pytest.fixture
async def app(tmp_path, monkeypatch):
    session = _plain_session(working_dir=str(tmp_path))
    session._use_app_server = True
    client = _FakeAppClient(session, [])
    _patch_ensure(session, client)
    events, logs, tasks = [], [], []
    monkeypatch.setattr(codex_session, "_log", logs.append)

    async def stream(event):
        events.append(event)

    session._stream_event_callback = stream
    session._terminalize_dead = AsyncMock()
    state = SimpleNamespace(
        session=session, client=client, logs=logs, events=events,
        send=session._on_appserver_notification, early=[], starts=0, fail=None, omit_id=False, stall=False,
    )

    transport_failure = asyncio.get_running_loop().create_future()
    client.fail_transport = transport_failure.set_exception

    async def request(method, params=None, *, timeout=600, on_success=None):
        if method != "turn/start":
            return await _FakeAppClient.request(client, method, params, timeout=timeout)
        turn_id = f"t{state.starts}"
        state.starts += 1
        for notification in state.early:
            await state.send(*notification)
        if state.stall or transport_failure.done():
            await transport_failure
        if state.fail:
            raise state.fail
        if on_success:
            on_success()
        return {"turn": {} if state.omit_id else {"id": turn_id}}

    client.request = request

    async def start():
        receipt = asyncio.get_running_loop().create_future()
        task = asyncio.create_task(session._exec_codex_app_server(
            "fixture prompt", scheduler_delivery=receipt,
        ))
        tasks.append(task)
        assert await asyncio.wait_for(receipt, 3)
        return task

    state.start = start
    try:
        yield state
    finally:
        for task in tasks:
            if not task.done():
                task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


async def test_retryable_error_keeps_one_turn_alive_through_success(app):
    task = await app.start()
    await app.send(*error("t0", retry=True))
    assert not app.session._turn_done.done()
    assert not app.session._active_turn_result.failed
    assert not app.session._active_turn_result.errors
    assert any("retry" in entry.lower() for entry in app.logs)
    await app.send(*item("t0", "answer"))
    await app.send(*completed("t0"))
    result = await asyncio.wait_for(task, 3)
    assert result.text_parts == ["answer"]
    assert not result.failed and not result.errors
    assert app.starts == 1


@pytest.mark.parametrize("status", ["failed", "completed", "interrupted"])
async def test_previous_error_then_late_completion_cannot_release_next_turn(app, status):
    first = await app.start()
    await app.send(*error("t0"))
    assert (await asyncio.wait_for(first, 3)).errors == ["fixture failure"]
    second = await app.start()
    assert app.session.codex_session_id == "thr-1"
    await app.send(*completed("t0", status))
    assert not app.session._turn_done.done()
    await app.send(*item("t1", "second"))
    await app.send(*completed("t1"))
    result = await asyncio.wait_for(second, 3)
    assert result.text_parts == ["second"]
    assert not result.failed and not result.errors


async def test_stale_error_cannot_fail_turn_and_missing_retry_flag_is_terminal(app):
    task = await app.start()
    await app.send(*error("old"))
    assert not app.session._turn_done.done()
    await app.send("error", {"error": {"message": "unidentified error"}})
    assert (await asyncio.wait_for(task, 3)).errors == ["unidentified error"]


@pytest.mark.parametrize("before_reply", [True, False])
async def test_stale_items_deltas_and_usage_filtered_before_ui_and_result(app, before_reply):
    sequence = [
        item("old", "discard"), delta("old", "discard"), delta("t0", "one"),
        usage("t0", 12), usage("old", 999), delta(None, "two"), item("t0", "answer"),
        completed("old", "failed"), completed("t0"),
    ]
    if before_reply:
        app.early = sequence
    task = await app.start()
    if not before_reply:
        for notification in sequence:
            await app.send(*notification)
    result = await asyncio.wait_for(task, 3)
    assert [e["delta"] for e in app.events if e["type"] == "assistant_delta"] == ["one", "two"]
    assert result.text_parts == ["answer"]
    assert result.input_tokens == 12
    assert not result.failed and not result.errors
    assert sum("stale" in s and "old" in s for s in app.logs) == 1


@pytest.mark.parametrize("failure", [CodexAppServerError("start rejected"), asyncio.TimeoutError()])
async def test_failed_start_discards_early_events_including_missing_ids(app, failure):
    app.early = [delta(None, "early"), item("t0", "early"), completed("t0")]
    app.fail = failure
    result = await asyncio.wait_for(app.session._exec_codex_app_server("request"), 3)
    assert result.failed and not result.text_parts
    assert not any(e["type"] in {"assistant_delta", "turn_completed"} for e in app.events)
    assert app.starts == 1
    assert app.client.closed


async def test_finished_turn_flood_does_not_fill_early_queue_with_missing_start_id(app):
    first = await app.start()
    await app.send(*completed("t0"))
    assert not (await asyncio.wait_for(first, 3)).failed
    app.omit_id = True
    app.early = [item("t0", "stale")] * 1024 + [
        delta(None, "first"), delta("new", "second"), item("new", "actual"), completed(None),
    ]
    result = await asyncio.wait_for(await app.start(), 3)
    assert not result.failed and result.text_parts == ["actual"]
    assert [e["delta"] for e in app.events if e["type"] == "assistant_delta"] == [
        "first", "second",
    ]
    assert sum("stale" in s and "t0" in s for s in app.logs) == 1


@pytest.mark.parametrize("stall", [False, True])
async def test_early_overflow_closes_transport_without_resubmitting(app, monkeypatch, stall):
    app.stall = stall
    monkeypatch.setattr(codex_session, "APP_SERVER_EARLY_EVENT_LIMIT", 3, raising=False)
    app.early = [delta(None, "one"), delta("t0", "two"), item("t0", "three"), completed("t0")]
    result = await asyncio.wait_for(app.session._exec_codex_app_server("request"), 3)
    assert result.failed and any("overflow" in msg for msg in result.errors)
    assert app.client.closed
    app.session._terminalize_dead.assert_awaited_once()
    assert app.starts == 1
    assert not any(e["type"] == "assistant_delta" for e in app.events)


async def test_new_events_cannot_overtake_buffered_deltas_during_drain(app):
    entered, release = asyncio.Event(), asyncio.Event()
    output = []

    async def stream(event):
        if event["type"] != "assistant_delta":
            return
        if event["delta"] == "one":
            entered.set()
            await release.wait()
        output.append(event["delta"])

    app.session._stream_event_callback = stream
    app.early = [delta(None, "one"), delta("t0", "two")]
    pending = asyncio.create_task(app.start())
    try:
        await asyncio.wait_for(entered.wait(), 3)
        await app.send(*delta("t0", "three"))
        await app.send(*completed("t0"))
        assert output == []
    finally:
        release.set()
        task = await asyncio.wait_for(pending, 3)
    assert not (await asyncio.wait_for(task, 3)).failed
    assert output == ["one", "two", "three"]


async def test_start_reply_and_delta_burst_in_one_read(app):
    import json

    from tests.test_codex_app_server import _feed, _settle, make_client

    client, reader, writer = make_client(notification_handler=app.send)
    _patch_ensure(app.session, client)
    task = asyncio.create_task(app.session._exec_codex_app_server("request"))
    try:
        await _settle()
        request, = writer.frames()
        assert request["method"] == "thread/start"
        _feed(reader, {"id": request["id"], "result": {"thread": {"id": "thr-1"}}})
        await _settle()
        start = writer.frames()[-1]
        assert start["method"] == "turn/start"
        frames = [{"id": start["id"], "result": {"turn": {"id": "t0"}}}]
        expected = [str(i) for i in range(1000)]
        for method, params in [*(delta("t0", text) for text in expected), completed("t0")]:
            frames.append({"method": method, "params": params})
        # One reader wake-up: no opportunity for the caller to consume the
        # start response between the response frame and subsequent deltas.
        reader.feed_data(b"".join((json.dumps(frame) + "\n").encode() for frame in frames))
        result = await asyncio.wait_for(task, 3)
        assert not result.failed and not result.errors
        assert [e["delta"] for e in app.events if e["type"] == "assistant_delta"] == expected
        assert [f["method"] for f in writer.frames()] == ["thread/start", "turn/start"]
    finally:
        if not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        await client.close()
