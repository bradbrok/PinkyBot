"""Scheduled prompts should reach the pane exactly as the client records them."""

import asyncio
import hashlib
from types import SimpleNamespace

import pytest

from pinky_daemon.scheduler import AgentScheduler
from pinky_daemon.tmux_session import TmuxCommandResult
from tests.test_schedule_fire_trace import rows as trace_rows
from tests.test_scheduler_unreceipted_paste import FIRST, SECOND, _pastes, _rows, _settle, _user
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


def _wrapped(text):
    return "\n\n" + _cc_21278_envelope(text) + "\n"


# Plain and wrapped rows from client 2.1.358, with neutral text, a fixed
# envelope id and shorter lines in the ten-line example. Index by the
# actual paste so a change in formatting can select a different recording.
_REPORT = "report\nstatus\nend"
_LONG = "x" * 4000
_LINES = "\n".join(f"item {i}" for i in range(10))
_CLIENT_ROWS = {
    "\n" + _REPORT + " ": _wrapped("\n" + _REPORT + " "),
    _REPORT + " ": "report\nstatus\nend",
    "\n" + _REPORT: _wrapped("\n" + _REPORT),
    _REPORT: "report\nstatus\nend",
    "a\nb\nc \n": _wrapped("a\nb\nc "),
    "a\nb\nc ": "a\nb\nc",
    "a\nb\nc": "a\nb\nc",
    "\nrun task\n": "\nrun task",
    "\nrun task": "\nrun task",
    "run task": "run task",
    "\n\nrun task  \n\n": _wrapped("\n\nrun task  \n"),
    "\n\nrun task": "\n\nrun task",
    "run task  ": "run task",
    "\n" + _LONG + "\n": _wrapped("\n" + _LONG),
    "\n" + _LONG: _wrapped("\n" + _LONG),
    _LONG: _wrapped(_LONG),
    _LINES + "\n": _wrapped(_LINES),
    _LINES: _wrapped(_LINES),
}


@pytest.mark.parametrize(
    "stored, expected",
    [
        pytest.param("\n" + _REPORT + " ", "\n" + _REPORT, id="triple"),
        pytest.param(_REPORT + " ", _REPORT, id="double"),
        pytest.param("\nrun task\n", "\nrun task", id="lf"),
        pytest.param("\nrun task", "\nrun task", id="lead"),
        pytest.param("\n\nrun task  \n\n", "\n\nrun task", id="both2"),
        pytest.param("\n" + _LONG + "\n", "\n" + _LONG, id="longlf"),
        pytest.param(_LINES + "\n", _LINES, id="oldissue"),
        pytest.param("run task  ", "run task", id="short3"),
    ],
)
async def test_recorded_user_row(harness, scheduler, stored, expected):
    schedule = _schedule(harness, stored)
    await scheduler._check_schedules(harness.clock.now)
    await _settle()
    (sent,) = _pastes(harness)
    await _rows(harness, _user(_CLIENT_ROWS[sent]))
    row = harness.registry.get_schedule_wake_by_fire(schedule.id, harness.clock.now)
    assert row.accepted_at
    assert row.pasted_prompt == sent == expected


@pytest.mark.parametrize(
    "prefix, suffix",
    [("", ""), ("\n", ""), ("", "\n"), ("\n", "\n")],
    ids=["plain", "leading", "trailing", "both"],
)
@pytest.mark.parametrize(
    "shape, attachment_first",
    [
        pytest.param("dequeue", False, id="dequeue"),
        pytest.param("fold", False, id="remove-first"),
        pytest.param("fold", True, id="attachment-first"),
        pytest.param("wrapped-fold", False, id="wrapped-remove-first"),
        pytest.param("wrapped-fold", True, id="wrapped-attachment-first"),
    ],
)
async def test_replayed_wake_matches_client_rows(
    harness, scheduler, prefix, suffix, shape, attachment_first
):
    body = _LINES if shape == "wrapped-fold" else FIRST
    pending = _pending(harness, prefix + body + suffix)
    replay = asyncio.create_task(scheduler._replay_pending_for_agent("worker"))
    harness.tasks.append(replay)
    await _settle()
    # The client retains leading line feeds inside the envelope too.
    content = _cc_21278_envelope(prefix + _LINES) if shape == "wrapped-fold" else prefix + FIRST
    entries = _queue(content) if shape == "dequeue" else _cc_21278_chain(content, attachment_first)
    await _rows(harness, *entries)
    row = harness.registry.get_schedule_wake_by_fire(pending.schedule_id, pending.fired_at)
    assert row.accepted_at
    assert _pastes(harness) == [prefix + body]
    await asyncio.wait_for(replay, timeout=5)


@pytest.mark.parametrize(
    "stored", ["\nreport\nstatus\nend ", "a\nb\nc \n"], ids=["triple", "space-lf"]
)
@pytest.mark.parametrize("early", [True, False], ids=["before-return", "after-return"])
async def test_client_receipt_releases_next_wake_in_same_minute(harness, scheduler, stored, early):
    first = _schedule(harness, stored)
    second = harness.registry.add_schedule("worker", "* * * * *", name="next", prompt=SECOND)
    now = harness.clock.now
    read = harness.registry.get_schedule_wake_by_fire
    accepted = []

    async def record(text):
        await _rows(harness, _user(_CLIENT_ROWS[text]))
        accepted.append(bool(read(first.id, now).accepted_at))

    async def paste(text, *, enter):
        if early and text != SECOND:
            await record(text)
        return TmuxCommandResult(0, "", "")

    harness.control.paste_text.side_effect = paste
    await scheduler._check_schedules(now)
    await _settle()
    if not early:
        await record(_pastes(harness)[0])
    await _settle()
    assert accepted == [True]
    assert read(second.id, now).pasted_at
    assert _pastes(harness)[1:] == [SECOND]
    await _rows(harness, _user(SECOND))
    assert read(second.id, now).accepted_at


