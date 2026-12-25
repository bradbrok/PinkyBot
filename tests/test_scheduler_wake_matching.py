"""A missing receipt must not starve an independent scheduled paste."""

import asyncio
from datetime import UTC, datetime
from unittest.mock import AsyncMock

import pytest

from pinky_daemon.scheduler import AgentScheduler
from pinky_daemon.tmux_session import TmuxCommandResult
from tests.test_schedule_fire_trace import fire, rows
from tests.test_scheduler_busy_bound import fire as hourly_fire
from tests.test_scheduler_unreceipted_paste import (
    FIRST,
    SECOND,
    _pastes,
    _rows,
    _settle,
    _user,
)
from tests.test_scheduler_unreceipted_paste import clock as clock
from tests.test_scheduler_unreceipted_paste import harness as harness
from tests.test_tmux_fold_remove_consumption import _cc_21278_chain, _cc_21278_envelope


async def _send(harness, prompt, name, *, deadline=0):
    pending, owner = fire(harness.registry, prompt=prompt, name=name)
    receipt = await harness.session.send_scheduler_prompt(
        prompt,
        on_accept=owner.accept,
        busy_deliver_at=deadline,
    )
    await _settle()
    return pending, receipt


async def test_missing_receipt_does_not_block_independent_due_fire(harness):
    first, old = await _send(harness, FIRST, "first")
    assert _pastes(harness) == [FIRST]
    harness.clock.status = "working"
    harness.clock.now += 599
    second, new = await _send(harness, SECOND, "second")
    assert _pastes(harness) == [FIRST]
    harness.clock.now += 1
    await _settle()
    assert _pastes(harness) == [FIRST, SECOND]
    assert not old.done() and not new.done()

    await _rows(harness, _user(SECOND))
    assert new.result() and not old.done()
    read = harness.registry.get_schedule_wake_by_fire
    assert read(second.schedule_id, second.fired_at).accepted_at
    assert not read(first.schedule_id, first.fired_at).accepted_at
    await _rows(harness, _user(FIRST))
    assert old.result() and read(first.schedule_id, first.fired_at).accepted_at
    assert _pastes(harness) == [FIRST, SECOND]


@pytest.mark.parametrize("blocked", ["same", "contained", "native", "early"])
async def test_hold_ambiguous_or_not_yet_due_paste(harness, blocked):
    _, old = await _send(harness, FIRST, "first")
    if blocked == "native":
        await _rows(harness, {"type": "queue-operation", "operation": "enqueue", "content": FIRST})
    harness.clock.now += 4000
    text = {"same": FIRST, "native": FIRST + "\n", "contained": FIRST + " now"}.get(blocked, SECOND)
    _, new = await _send(
        harness,
        text,
        "second",
        deadline=harness.clock.now + 1 if blocked == "early" else 0,
    )
    assert not old.done() and not new.done()
    assert _pastes(harness) == [FIRST]


@pytest.mark.parametrize("expires", [False, True])
async def test_pasted_fire_releases_delivery_lock_without_replay(harness, monkeypatch, expires):
    from pinky_daemon import scheduler

    session = harness.session
    clock = harness.clock
    pending = hourly_fire(harness.registry, at=clock.now - 600)
    start = clock.now

    async def wake(_agent, _session, prompt, *, schedule_receipt, busy_deliver_at):
        return await session.send_scheduler_prompt(
            prompt,
            on_accept=schedule_receipt.accept,
            busy_deliver_at=busy_deliver_at,
        )

    async def expire(waiter, timeout):
        await _settle()
        clock.now += timeout
        waiter.cancel()
        raise asyncio.TimeoutError

    monkeypatch.setattr(scheduler.asyncio, "wait_for", expire)
    advance = asyncio.Event()

    async def wait_for_budget(tasks, *, timeout):
        assert timeout == 1800
        await advance.wait()
        clock.now += timeout
        return set(), tasks

    if expires:
        monkeypatch.setattr(scheduler.asyncio, "wait", wait_for_budget)
    engine = AgentScheduler(
        harness.registry,
        wake_callback=wake,
        delivery_inflight_fn=lambda _, prompt: session.scheduler_wake_inflight(prompt),
        delivery_session_fn=lambda _: session._scheduler_paste_session_id,
    )
    try:
        await engine._replay_pending_for_agent(pending.agent_name)
        assert clock.now - start == 600
        assert session.scheduler_wake_inflight(pending.prompt)
        key = pending.schedule_id, pending.fired_at
        assert not harness.registry.get_schedule_wake_by_fire(*key).abandoned_at
        if expires:
            advance.set()
            await _settle()
            assert harness.registry.get_schedule_wake_by_fire(*key).abandoned_at == start + 2400
        await engine._replay_pending_for_agent(pending.agent_name)
        assert _pastes(harness) == [pending.prompt]
        await _rows(harness, _user(pending.prompt))
        await _settle()
        row = harness.registry.get_schedule_wake_by_fire(pending.schedule_id, pending.fired_at)
        assert row.accepted_at and not row.abandoned_at
    finally:
        await engine.stop()


