"""A lost Slack reply must not repeat a destination within one watchdog alert."""

import json
from unittest.mock import AsyncMock, call

import httpx
import pytest

from pinky_daemon import api
from tests.test_owner_identity_routes import owner_headers

PRIMARY = {
    "platform": "slack", "account_id": "W2", "conversation_id": "D23456789",
    "principal_id": "owner",
}
SECOND = {**PRIMARY, "account_id": "W1234", "conversation_id": "C12345678"}
ALIAS = {
    "platform": " SLACK ", "team_id": " W1234 ", "conversation_id": " C12345678 ",
    "principal_id": "owner",
}
OTHER_CHAT = {**SECOND, "conversation_id": "D34567890"}
OTHER_ACCOUNT = {**SECOND, "account_id": "W2"}


@pytest.fixture
async def routes(tmp_path, monkeypatch):
    app = api.create_api(db_path=str(tmp_path / "test.db"), default_working_dir=str(tmp_path))
    state = app.state
    for name, destination in (("sample", PRIMARY), ("alpha", SECOND)):
        state.agents.register(name, working_dir=str(tmp_path / name))
        state.agents.set_token(
            name, "slack", f"fixture-{name}", settings={"account_id": destination["account_id"]},
        )
    posts, logs, outcomes = [], [], []
    send = AsyncMock(wraps=state.broker.send_callback)
    monkeypatch.setattr(state.broker, "_send_callback", send)
    monkeypatch.setattr(api, "_log", logs.append)

    def respond(transport, request):
        assert request.method == "POST" and request.url.path == "/api/chat.postMessage"
        posts.append((request.headers["authorization"], json.loads(request.content)))
        outcome = outcomes.pop(0)
        if outcome == "lost":
            raise httpx.ReadTimeout("lost Slack reply", request=request)
        if outcome == "reject":
            return httpx.Response(200, json={"ok": False, "error": "channel_not_found"})
        return httpx.Response(200, json={"ok": True, "message": {"ts": "1.0"}})

    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", respond)

    async def configure(destinations):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test", headers=owner_headers(),
        ) as client:
            response = await client.put(
                "/system/owner-notification-destinations", json={"destinations": destinations},
            )
        assert response.status_code == 200
        expected = [SECOND if route == ALIAS else route for route in destinations]
        assert response.json()["destinations"] == expected
        logs.clear()

    try:
        yield state, configure, send, posts, logs, outcomes
    finally:
        state.agents.close()


def _assert_attempts(send, posts, destinations):
    expected, calls = [], []
    for destination in destinations:
        account, chat = destination["account_id"], destination["conversation_id"]
        name = "sample" if account == "W2" else "alpha"
        expected.append((f"Bearer fixture-{name}", {"channel": chat, "text": "incident"}))
        calls.append(call(name, "slack", chat, "incident", account_id=account))
    assert posts == expected
    assert send.await_args_list == calls


@pytest.mark.parametrize("extra", [[], [ALIAS], [ALIAS, OTHER_CHAT], [ALIAS, OTHER_ACCOUNT]],
                         ids=["distinct", "duplicate", "next-chat", "next-account"])
async def test_watchdog_lost_reply_tries_each_route_once(routes, extra):
    state, configure, send, posts, logs, outcomes = routes
    await configure([PRIMARY, SECOND, *extra])
    outcomes.extend(["reject", "lost", "ok"])
    delivered = await state.watchdog._alert_fn("sample", "incident")
    _assert_attempts(send, posts, [PRIMARY, SECOND, *extra[1:]])
    assert delivered is (len(extra) == 2)
    fallbacks = [line for line in logs if "OWNER_NOTIFY_ROUTE_FALLBACK" in line]
    assert sum("slack/W1234/C12345678" in line for line in fallbacks) == 1
    failures = [line for line in logs if "owner alert delivery failed" in line]
    assert failures == ([] if delivered else [
        "ERROR watchdog: owner alert delivery failed for sample: ReadTimeout",
    ])


async def test_watchdog_stops_on_first_success(routes):
    state, configure, send, posts, logs, outcomes = routes
    await configure([PRIMARY, SECOND, ALIAS])
    outcomes.append("ok")
    assert await state.watchdog._alert_fn("sample", "incident") is True
    _assert_attempts(send, posts, [PRIMARY])
    assert not any("OWNER_NOTIFY_ROUTE_FALLBACK" in line for line in logs)


async def test_scheduler_keeps_its_existing_attempts_and_logs(routes):
    state, configure, send, posts, logs, outcomes = routes
    await configure([PRIMARY, SECOND, ALIAS])
    outcomes.extend(["reject", "lost", "ok"])
    assert await state.scheduler._owner_notify_callback("sample", "incident") is False
    _assert_attempts(send, posts, [PRIMARY, SECOND])
    fallback = (
        "api: OWNER_NOTIFY_ROUTE_FALLBACK for scheduler alert agent 'sample' route "
        "slack/W1234/C12345678: preferred sender has no token for the destination account; "
        "using local sender 'alpha'"
    )
    assert [line for line in logs if "OWNER_NOTIFY_" in line] == [
        "api: OWNER_NOTIFY_DELIVERY_FAILURE for scheduler alert agent 'sample' via sender "
        "'sample' route slack/W2/D23456789: SlackError",
        fallback,
        "api: OWNER_NOTIFY_DELIVERY_FAILURE for scheduler alert agent 'sample' via sender "
        "'alpha' route slack/W1234/C12345678: ReadTimeout",
        fallback,
        "api: OWNER_NOTIFY_TERMINAL_FAILURE for scheduler alert agent 'sample': ReadTimeout",
    ]
