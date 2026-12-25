"""Only a provably unsent paste may relinquish its write-ahead marker."""

from unittest.mock import AsyncMock

import pytest

from pinky_daemon.scheduler import AgentScheduler, ScheduleWakeReceipt
from pinky_daemon.tmux_session import TmuxCommandResult, _TmuxControl
from tests.test_scheduler_busy_bound import fire
from tests.test_scheduler_unreceipted_paste import _settle
from tests.test_scheduler_unreceipted_paste import clock as clock
from tests.test_scheduler_unreceipted_paste import harness as harness


@pytest.mark.parametrize(
    "stage,error,retry",
    [
        ("load-buffer", "cannot load buffer", True),
        ("paste-buffer", "can't find session: test", True),
        ("paste-buffer", "lost server", False),
        ("send-keys", "cannot send Enter", False),
        ("send-keys", "can't find session: test", False),
    ],
)
async def test_failed_paste_across_restart(harness, monkeypatch, stage, error, retry):
    registry = harness.registry
    pending = fire(registry, at=harness.clock.now - 1500)
    session = harness.session
    commands = []

    def read():
        return registry.get_schedule_wake_by_fire(pending.schedule_id, pending.fired_at)

    async def run(command, *args, **kwargs):
        assert read().pasted_at > 0
        commands.append(command)
        if command == stage:
            return TmuxCommandResult(1, "", error)
        return TmuxCommandResult(0, "", "")

    async def paste(text, *, enter):
        return await _TmuxControl.paste_text(
            harness.control,
            text,
            enter=enter,
            enter_delay_ms=0,
        )

    harness.control._run.side_effect = run
    harness.control.paste_text.side_effect = paste
    monkeypatch.setattr(session, "disconnect", AsyncMock())
    owner = ScheduleWakeReceipt(registry, pending.schedule_id, pending.fired_at)
    receipt = await session.send_scheduler_prompt(pending.prompt, on_accept=owner.accept)
    turn = session._scheduler_pending_turns[-1]
    assert await receipt is False
    await _settle()
    assert commands[-1] == stage
    assert not read().accepted_at
    assert bool(read().pasted_at) is not retry
    assert turn.pane_delivery_started is not retry

    delivered = []

    async def wake(_agent, _session, prompt, *, schedule_receipt):
        delivered.append(prompt)
        assert schedule_receipt.mark_pasted("new", prompt)
        return schedule_receipt.accept()

    engine = AgentScheduler(registry, wake_callback=wake, delivery_session_fn=lambda _: "new")
    try:
        await engine._replay_pending_for_agent(pending.agent_name)
        await engine._replay_pending_for_agent(pending.agent_name)
        if retry:
            assert delivered == [pending.prompt]
            assert read().accepted_at and not read().abandoned_at
        else:
            assert delivered == []
            assert read().last_error.startswith("PASTED_UNCONFIRMED_SESSION_LOST")
    finally:
        await engine.stop()


async def test_release_cannot_clear_a_retry_or_accepted_marker(harness):
    registry = harness.registry
    pending = fire(registry, at=harness.clock.now - 60)
    key = pending.schedule_id, pending.fired_at
    first = ScheduleWakeReceipt(registry, *key)
    assert first.mark_pasted("initial", pending.prompt)
    assert not registry.release_unsent_schedule_paste(
        *key,
        session_id="foreign",
        pasted_at=harness.clock.now,
    )
    sent_at = harness.clock.now
    assert first.release_unsent_paste()
    row = registry.get_schedule_wake_by_fire(*key)
    assert (row.pasted_at, row.pasted_session_id, row.pasted_prompt) == (0, "", "")
    harness.clock.now += 1
    retry = ScheduleWakeReceipt(registry, *key)
    assert retry.mark_pasted("initial", pending.prompt)
    assert not registry.release_unsent_schedule_paste(
        *key,
        session_id="initial",
        pasted_at=sent_at,
    )
    assert retry.accept()
    assert not retry.release_unsent_paste()
    row = registry.get_schedule_wake_by_fire(*key)
    assert row.accepted_at and row.pasted_at == harness.clock.now
