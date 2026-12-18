"""Cold-start timeout alerts use the configured watchdog destination."""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from pinky_daemon.transport_state import SessionState
from tests.recovery_test_support import lifecycle_harness as lifecycle_harness
from tests.recovery_test_support import set_flags

DESTINATION = {
    "platform": "slack",
    "account_id": "workspace",
    "conversation_id": "inbox",
    "principal_id": "owner",
}


@pytest.fixture
def startup(lifecycle_harness, monkeypatch, tmp_path):
    h = lifecycle_harness
    set_flags(monkeypatch, "off")
    h.app.state.agents.register("sample", runtime="claude_sdk", working_dir=str(tmp_path))
    send = AsyncMock(return_value={"sent": True})
    monkeypatch.setattr(h.app.state.broker, "_send_callback", send)
    return h, send


async def _time_out(h, *, peer=None):
    timeout = TimeoutError("SDK connect timed out")
    h.control.start_error = timeout
    broker = h.app.state.broker
    with pytest.raises(TimeoutError) as caught:
        await broker._ensure_session_callback("sample", label="notes")
    assert caught.value is timeout
    assert broker.get_streaming_session("sample", "notes") is peer
    row, = h.app.state.activity.list(agent_name="sample", event_type="cold_start_timeout")
    assert row["metadata"] == {"label": "notes", "resume_id": ""}


async def test_timeout_alerts_configured_destination_once(startup):
    h, send = startup
    h.app.state.agents.set_owner_notification_destinations([DESTINATION])
    await _time_out(h)
    send.assert_awaited_once()
    name, platform, conversation, message = send.await_args.args
    assert (name, platform, conversation) == ("sample", "slack", "inbox")
    assert send.await_args.kwargs["account_id"] == "workspace"
    assert name in message and "notes" in message and "timed out" in message
    warning, = h.app.state.activity.list(agent_name=name, event_type="watchdog_warn")
    assert warning["title"] == message


async def test_timeout_alerts_once_with_sleeping_peer(startup):
    h, send = startup
    h.app.state.agents.set_owner_notification_destinations([DESTINATION])
    peer = SimpleNamespace(state=SessionState.IDLE_SLEEPING)

    async def register_peer(candidate):
        h.app.state.broker.register_streaming(candidate.agent_name, peer, label="notes")

    h.control.start_hook = register_peer
    await _time_out(h, peer=peer)
    send.assert_awaited_once()
    message = send.await_args.args[3]
    assert "sample" in message and "notes" in message and "timed out" in message


async def test_timeout_logs_once_without_destination(startup, capsys):
    h, send = startup
    assert not h.app.state.agents.get_owner_notification_destinations()
    capsys.readouterr()
    await _time_out(h)
    send.assert_not_awaited()
    skipped = [
        line for line in capsys.readouterr().err.splitlines()
        if "alert" in line and ("not sent" in line or "not delivered" in line)
    ]
    assert len(skipped) == 1
    assert "not sent" in skipped[0] and "sample" in skipped[0] and "notes" in skipped[0]


async def test_successful_cold_start_after_timeout_does_not_alert_again(startup):
    h, send = startup
    h.app.state.agents.set_owner_notification_destinations([DESTINATION])
    await _time_out(h)
    alerts_before_retry = send.await_count
    h.control.start_error = None
    session = await h.app.state.broker._ensure_session_callback("sample", label="notes")
    assert session.state == SessionState.CONNECTED
    assert send.await_count == alerts_before_retry == 1
    assert len(h.app.state.activity.list(agent_name="sample", event_type="cold_start_timeout")) == 1