@pytest.mark.parametrize("shape", ["queue", "wrapped", "short", "fold"])
@pytest.mark.parametrize("edge", ["left", "right"])
async def test_consume_same_file_across_compaction(harness, shape, edge):
    session = harness.session
    inner = "run task" if shape == "short" else "line\n" * 9 + "x" * 4882
    prompt = "\n" + inner if edge == "left" else inner + "\n"
    wrapped = _cc_21278_envelope(inner)
    session.set_transcript_path(harness.transcript, session_id="run")

    async def write_during_paste(text, *, enter):
        assert text == prompt and enter
        if shape == "queue":
            enqueue, remove, attachment = _cc_21278_chain(wrapped, False)
            await _rows(harness, enqueue)
            assert not receipt.done()
            await _rows(harness, remove)
            assert not receipt.done()
            await _rows(harness, attachment)
        else:
            content = {
                "wrapped": "\n\n" + wrapped + "\n",
                "short": inner,
                "fold": "before\n" + prompt + "\nafter",
            }[shape]
            await _rows(harness, _user(content))
        return TmuxCommandResult(0, "", "")

    harness.control.paste_text.side_effect = write_during_paste
    pending, owner = fire(harness.registry, prompt=prompt)
    receipt = await session.send_scheduler_prompt(prompt, on_accept=owner.accept)
    await asyncio.gather(*session._scheduler_delivery_tasks)
    session.set_transcript_path(harness.transcript, session_id="run")
    await _rows(
        harness,
        {"type": "system", "subtype": "compact_boundary"},
        dict(_user("earlier summary"), isCompactSummary=True),
    )
    assert receipt.done() and receipt.result()
    row = harness.registry.get_schedule_wake_by_fire(pending.schedule_id, pending.fired_at)
    assert row.accepted_at and row.pasted_prompt == prompt
    if shape == "short":
        assert rows(harness.registry)[0]["user_message_observed_at"] > 0
    assert _pastes(harness) == [prompt]


@pytest.mark.parametrize("reason", ["before_paste", "wrong_source"])
@pytest.mark.parametrize("shape", ["queue", "user", "fold"])
async def test_reject_equal_text_outside_paste_ticket(harness, capsys, shape, reason):
    session = harness.session
    await _rows(harness, _user("history"))
    _, receipt = await _send(harness, FIRST + "\n", "repeat")
    turn = session._scheduler_pending_turns[-1]
    device, inode = turn.transcript_file_identity_at_paste
    source = (device, inode + (reason == "wrong_source"))
    offset = turn.transcript_offset_at_paste - (reason == "before_paste")
    content = _cc_21278_envelope(FIRST)
    entries = {
        "queue": _cc_21278_chain(content, False),
        "user": [_user(content)],
        "fold": [_user("before " + FIRST + "\n after")],
    }[shape]
    for i, entry in enumerate(entries):
        session._on_transcript_entry(entry, entry_offset=offset + i, source_identity=source)
    assert not receipt.done()
    lines = [
        line
        for line in capsys.readouterr().err.splitlines()
        if "SCHEDULER_RECEIPT_REJECTED" in line
    ]
    assert len(lines) == 1 and f"reason={reason}" in lines[0] and FIRST not in lines[0]


async def test_newlines_only_at_edges_and_no_old_occurrence_reuse(harness):
    await _rows(harness, _user(FIRST))
    _, receipt = await _send(harness, "\n" + FIRST, "repeat")
    for bad in (" " + FIRST, FIRST + "\t", FIRST.replace(" ", "  "), FIRST.replace(" ", "\n")):
        await _rows(harness, _user(bad))
    assert not receipt.done()
    await _rows(harness, _user(FIRST))
    assert receipt.result()
    _, newer = await _send(harness, FIRST + "\n", "next")
    turn = harness.session._scheduler_pending_turns[-1]
    harness.session._on_transcript_entry(
        _user(FIRST),
        entry_offset=0,
        source_identity=turn.transcript_file_identity_at_paste,
    )
    assert not newer.done()