# In these captures the client kept the whitespace inside the envelope
# except for the single final LF in base_edge_lf.
_EDGE = "a\nb\nc\\\n "
_WRAPPED = "a\nb\nc\nd\\  "
_PATH = "Report\nStatus\nPath C:\\\n  "


@pytest.mark.parametrize(
    "stored, recorded, early",
    [
        pytest.param(_EDGE, _wrapped("a\nb\nc\\\n "), True, id="base_edge-early"),
        pytest.param(_EDGE, _wrapped("a\nb\nc\\\n "), False, id="base_edge"),
        pytest.param("a\nb\nc\\\n", _wrapped("a\nb\nc\\"), False, id="base_edge_lf"),
        pytest.param(_WRAPPED, _wrapped("a\nb\nc\nd\\  "), True, id="base_wrapped-early"),
        pytest.param(_WRAPPED, _wrapped("a\nb\nc\nd\\  "), False, id="base_wrapped"),
        pytest.param(_PATH, _wrapped("Report\nStatus\nPath C:\\\n  "), True, id="base_path-early"),
        pytest.param(_PATH, _wrapped("Report\nStatus\nPath C:\\\n  "), False, id="base_path"),
    ],
)
async def test_preserve_whitespace_after_backslash(harness, scheduler, stored, recorded, early):
    schedule = _schedule(harness, stored)
    now = harness.clock.now

    async def paste(text, *, enter):
        if early and text == stored:
            await _rows(harness, _user(recorded))
        return TmuxCommandResult(0, "", "")

    harness.control.paste_text.side_effect = paste
    await scheduler._check_schedules(now)
    await _settle()
    assert _pastes(harness) == [stored]
    if not early:
        await _rows(harness, _user(recorded))
    row = harness.registry.get_schedule_wake_by_fire(schedule.id, now)
    assert row.pasted_prompt == stored and row.accepted_at
    if stored.endswith("\n"):
        (trace,) = trace_rows(harness.registry)
        assert trace["accept_evidence"] == "folded_user_row"


async def test_delayed_echo_of_dequeued_fire_cannot_confirm_next_fire(harness, scheduler):
    schedule = _schedule(harness, FIRST + "\n")
    read = harness.registry.get_schedule_wake_by_fire
    await scheduler._check_schedules(harness.clock.now)
    await _settle()
    await _rows(harness, *_queue(FIRST))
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
    "stored, expected, recorded",
    [
        pytest.param("read a\\b\n", "read a\\b", "read a\\b", id="internal-backslash"),
        pytest.param("\n  run task  ", "\n  run task", "\n  run task", id="leading-blanks"),
        pytest.param(
            "line1\n\nline2\nline3\t\n",
            "line1\n\nline2\nline3",
            _wrapped("line1\n\nline2\nline3"),
            id="interior",
        ),
        pytest.param(" \t\r\n", "Scheduled wake: check", "Scheduled wake: check", id="whitespace"),
        pytest.param("\n\n", "Scheduled wake: check", "Scheduled wake: check", id="line-feeds"),
    ],
)
async def test_only_delivery_text_changes(harness, scheduler, stored, expected, recorded):
    schedule = _schedule(harness, stored)
    await scheduler._check_schedules(harness.clock.now)
    await _settle()
    pending = harness.registry.get_schedule_wake_by_fire(schedule.id, harness.clock.now)
    assert harness.registry.get_schedule(schedule.id).prompt == pending.prompt == stored
    assert _pastes(harness) == [expected]
    assert pending.pasted_prompt == expected
    assert scheduler._wake_prompt_inflight(pending)
    await _rows(harness, _user(recorded))
    assert harness.registry.get_schedule_wake_by_fire(schedule.id, harness.clock.now).accepted_at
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


async def test_late_recovery_matches_the_prefixed_transcript(harness, scheduler, monkeypatch):
    from pinky_daemon import agent_registry

    reg = harness.registry
    now = harness.clock.now
    monkeypatch.setattr(agent_registry, "time", SimpleNamespace(time=lambda: harness.clock.now))
    harness.clock.now -= 300
    reg.set_setting("scheduler_last_cron_minute", str(int(now - 300)))
    schedule = reg.add_schedule("worker", "57 * * * *", prompt="check\nstatus", timezone="UTC")
    harness.clock.now = now
    scheduler.prepare_startup_schedules()
    replay = asyncio.create_task(scheduler._replay_pending_for_agent("worker"))
    harness.tasks.append(replay)
    await _settle()
    expected = "[Late wake: due 2027-01-15 07:57 UTC, the daemon was down]\ncheck\nstatus"
    assert _pastes(harness) == [expected]
    await _rows(harness, _user(expected))
    await asyncio.wait_for(replay, timeout=2)
    row = reg.get_schedule_wake_by_fire(schedule.id, now)
    assert row.prompt == row.pasted_prompt == expected and row.accepted_at == now
