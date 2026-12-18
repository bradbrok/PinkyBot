"""A transport edit must not turn a queued SDK label into a tmux main request."""

import asyncio
from unittest.mock import AsyncMock, Mock

import pytest

from pinky_daemon.broker import BrokerMessage
from pinky_daemon.codex_session import CodexSession
from pinky_daemon.streaming_session import StreamingSession
from pinky_daemon.tmux_session import TmuxSession
from pinky_daemon.transport_state import SessionState
from tests.recovery_test_support import EVENT_WAIT_TIMEOUT, closure_value, set_flags
from tests.recovery_test_support import lifecycle_harness as lifecycle_harness
from tests.test_tmux_label_ownership import (
    AGENTS,
    NOTICE,
    _assert_action,
    _assert_refused,
    _client,
    _record_panes,
    _try_label,
    _wait_for_input,
)
from tests.test_tmux_startup_dispatch import managed as managed

MODES = ["off", "b", "both"]


async def _queued(lock, count, task):
    async with asyncio.timeout(EVENT_WAIT_TIMEOUT):
        while sum(not waiter.done() for waiter in lock._waiters or ()) < count:
            assert not task.done(), task.result()
            await asyncio.sleep(0)


async def _queue_behind_peer(managed, monkeypatch, tmp_path, capsys, mode, name, entry):
    app, sessions, _ = managed
    broker, agents = app.state.broker, app.state.agents
    set_flags(monkeypatch, mode)
    _record_panes(monkeypatch, tmp_path)
    lock = closure_value(app, "_container_lifecycle_lock")(name)
    entered, release = asyncio.Event(), asyncio.Event()
    receipt = Mock()
    recorder = AsyncMock(return_value={"sent": True})
    monkeypatch.setattr(broker, "_send_callback", recorder)
    label = "" if entry in {"replay", "chat"} else "notes"

    async def connect_peer(ss, *args, **kwargs):
        assert ss._config.label == "peer"
        entered.set()
        await asyncio.wait_for(release.wait(), EVENT_WAIT_TIMEOUT)
        ss._state_machine._state = SessionState.CONNECTED

    for cls in (StreamingSession, CodexSession):
        monkeypatch.setattr(cls, "connect", connect_peer)
    if entry == "timeout":
        monkeypatch.setattr(TmuxSession, "connect", AsyncMock(side_effect=TimeoutError))
        agents.set_owner_notification_destinations([{
            "platform": "slack", "account_id": "workspace",
            "conversation_id": "owner", "principal_id": "owner",
        }])
        agents.set_token(name, "slack", "fixture", settings={"account_id": "workspace"})

    async with _client(app) as client:
        uri = f"/agents/{name}"
        assert (await client.put(uri, json={"transport": "sdk"})).status_code == 200
        if entry == "replay":
            # A legacy mapping predates validation on the channel assignment endpoint.
            agents.set_channel_session(name, "channel", "")
            agents.approve_user(name, "sender")
            pending = agents.queue_pending_message(
                name, "web", "sender", "fixture", "private input", reply_chat_id="channel",
            )
        capsys.readouterr()
        peer = asyncio.create_task(client.post(uri + "/streaming-sessions", params={"label": "peer"}))
        try:
            await asyncio.wait_for(entered.wait(), EVENT_WAIT_TIMEOUT)
            assert lock.locked()
            # Without fencing, PUT can finish while the peer still owns the lock.
            if mode != "off":
                update = asyncio.create_task(client.put(uri, json={"transport": "tmux"}))
                await _queued(lock, 1, update)
            if entry == "replay":
                request = broker.handle_approval(name, "sender")
            else:
                route = "wake" if entry == "timeout" else entry
                request = _try_label(app, client, name, route, label, receipt)
            task = asyncio.create_task(request)
            await _queued(lock, 1 if mode == "off" else 2, task)
            assert not sessions and agents.get(name).transport == "sdk"
            if mode == "off":
                response = await client.put(uri, json={"transport": "tmux"})
        finally:
            release.set()
        assert (await peer).status_code == 200
        if mode != "off":
            response = await update
        assert response.status_code == 200 and agents.get(name).transport == "tmux"
        async with asyncio.timeout(EVENT_WAIT_TIMEOUT):
            result, = await asyncio.gather(task, return_exceptions=True)

    main = broker.get_streaming_session(name)
    path = tmp_path / "main.input"
    if entry == "replay":
        if result == 1 and main:
            await _wait_for_input(main, path, "private input")
        assert not path.exists() or b"private input" not in path.read_bytes()
        assert [row["id"] for row in agents.get_pending_messages(name, "sender")] == [pending]
        assert isinstance(result, RuntimeError) and "handoff unavailable" in str(result)
    else:
        receipt.accept.assert_not_called()
        assert not app.state.activity.list(agent_name=name, event_type="cold_start_timeout")
        assert not app.state.activity.list(agent_name=name, event_type="watchdog_warn")
        _assert_refused(result)
    recorder.assert_not_called()
    assert not sessions and main is None and not path.exists()
    assert set(broker._streaming[name]) == {"peer"}
    _assert_action(capsys, name, label)