async def test_compaction_summary_cannot_receipt_a_repeated_wake(harness):
    _, receipt = await _send(harness, FIRST + "\n", "repeat")
    await _rows(harness, dict(_user("old input: " + FIRST + "\n"), isCompactSummary=True))
    assert not receipt.done()
    assert harness.session._phantom_consumption_verdicts(harness.session._inflight_metas) == [False]


async def test_foreign_dequeue_cannot_consume_local_enqueue(harness):
    _, receipt = await _send(harness, FIRST + "\n", "repeat")
    await _rows(harness, {"type": "queue-operation", "operation": "enqueue", "content": FIRST})
    offset = harness.transcript.stat().st_size
    harness.session._on_transcript_entry(
        {"type": "queue-operation", "operation": "dequeue"},
        entry_offset=offset,
        source_identity=(0, 1),
    )
    assert not receipt.done()
    await _rows(harness, {"type": "queue-operation", "operation": "dequeue"})
    assert receipt.result()


def _enqueue(text):
    return {"type": "queue-operation", "operation": "enqueue", "content": text}


def _dequeue():
    return {"type": "queue-operation", "operation": "dequeue"}


def _switch(harness, path):
    path.touch()
    assert harness.session.set_transcript_path(path, session_id="run")
    harness.transcript = path


@pytest.mark.parametrize("switch", ["before_enqueue", "after_enqueue", "new_inode"])
async def test_bound_queue_continues_across_switch(harness, tmp_path, switch):
    session = harness.session
    _switch(harness, harness.transcript)
    await _rows(harness, _user("history" * 50))
    _, first = await _send(harness, FIRST, "first")
    if switch != "before_enqueue":
        await _rows(harness, _enqueue(FIRST))
    new = tmp_path / "next.jsonl"
    if switch == "new_inode":
        new.write_bytes(harness.transcript.read_bytes())
        new.replace(harness.transcript)
    else:
        _switch(harness, new)
    if switch == "before_enqueue":
        await _rows(harness, _enqueue(FIRST))
    assert not first.done()
    await _rows(harness, _dequeue())
    assert first.done() and first.result()
    assert not session._pane_queue_operations
    await _rows(harness, _user(FIRST))
    _, second = await _send(harness, SECOND, "second")
    assert _pastes(harness) == [FIRST, SECOND]
    await _rows(harness, _enqueue(SECOND), _dequeue(), _user(SECOND))
    assert second.result() and not session._pane_queue_operations


async def test_old_file_cannot_claim_or_advance_new_binding(harness, tmp_path):
    session = harness.session
    _switch(harness, harness.transcript)
    _, receipt = await _send(harness, FIRST, "first")
    await _rows(harness, _enqueue(FIRST))
    stat = harness.transcript.stat()
    _switch(harness, tmp_path / "next.jsonl")
    for row in (_enqueue(SECOND), _dequeue(), _user(FIRST)):
        session._on_transcript_entry(
            row, entry_offset=stat.st_size, source_identity=(stat.st_dev, stat.st_ino)
        )
    assert not receipt.done()
    assert [e.content for e in session._pane_queue_operations] == [FIRST]
    await _rows(harness, _dequeue())
    assert receipt.result()


@pytest.mark.parametrize("invalid", ["old", "other_session", "no_zone", "malformed"])
async def test_rejected_bound_dequeue_still_advances_queue(harness, tmp_path, invalid):
    session = harness.session
    _switch(harness, harness.transcript)
    _, receipt = await _send(harness, FIRST, "first")
    await _rows(harness, _enqueue(FIRST), _enqueue("other"))
    _switch(harness, tmp_path / "next.jsonl")
    # Even a future timestamp cannot establish ordering without a time zone.
    future = datetime.fromtimestamp(harness.clock.now + 86400, UTC)
    fields = {
        "old": {"timestamp": datetime.fromtimestamp(harness.clock.now - 1, UTC).isoformat()},
        "other_session": {"sessionId": "foreign"},
        "no_zone": {"timestamp": future.replace(tzinfo=None).isoformat()},
        "malformed": {"timestamp": "invalid"},
    }[invalid]
    await _rows(harness, dict(_dequeue(), **fields), dict(_user(FIRST), **fields))
    assert not receipt.done()
    assert [e.content for e in session._pane_queue_operations] == ["other"]
    await _rows(harness, _dequeue())
    assert not session._pane_queue_operations and not receipt.done()
    await _rows(harness, _enqueue(FIRST), _dequeue())
    assert receipt.result()


