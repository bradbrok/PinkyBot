"""Scheduled prompts should reach the pane exactly as the client records them."""

import asyncio
import hashlib

import pytest

from pinky_daemon.scheduler import AgentScheduler
from pinky_daemon.tmux_session import TmuxCommandResult
from tests.test_schedule_fire_trace import rows as trace_rows
from tests.test_scheduler_unreceipted_paste import FIRST, _pastes, _rows, _settle, _user
from tests.test_scheduler_unreceipted_paste import clock as clock
from tests.test_scheduler_unreceipted_paste import harness as harness
from tests.test_tmux_fold_remove_consumption import _cc_21278_chain, _cc_21278_envelope


@pytest.fixture
async def scheduler(harness):
    session = harness.session

    async def wake(_agent, _session, prompt, *, schedule_receipt, busy_deliver_at):
        return await session.send_scheduler_prompt(
            prompt,
            on_accept=schedule_receipt.accept,
            busy_deliver_at=busy_deliver_at,
        )

    engine = AgentScheduler(
        harness.registry,
        wake_callback=wake,
        delivery_inflight_fn=lambda _, text: session.scheduler_wake_inflight(text),
        delivery_session_fn=lambda _: session._scheduler_paste_session_id,
    )
    try:
        yield engine
    finally:
        await engine.stop()


def _schedule(harness, prompt):
    return harness.registry.add_schedule("worker", "* * * * *", name="check", prompt=prompt)


def _queue(text):
    return [
        {"type": "queue-operation", "operation": "enqueue", "content": text},
        {"type": "queue-operation", "operation": "dequeue"},
    ]


def _pending(harness, stored):
    schedule = _schedule(harness, stored)
    pending, _ = harness.registry.persist_schedule_wake(
        schedule.id,
        agent_name="worker",
        schedule_name=schedule.name,
        prompt=stored,
        fired_at=harness.clock.now,
    )
    return pending


@pytest.mark.parametrize(
    "stored",
    [FIRST, "\n" + FIRST, FIRST + "\n", "\n" + FIRST + "\n\n"],
    ids=["plain", "leading", "trailing", "both"],
)
@pytest.mark.parametrize(
    "entries",
    [
        pytest.param([_user(FIRST)], id="user"),
        pytest.param([_user("\n\n" + _cc_21278_envelope(FIRST) + "\n")], id="wrapped"),
        pytest.param(_queue(FIRST), id="dequeue"),
        pytest.param(_cc_21278_chain(FIRST, False), id="remove-first"),
        pytest.param(_cc_21278_chain(FIRST, True), id="attachment-first"),
        pytest.param(_cc_21278_chain(_cc_21278_envelope(FIRST), False), id="wrapped-remove-first"),
        pytest.param(
            _cc_21278_chain(_cc_21278_envelope(FIRST), True), id="wrapped-attachment-first"
        ),
    ],
)
async def test_replayed_wake_matches_client_rows(harness, scheduler, stored, entries):
    pending = _pending(harness, stored)
    replay = asyncio.create_task(scheduler._replay_pending_for_agent("worker"))
    harness.tasks.append(replay)
    await _settle()
    assert len(_pastes(harness)) == 1
    await _rows(harness, *entries)
    row = harness.registry.get_schedule_wake_by_fire(pending.schedule_id, pending.fired_at)
    assert row.accepted_at
    await asyncio.wait_for(replay, timeout=5)


async def test_user_row_during_paste(harness, scheduler):
    schedule = _schedule(harness, FIRST + "\n")
    accepted = []

    async def paste(text, *, enter):
        await _rows(harness, _user(FIRST))
        row = harness.registry.get_schedule_wake_by_fire(schedule.id, harness.clock.now)
        accepted.append(bool(row.accepted_at))
        return TmuxCommandResult(0, "", "")

    harness.control.paste_text.side_effect = paste
    await scheduler._check_schedules(harness.clock.now)
    await _settle()
    assert accepted == [True]
    assert _pastes(harness) == [FIRST]


async def test_delayed_echo_of_dequeued_fire_cannot_confirm_next_fire(harness, scheduler):
    schedule = _schedule(harness, FIRST + "\n")
    read = harness.registry.get_schedule_wake_by_fire
    await scheduler._check_schedules(harness.clock.now)
    await _settle()
    await _rows(harness, *_queue(_pastes(harness)[0]))
    assert read(schedule.id, harness.clock.now).accepted_at
    await _settle()

    harness.clock.now += 60
    harness.clock.updated = harness.clock.now
    await scheduler._check_schedules(harness.clock.now)
    await _settle()
    assert len(_pastes(harness)) == 2
    # The first user row echoes the earlier dequeue. Only the next row
    # belongs to the second fire of the same schedule.
    await _rows(harness, _user(FIRST))
    assert not read(schedule.id, harness.clock.now).accepted_at
    await _rows(harness, _user(FIRST))
    assert read(schedule.id, harness.clock.now).accepted_at


@pytest.mark.parametrize(
    "stored, sent", [("\n  run\n\nnow\t\n", "  run\n\nnow\t"), ("\n\n", "Scheduled wake: check")]
)
async def test_only_delivery_text_changes(harness, scheduler, stored, sent):
    schedule = _schedule(harness, stored)
    await scheduler._check_schedules(harness.clock.now)
    await _settle()
    pending = harness.registry.get_schedule_wake_by_fire(schedule.id, harness.clock.now)
    assert harness.registry.get_schedule(schedule.id).prompt == pending.prompt == stored
    assert _pastes(harness) == [sent]
    assert pending.pasted_prompt == sent
    assert scheduler._wake_prompt_inflight(pending)
    await _rows(harness, _user(sent))
    (record,) = trace_rows(harness.registry)
    assert record["prompt_hash"] == hashlib.sha256(stored.encode()).hexdigest()[:12]
    assert record["user_message_observed_at"] > 0


async def test_replay_checks_original_paste_text_for_an_existing_marker(
    harness, scheduler, monkeypatch
):
    stored = FIRST + "\n"
    pending = _pending(harness, stored)
    assert harness.registry.mark_schedule_wake_pasted(
        pending.schedule_id,
        pending.fired_at,
        pasted_at=harness.clock.now,
        session_id=harness.session._scheduler_paste_session_id,
        pasted_prompt=stored,
    )
    checked = []

    def inflight(text):
        checked.append(text)
        return text == stored

    monkeypatch.setattr(harness.session, "scheduler_wake_inflight", inflight)
    await scheduler._replay_pending_for_agent("worker")
    assert checked and set(checked) == {stored}
    assert not _pastes(harness)