@pytest.mark.parametrize("mode", MODES)
@pytest.mark.parametrize("name", AGENTS)
@pytest.mark.parametrize("entry", ["replay", "wake", "scheduler", "chat"])
async def test_queued_transport_edit(managed, monkeypatch, tmp_path, capsys, mode, name, entry):
    await _queue_behind_peer(managed, monkeypatch, tmp_path, capsys, mode, name, entry)


@pytest.mark.parametrize("mode", MODES)
@pytest.mark.parametrize("name", AGENTS)
async def test_queued_wake_never_times_out_main(managed, monkeypatch, tmp_path, capsys, mode, name):
    await _queue_behind_peer(managed, monkeypatch, tmp_path, capsys, mode, name, "timeout")


@pytest.mark.parametrize("transport", ["sdk", "tmux"])
@pytest.mark.parametrize("label", ["", "   ", "a\nb", "a\x00b", "a\u0085b"])
async def test_invalid_mapping_preserves_assignment(lifecycle_harness, capsys, transport, label):
    h = lifecycle_harness
    agents = h.app.state.agents
    agents.register("sample", transport=transport)
    agents.set_channel_session("sample", "channel", "previous")
    capsys.readouterr()
    response = await h.client.put(
        "/agents/sample/channel-sessions/channel", params={"session_label": label},
    )
    if transport == "tmux":
        _assert_refused(response)
        _assert_action(capsys, "sample", label)
    else:
        assert response.status_code == 400
    assert agents.get_channel_session("sample", "channel") == "previous"


async def test_absent_mapping_defaults_to_main(lifecycle_harness):
    h = lifecycle_harness
    agents = h.app.state.agents
    agents.register("sample", transport="sdk")
    agents.set_channel_session("sample", "channel", "previous")
    response = await h.client.put("/agents/sample/channel-sessions/channel")
    assert response.status_code == 200 and response.json()["session_label"] == "main"
    assert agents.get_channel_session("sample", "channel") == "main"


@pytest.mark.parametrize("mode", MODES)
@pytest.mark.parametrize("edited", [True, False])
async def test_legacy_empty_mapping_at_handoff(lifecycle_harness, monkeypatch, capsys, mode, edited):
    h = lifecycle_harness
    set_flags(monkeypatch, mode)
    main = h.seed()
    broker, agents = h.app.state.broker, h.app.state.agents
    agents.approve_user("sample", "sender")
    agents.set_channel_session("sample", "channel", "")
    send = AsyncMock(return_value=True)
    monkeypatch.setattr(main, "send", send)

    async def attachments(*args):
        if edited:
            agents.update("sample", transport="tmux")

    monkeypatch.setattr(broker, "_download_photo_attachments", attachments)
    message = BrokerMessage("telegram", "channel", "fixture", "sender", "private input", "sample")
    capsys.readouterr()
    await broker.handle_inbound(message)
    if edited:
        send.assert_not_called()
        broker._send_message.assert_awaited_once_with("sample", "telegram", "channel", NOTICE)
        _assert_action(capsys, "sample", "")
    else:
        send.assert_awaited_once()
        broker._send_message.assert_not_called()
    assert h.sessions == [main]
