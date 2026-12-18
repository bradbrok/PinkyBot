"""Cold-start timeout alerts use the configured watchdog destination."""

import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from pinky_daemon import api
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
    h.app.state.agents.set_token(
        "sample", "slack", "fixture", settings={"account_id": "workspace"},
    )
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


@pytest.mark.parametrize("mode", ["off", "both"])
@pytest.mark.parametrize("runtime,transport", [
    ("claude_sdk", "tmux"), ("codex_cli", "tmux"), ("claude_sdk", "sdk"),
])
async def test_repeated_timeouts_reach_adapter(
    lifecycle_harness, tmp_path, monkeypatch, runtime, transport, mode,
):
    h = lifecycle_harness
    set_flags(monkeypatch, mode)
    state = h.app.state
    state.agents.register("sample", runtime=runtime, transport=transport, working_dir=str(tmp_path))
    state.agents.set_owner_notification_destinations([DESTINATION])
    # Hold both attempts in the same wall-clock second without changing the
    # broker's monotonic clock or replacing its outbound duplicate check.
    clock = Mock(wraps=time)
    clock.time.return_value = 1767225600
    monkeypatch.setattr(api, "time", clock)
    monkeypatch.setattr(state.agents, "get_owner_profile", lambda: {"timezone": "Asia/Tokyo"})
    adapter = Mock()
    adapter.send_message.return_value = {"ts": "1.0"}
    monkeypatch.setattr("pinky_outreach.slack.SlackAdapter", lambda _: adapter)
    monkeypatch.setattr(state.agents, "get_raw_token_for_account", lambda *_: "fixture")

    for _ in range(2):
        h.control.start_error = TimeoutError("connect timed out")
        with pytest.raises(TimeoutError):
            await state.broker._ensure_session_callback("sample")
    assert adapter.send_message.call_count == 2
    messages = [call.args[1] for call in adapter.send_message.call_args_list]
    assert len(set(messages)) == 2
    for message in messages:
        assert "sample/main" in message and "2026-01-01 09:00:00 JST" in message
    assert len(state.activity.list(agent_name="sample", event_type="cold_start_timeout")) == 2


@pytest.mark.parametrize("case,marker", [
    ("configured", "watchdog: alert for sample"),
    ("empty", "streaming-start: cold-start timeout alert"),
    ("peer", "streaming-start: cold-start timeout alert"),
    ("activity", "streaming-start: failed to record timeout"),
])
async def test_timeout_escapes_display_label(startup, monkeypatch, capsys, case, marker):
    h, send = startup
    state = h.app.state
    label = "notes\nline\x1b[1m\r\u2028"
    if case != "empty":
        state.agents.set_owner_notification_destinations([DESTINATION])
    if case == "peer":
        async def register_peer(candidate):
            peer = SimpleNamespace(state=SessionState.CONNECTED)
            state.broker.register_streaming(candidate.agent_name, peer, label=label)

        h.control.start_hook = register_peer
    if case == "activity":
        log = state.activity.log

        def fail_timeout_row(*args, **kwargs):
            if kwargs.get("event_type") == "cold_start_timeout":
                raise RuntimeError("activity unavailable")
            return log(*args, **kwargs)

        monkeypatch.setattr(state.activity, "log", fail_timeout_row)
    h.control.start_error = TimeoutError("connect timed out")
    capsys.readouterr()
    with pytest.raises(TimeoutError):
        await state.broker._ensure_session_callback("sample", label=label)
    records = [line for line in capsys.readouterr().err.splitlines() if line.startswith(marker)]
    assert len(records) == 1 and r"sample/notes\nline\x1b[1m\r\u2028" in records[0]
    if case != "activity":
        row, = state.activity.list(agent_name="sample", event_type="cold_start_timeout")
        assert row["metadata"]["label"] == label
    if case in {"peer", "empty"}:
        send.assert_not_awaited()
    else:
        send.assert_awaited_once()
        message = send.await_args.args[3]
        assert message.isprintable() and r"sample/notes\nline\x1b[1m\r\u2028" in message
