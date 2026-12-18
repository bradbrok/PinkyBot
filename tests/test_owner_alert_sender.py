"""Owner alerts keep their configured destination when a sibling has to send."""

import json
from unittest.mock import AsyncMock, Mock

import httpx
import pytest

from pinky_daemon import api, tmux_session

OWNER = {
    "platform": "slack", "account_id": "workspace", "conversation_id": "D_OWNER",
    "principal_id": "owner",
}


def _bind(state, name, account="workspace"):
    state.agents.set_token(name, "slack", f"fixture-{name}", settings={"account_id": account})


@pytest.fixture
def alerts(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    state = api.create_api(
        db_path=str(tmp_path / "test.db"), default_working_dir=str(tmp_path),
    ).state
    for name in ("alerts", "sample"):
        state.agents.register(name, transport="tmux", working_dir=str(tmp_path / name))
    state.agents.set_owner_notification_destinations([OWNER])
    _bind(state, "alerts")
    _bind(state, "sample", "other")
    calls, logs = [], []

    # Keep the actual broker, adapter selection, authorization header and Slack JSON.
    def respond(transport, request):
        body = json.loads(request.content)
        calls.append((request.url.path, request.headers["authorization"], body))
        return httpx.Response(200, json={"ok": True, "message": {"ts": "1.0"}})

    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", respond)
    monkeypatch.setattr(api, "_log", logs.append)
    try:
        yield state, calls, logs
    finally:
        state.agents.close()


def _assert_delivered(calls, logs, kind, message, sender="alerts"):
    assert calls == [
        ("/api/chat.postMessage", f"Bearer fixture-{sender}", {"channel": "D_OWNER", "text": message}),
    ]
    fallback = [line for line in logs if "OWNER_NOTIFY_ROUTE_FALLBACK" in line]
    if sender == "sample":
        assert not fallback
    else:
        assert fallback == [
            f"api: OWNER_NOTIFY_ROUTE_FALLBACK for {kind} alert agent 'sample' route "
            "slack/workspace/D_OWNER: preferred sender has no token for the destination "
            "account; using local sender 'alerts'"
        ]
    assert not any("OWNER_NOTIFY_DELIVERY_FAILURE" in line or "OWNER_NOTIFY_TERMINAL_FAILURE" in line
                   or "owner alert delivery failed" in line for line in logs)


@pytest.mark.parametrize("timeout", [False, True], ids=["exhaustion", "timeout"])
async def test_cold_start_alert_uses_sibling(alerts, monkeypatch, timeout):
    state, calls, logs = alerts
    error = TimeoutError() if timeout else tmux_session._AmbiguousSessionAbsenceError("uncertain")
    probe = AsyncMock(side_effect=error)
    monkeypatch.setattr(tmux_session._TmuxControl, "has_session", probe)
    monkeypatch.setattr(tmux_session, "_async_sleep", AsyncMock())

    with pytest.raises(TimeoutError if timeout else tmux_session._ColdStartProbeExhaustedError):
        await state.broker._ensure_session_callback("sample")
    assert probe.await_count == (1 if timeout else 3)
    warning, = state.activity.list(agent_name="sample", event_type="watchdog_warn")
    message = warning["title"]
    if timeout:
        assert message.startswith("WARNING: sample/main cold-start connect timed out at ")
        assert message.endswith("(alert #1). Session not started.")
    else:
        assert message == (
            "sample/main failed to start. The tmux session state was still uncertain "
            "after three probes."
        )
    _assert_delivered(calls, logs, "watchdog", message)


@pytest.mark.parametrize("kind", ["scheduler", "watchdog"])
@pytest.mark.parametrize("preferred_bound", [True, False])
async def test_owner_alert_selects_sender(alerts, monkeypatch, kind, preferred_bound):
    state, calls, logs = alerts
    if preferred_bound:
        _bind(state, "sample")
    resolve = Mock(wraps=state.agents.resolve_owner_notification_sender)
    monkeypatch.setattr(state.agents, "resolve_owner_notification_sender", resolve)
    notify = (state.watchdog._alert_fn if kind == "watchdog"
              else state.scheduler._owner_notify_callback)
    assert await notify("sample", "incident") is True
    if preferred_bound:
        resolve.assert_not_called()
    else:
        resolve.assert_called_once_with("sample", "slack", "workspace")
    _assert_delivered(calls, logs, kind, "incident", "sample" if preferred_bound else "alerts")


async def test_watchdog_no_bound_sender_fails_once_without_changing_destination(alerts, monkeypatch):
    state, calls, logs = alerts
    state.agents.update("alerts", enabled=False)
    state.agents.set_setting("operator_platform", "slack")
    state.agents.set_setting("operator_chat_id", "D_DEFAULT")
    send = AsyncMock(wraps=state.broker.send_callback)
    monkeypatch.setattr(state.broker, "_send_callback", send)
    assert await state.watchdog._alert_fn("sample", "incident") is False
    send.assert_not_awaited()
    assert not calls
    failures = [line for line in logs if "owner alert delivery failed" in line]
    assert len(failures) == 1 and "sample" in failures[0] and "workspace" in failures[0]
    assert not any("OWNER_NOTIFY_" in line for line in logs)


async def test_watchdog_skips_unbound_destination_before_sibling_delivery(alerts):
    state, calls, logs = alerts
    state.agents.set_owner_notification_destinations([
        {**OWNER, "account_id": "missing", "conversation_id": "D_MISSING"}, OWNER,
    ])
    assert await state.watchdog._alert_fn("sample", "incident") is True
    _assert_delivered(calls, logs, "watchdog", "incident")


async def test_scheduler_skips_unbound_admin_without_fallback(alerts, monkeypatch):
    state, calls, logs = alerts
    state.agents.remove_token("alerts", "slack")
    state.agents.remove_token("sample", "slack")
    send = AsyncMock(wraps=state.broker.send_callback)
    monkeypatch.setattr(state.broker, "_send_callback", send)

    assert await state.scheduler._owner_notify_callback("admin", "permission sweep") is False
    send.assert_not_called()
    assert not calls
    assert not any("OWNER_NOTIFY_ROUTE_FALLBACK" in line for line in logs)
    assert any("OWNER_NOTIFY_TERMINAL_FAILURE for scheduler alert agent 'admin'" in line
               for line in logs)


@pytest.mark.parametrize("kind", ["scheduler", "watchdog"])
@pytest.mark.parametrize("binding", ["account_id", "team_id", "workspace_id"])
@pytest.mark.parametrize("use_ref", [False, True], ids=["inline", "reference"])
async def test_alert_keeps_preferred_sender_accepted_by_broker(alerts, kind, binding, use_ref):
    state, calls, logs = alerts
    settings = {binding: " workspace "}
    if use_ref:
        ref = state.agents.create_bot_token("preferred", "slack", "fixture-sample")
        state.agents.set_token("sample", "slack", "", token_ref=ref["id"], settings=settings)
    else:
        state.agents.set_token("sample", "slack", "fixture-sample", settings=settings)
    destination = dict(OWNER)
    destination[binding] = destination.pop("account_id")
    route, = state.agents.set_owner_notification_destinations([destination])

    result = await state.broker.send_callback(
        "sample", route["platform"], route["conversation_id"], "control",
        account_id=route["account_id"],
    )
    assert result["sent"] is True
    _assert_delivered(calls, logs, kind, "control", "sample")
    calls.clear()

    notify = (state.watchdog._alert_fn if kind == "watchdog"
              else state.scheduler._owner_notify_callback)
    assert await notify("sample", "incident") is True
    _assert_delivered(calls, logs, kind, "incident", "sample")