async def test_unbound_paste_cannot_claim_dequeue_in_new_file(harness, tmp_path):
    session = harness.session
    assert not session._bound_transcript_session_id
    _, first = await _send(harness, FIRST, "first")
    await _rows(harness, _enqueue(FIRST))
    assert len(session._pane_queue_operations) == 1
    _switch(harness, tmp_path / "new.jsonl")
    await _rows(harness, _dequeue(), _user(FIRST))
    assert not first.done() and not session._pane_queue_operations

    harness.clock.now += 599
    _, second = await _send(harness, SECOND, "second")
    assert _pastes(harness) == [FIRST]
    harness.clock.now += 1
    await _settle()
    assert _pastes(harness) == [FIRST, SECOND]
    await _rows(harness, _enqueue(SECOND), _dequeue(), _user(SECOND))
    assert second.result() and not first.done()


async def test_row_without_session_id_cannot_cross_session_rebind(harness, tmp_path, monkeypatch):
    session = harness.session
    assert session.set_transcript_path(harness.transcript, session_id="previous")
    # A fresh launch retains the old binding until its first hook arrives.
    # Drive the tailer by hand so the paste lands inside that window.
    await session._stop_tailer()
    monkeypatch.setattr(session._tailer, "start", AsyncMock())
    monkeypatch.setattr(session, "_delayed_first_bind_recovery", AsyncMock())
    await session._start_tailer()
    _, receipt = await _send(harness, FIRST, "first")
    assert session._scheduler_pending_turns[-1].transcript_session_id_at_paste == "previous"
    _switch(harness, tmp_path / "new.jsonl")
    await _rows(harness, _user(FIRST))
    assert not receipt.done()
    assert not rows(harness.registry)[0]["user_message_observed_at"]


@pytest.mark.parametrize("kind", ["queue", "user", "fold", "attachment"])
async def test_bound_rows_use_time_across_files(harness, tmp_path, kind):
    _switch(harness, harness.transcript)
    await _rows(harness, _user("history" * 100))
    _, receipt = await _send(harness, FIRST, "first")
    _switch(harness, tmp_path / "new.jsonl")
    for age in (-1, 1):
        timestamp = datetime.fromtimestamp(harness.clock.now + age, UTC).isoformat()
        entries = {
            "queue": [_enqueue(FIRST), _dequeue(), _user(FIRST)],
            "user": [_user(FIRST)],
            "fold": [_user("before " + FIRST + " after")],
            "attachment": _cc_21278_chain(_cc_21278_envelope(FIRST), False),
        }[kind]
        await _rows(harness, *(dict(row, timestamp=timestamp, sessionId="run") for row in entries))
        assert receipt.done() == (age > 0)
        if kind in ("user", "fold"):
            assert bool(rows(harness.registry)[0]["user_message_observed_at"]) == (age > 0)
    assert receipt.result()


async def test_stalled_native_queue_preserves_both_receipts_in_order(harness):
    _, first = await _send(harness, FIRST + "\n", "first")
    await _rows(harness, _enqueue(FIRST))
    harness.clock.now += 599
    _, second = await _send(harness, SECOND, "second")
    assert _pastes(harness) == [FIRST + "\n"]
    harness.clock.now += 1
    await _settle()
    assert _pastes(harness) == [FIRST + "\n", SECOND]
    await _rows(harness, _enqueue(SECOND))
    assert not first.done() and not second.done()
    await _rows(harness, _dequeue(), _user(FIRST))
    assert first.result() and not second.done()
    await _rows(harness, _dequeue(), _user(SECOND))
    assert second.result() and not harness.session._pane_queue_operations
    assert _pastes(harness) == [FIRST + "\n", SECOND]


async def test_pending_paste_cannot_be_overtaken_before_recording(harness):
    release = asyncio.Event()

    async def paste(text, *, enter):
        await release.wait()
        return TmuxCommandResult(0, "", "")

    harness.control.paste_text.side_effect = paste
    try:
        await _send(harness, FIRST, "first")
        harness.clock.now += 600
        await _send(harness, SECOND, "second")
        first, second = harness.session._scheduler_pending_turns
        assert first.pane_delivery_started and not first.pane_delivery_recorded
        assert harness.session._scheduler_pane_busy(second)
    finally:
        release.set()
        await _settle()


async def test_stored_edge_blank_is_significant(harness):
    _, receipt = await _send(harness, " " + FIRST, "first")
    await _rows(harness, _user(FIRST))
    assert not receipt.done()
    await _rows(harness, _user(" " + FIRST))
    assert receipt.result()
