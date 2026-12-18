"""Both tmux transports have exactly one pane per agent, owned by main."""

import asyncio
import copy
import json
import os
import shlex
import time
from unittest.mock import AsyncMock, Mock

import httpx
import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient

from pinky_daemon import api
from pinky_daemon.auth import SESSION_COOKIE_NAME, create_session_cookie
from pinky_daemon.broker import BrokerMessage
from pinky_daemon.codex_tmux_session import CodexTmuxSession
from pinky_daemon.scheduler import ScheduleWakeReceipt
from pinky_daemon.tmux_session import TmuxSession
from pinky_daemon.transport_state import SessionState
from tests.recovery_test_support import EVENT_WAIT_TIMEOUT, closure_value, set_flags
from tests.recovery_test_support import lifecycle_harness as lifecycle_harness
from tests.test_tmux_startup_dispatch import commands
from tests.test_tmux_startup_dispatch import managed as managed

AGENTS = [pytest.param("codex-sample", id="claude"), pytest.param("sample", id="codex")]
NOTICE = (
    "[delivery error] This chat is routed to a session this agent can't run. "
    "Ask the owner to change the chat's routing."
)


def _client(app):
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test",
        cookies={SESSION_COOKIE_NAME: create_session_cookie(os.environ["PINKY_SESSION_SECRET"])},
    )


def _assert_action(capsys, name, label, action="refuse"):
    prefix = "tmux label: "
    lines = [line for line in capsys.readouterr().err.splitlines() if line.startswith(prefix)]
    assert len(lines) == 1
    assert lines[0].isascii() and lines[0].isprintable()
    assert json.loads(lines[0].removeprefix(prefix)) == {
        "agent": name, "label": label, "action": action,
    }


async def _try_label(app, client, name, entry, label, receipt=None):
    try:
        if entry == "post":
            return await client.post(f"/agents/{name}/streaming-sessions", params={"label": label})
        if entry == "chat":
            return await client.post(
                f"/agents/{name}/chat", params={"session": label}, json={"content": "private input"},
            )
        if entry == "wake":
            return await client.post(
                f"/agents/{name}/wake", params={"label": label, "prompt": "private input"},
            )
        if entry == "scheduler":
            return await app.state.scheduler._wake_callback(
                name, f"{name}-{label}", "private input", schedule_receipt=receipt,
            )
        if entry == "delivery":
            return await closure_value(app, "_deliver_streaming")(
                name, "private input", label=label, scheduler=True, schedule_receipt=receipt,
            )
        return await app.state.broker._ensure_session_callback(name, label=label)
    except HTTPException as exc:
        return exc


def _assert_refused(result):
    assert isinstance(result, (httpx.Response, HTTPException)), result
    assert result.status_code == 409
    detail = result.json()["detail"] if isinstance(result, httpx.Response) else result.detail
    assert "extra labels are not supported on this transport" in detail


@pytest.mark.parametrize("entry", ["post", "ensure", "wake", "scheduler", "delivery"])
@pytest.mark.parametrize("name", AGENTS)
async def test_non_main_refused_before_first_start(managed, capsys, entry, name):
    app, sessions, _ = managed
    receipt = Mock()
    async with _client(app) as client:
        result = await _try_label(app, client, name, entry, "notes", receipt)
    _assert_refused(result)
    assert not sessions and not app.state.broker._streaming.get(name)
    assert (name, "notes") not in closure_value(app, "_resume_owners")
    assert (name, "notes") not in app.state.scheduler._sleep_tasks
    receipt.accept.assert_not_called()
    _assert_action(capsys, name, "notes")


@pytest.mark.parametrize("mode", ["off", "a"])
async def test_refused_schedule_stays_pending(lifecycle_harness, monkeypatch, capsys, mode):
    h = lifecycle_harness
    set_flags(monkeypatch, mode)
    agents = h.app.state.agents
    main = h.seed(("claude_sdk", "tmux"))
    schedule = agents.add_schedule("sample", "*/5 * * * *", name="check", prompt="private input")
    fired_at = time.time()
    claimed, pending = agents.claim_schedule_fire(
        schedule.id, timestamp=fired_at, expected_last_run=schedule.last_run,
        agent_name="sample", schedule_name=schedule.name, prompt=schedule.prompt,
    )
    assert claimed
    receipt = ScheduleWakeReceipt(agents, schedule.id, fired_at)
    sender = AsyncMock(side_effect=lambda *a, **kw: receipt.accept())
    monkeypatch.setattr(main, "send_scheduler_prompt", sender)
    result = await _try_label(h.app, h.client, "sample", "scheduler", "notes", receipt)
    _assert_refused(result)
    sender.assert_not_awaited()
    assert [p.id for p in agents.list_pending_schedule_wakes("sample")] == [pending.id]
    assert agents.get_schedule(schedule.id).last_delivered == 0
    _assert_action(capsys, "sample", "notes")


@pytest.mark.parametrize("mode", ["off", "a"])
async def test_watchdog_does_not_tear_down_old_label_after_edit(
    lifecycle_harness, monkeypatch, capsys, mode,
):
    h = lifecycle_harness
    set_flags(monkeypatch, mode)
    old = h.seed(label="notes")
    monkeypatch.setattr(old, "restart_transport", AsyncMock())
    h.app.state.agents.register("sample", transport="tmux")
    result = await h.app.state.watchdog._recover_fn("sample", "notes", "stalled")
    old.restart_transport.assert_not_awaited()
    assert result is False and h.sessions == [old]
    _assert_action(capsys, "sample", "notes")


def _record_panes(monkeypatch, tmp_path):
    initialize = TmuxSession.__init__

    def record_input(session, *args, **kwargs):
        initialize(session, *args, **kwargs)
        path = tmp_path / f"{session._config.label}.input"
        session._build_claude_cmd.return_value = f"/bin/cat > {shlex.quote(str(path))}"

    monkeypatch.setattr(TmuxSession, "__init__", record_input)


async def _wait_for_input(session, path, marker):
    # The pane may read the bytes before the tmux client has even exited.
    # Wait for paste completion too, so teardown cannot cancel that command.
    async with asyncio.timeout(EVENT_WAIT_TIMEOUT):
        while not any(marker in meta.turn.prompt for meta in session._inflight_metas):
            await asyncio.sleep(0.01)
        while not path.exists() or marker.encode() not in path.read_bytes():
            await asyncio.sleep(0.01)


@pytest.mark.parametrize("entry", ["post", "ensure", "wake", "scheduler"])
@pytest.mark.parametrize("name", AGENTS)
@pytest.mark.parametrize("delivery", ["forward", "wake", "scheduler"])
async def test_refusal_preserves_main_delivery(
    managed, monkeypatch, tmp_path, capsys, entry, name, delivery,
):
    app, sessions, pane = managed
    _record_panes(monkeypatch, tmp_path)
    main = await app.state.broker._ensure_session_callback(name)
    app.state.agents.set_working_status(name, "idle")
    before = pane(main)
    assert before and before.endswith(" 0") and main.state == SessionState.CONNECTED
    previous = commands(main)
    marker = f"main-only-{delivery}"
    async with _client(app) as client:
        receipt = Mock()
        result = await _try_label(app, client, name, entry, "notes", receipt)
        _assert_refused(result)
        assert sessions == [main] and commands(main) == previous
        receipt.accept.assert_not_called()
        _assert_action(capsys, name, "notes")
        if delivery == "scheduler":
            result = await app.state.scheduler._wake_callback(name, main.id, marker)
            assert isinstance(result, asyncio.Future)
        else:
            data = {"json": {"content": marker}} if delivery == "forward" else {
                "params": {"prompt": marker}
            }
            response = await client.post(f"/agents/{name}/{delivery}", **data)
            assert response.status_code == 200 and response.json()["sent"], response.text
        await _wait_for_input(main, tmp_path / "main.input", marker)
    assert app.state.broker._streaming[name] == {"main": main}
    assert pane(main) == before  # Includes target, pane id, PID and dead flag.
    assert b"private input" not in (tmp_path / "main.input").read_bytes()
    assert not (tmp_path / "notes.input").exists()
    assert "kill-session" not in commands(main)


@pytest.mark.parametrize("mode", ["b", "a"], ids=["failsafe", "rebuild"])
@pytest.mark.parametrize("name", AGENTS)
@pytest.mark.parametrize("entry", ["post", "ensure"])
async def test_refusal_precedes_debt_cleanup(managed, monkeypatch, capsys, mode, name, entry):
    app, sessions, pane = managed
    set_flags(monkeypatch, mode)
    main = await app.state.broker._ensure_session_callback(name)
    before, previous = pane(main), commands(main)
    debts = closure_value(app, "_candidate_cleanup_debts")
    debt = Mock(_session_name=main._session_name, disconnect=AsyncMock(),
                _quiesce_recovery_owner=AsyncMock())
    debts[name, "notes"] = debt
    async with _client(app) as client:
        result = await _try_label(app, client, name, entry, "notes")
    _assert_refused(result)
    debt._quiesce_recovery_owner.assert_not_awaited()
    debt.disconnect.assert_not_awaited()
    assert debts[name, "notes"] is debt and sessions == [main]
    assert before and pane(main) == before and commands(main) == previous
    assert app.state.broker._streaming[name] == {"main": main}
    _assert_action(capsys, name, "notes")


async def test_interrupted_debt_retirement_is_retried_without_killing(lifecycle_harness):
    h = lifecycle_harness
    broker = h.app.state.broker
    key = ("sample", "notes")
    debt = h.seed(("claude_sdk", "tmux"), label="notes")
    broker.unregister_streaming("sample", label="notes")
    main = h.seed(("claude_sdk", "tmux"))
    debts = closure_value(h.app, "_candidate_cleanup_debts")
    debts[key] = debt
    disconnect = debt.disconnect
    debt.disconnect = AsyncMock(side_effect=RuntimeError("cleanup interrupted"))
    result, = await asyncio.gather(
        broker._ensure_session_callback("sample", label="notes"), return_exceptions=True,
    )
    _assert_refused(result)
    debt.disconnect.assert_not_awaited()
    # Exercise legacy cleanup directly. A refused start cannot run it.
    settle = closure_value(h.app, "_settle_startup_debt")
    with pytest.raises(RuntimeError, match="cleanup interrupted"):
        await settle(*key)
    assert debts[key] is debt
    debt.disconnect.assert_awaited_once_with(kill_tmux=False)
    debt.disconnect = disconnect
    await settle(*key)
    assert key not in debts
    assert broker.get_streaming_session("sample") is main
    debt._tmux.kill_session.assert_not_awaited()


@pytest.mark.parametrize("label", ["", "notes\n\r\x1b[1m\u2028"])
@pytest.mark.parametrize("entry", ["post", "ensure", "wake", "scheduler", "mapping", "chat"])
async def test_raw_label_is_refused_and_escaped(lifecycle_harness, monkeypatch, capsys, label, entry):
    h = lifecycle_harness
    agents = h.app.state.agents
    agents.register("sample", transport="tmux")
    monkeypatch.setattr(TmuxSession, "send", AsyncMock(return_value=True))
    capsys.readouterr()
    if entry == "mapping":
        result = await h.client.put(
            "/agents/sample/channel-sessions/channel", params={"session_label": label},
        )
    else:
        result = await _try_label(h.app, h.client, "sample", entry, label, Mock())
    _assert_refused(result)
    assert not h.sessions and not agents.list_channel_sessions("sample")
    TmuxSession.send.assert_not_awaited()
    _assert_action(capsys, "sample", label)


async def test_rebuild_checks_effective_snapshot_before_cleanup(lifecycle_harness, capsys):
    h = lifecycle_harness
    old = h.seed(label="notes")
    launch = copy.copy(h.app.state.agents.get("sample"))
    launch.transport = "tmux"
    debts = closure_value(h.app, "_candidate_cleanup_debts")
    debts["sample", "notes"] = old
    replace = closure_value(h.app, "_replace_session_locked")
    result, = await asyncio.gather(
        replace("sample", "notes", old, reason="force_restart", launch_agent=launch),
        return_exceptions=True,
    )
    _assert_refused(result)
    assert debts["sample", "notes"] is old and old.state == SessionState.CONNECTED
    assert h.sessions == [old] and h.app.state.broker.get_streaming_session("sample", "notes") is old
    _assert_action(capsys, "sample", "notes")


async def test_unregister_escapes_control_characters(lifecycle_harness, capsys):
    h = lifecycle_harness
    label = "notes\n\r\x1b[1m\u2028"
    h.seed(label=label)
    capsys.readouterr()
    h.app.state.broker.unregister_streaming("sample", label)
    lines = capsys.readouterr().err.splitlines()
    assert len(lines) == 1
    line = lines[0]
    assert line.isascii() and line.isprintable() and "notes" in line


@pytest.mark.parametrize("mode", ["off", "a"])
@pytest.mark.parametrize("name", AGENTS)
@pytest.mark.parametrize("label,edited", [("notes", False), ("", False), ("notes", True)])
async def test_mapped_inbound_never_reaches_main(
    managed, monkeypatch, tmp_path, capsys, name, label, mode, edited,
):
    app, sessions, pane = managed
    set_flags(monkeypatch, mode)
    _record_panes(monkeypatch, tmp_path)
    broker, agents = app.state.broker, app.state.agents
    main = await broker._ensure_session_callback(name)
    before, previous = pane(main), commands(main)
    agents.set_channel_session(name, "channel", label)
    if edited:
        agents.register(name, transport="sdk")
        # Refuse before even attempting an SDK launch after a transport edit.
        monkeypatch.setattr(broker, "_ensure_session_callback", AsyncMock(return_value=None))
    monkeypatch.setattr(broker, "_send_message", AsyncMock())
    message = BrokerMessage("web", "channel", "test", "1", "private marker", name)
    capsys.readouterr()
    assert not await broker._route_streaming(name, message)
    _assert_action(capsys, name, label)
    if edited:
        broker._ensure_session_callback.assert_not_awaited()
    assert broker._get_streaming_session(name, "channel") is None
    assert sessions == [main] and broker._streaming[name] == {"main": main}
    assert before and pane(main) == before and commands(main) == previous
    assert await main.send("after-refusal")
    await _wait_for_input(main, tmp_path / "main.input", "after-refusal")
    assert b"private marker" not in (tmp_path / "main.input").read_bytes()


@pytest.mark.parametrize("mode", ["off", "a"])
@pytest.mark.parametrize("route", ["live", "replay", "ferry", "buzz"])
async def test_unsupported_channel_is_undelivered(lifecycle_harness, monkeypatch, capsys, mode, route):
    h = lifecycle_harness
    set_flags(monkeypatch, mode)
    broker, agents = h.app.state.broker, h.app.state.agents
    agents.register("sample", transport="tmux")
    agents.set_channel_session("sample", "channel", "notes")
    agents.approve_user("sample", "sender")
    platform = route if route in {"ferry", "buzz"} else "telegram"
    message = BrokerMessage(platform, "channel", "test", "sender", "private marker", "sample")
    monkeypatch.setattr(TmuxSession, "send", AsyncMock(return_value=True))
    capsys.readouterr()
    if route == "live":
        await broker.handle_inbound(message)
        broker._send_message.assert_awaited_once_with("sample", "telegram", "channel", NOTICE)
    elif route == "replay":
        held = agents.queue_pending_message(
            "sample", platform, "sender", "test", message.content, reply_chat_id="channel",
        )
        result, = await asyncio.gather(
            broker.handle_approval("sample", "sender"), return_exceptions=True,
        )
        assert isinstance(result, RuntimeError) and "handoff unavailable" in str(result)
        assert [row["id"] for row in agents.get_pending_messages("sample", "sender")] == [held]
    else:
        assert await broker.dispatch_pre_authorized("sample", message) is False
    if route != "live":
        broker._send_message.assert_not_awaited()
    assert not h.sessions and not broker._streaming.get("sample")
    TmuxSession.send.assert_not_awaited()
    _assert_action(capsys, "sample", "notes")


@pytest.mark.parametrize("runtime", ["codex_cli", "claude_sdk"])
@pytest.mark.parametrize("label", ["notes", ""])
def test_boot_restores_main_without_foreign_activity(tmp_path, monkeypatch, capsys, runtime, label):
    monkeypatch.setattr(api, "SHARED_MCP_ENABLED", False)
    app = api.create_api(db_path=str(tmp_path / "api.db"), default_working_dir=str(tmp_path))
    agents = app.state.agents
    for name in ("primary", "sample"):
        work = tmp_path / name
        work.mkdir()
        agents.register(name, transport="tmux", runtime=runtime, working_dir=str(work))
    agents.set_main_agent("primary")
    agents.set_streaming_session_id("sample", "main-id", label="main")
    agents.set_streaming_session_id("sample", "other-id", label=label)
    (tmp_path / "restart_manifest.json").write_text(json.dumps({
        "agents": {"sample": {
            "label": label, "activity_log": ["private marker"], "in_progress": "private task",
        }},
    }))
    observed = []
    keys = closure_value(app, "boot_mcp_keys")

    async def connect(session):
        if session.agent_name == "primary":
            session._state_machine._state = SessionState.CONNECTED
            return
        config = session._config
        observed.append((
            config.label, config.resume_handle, set(keys), config.wake_context,
            config.wake_context_builder("sample", commit=True),
        ))
        session._state_machine._state = SessionState.CONNECTED

    async def disconnect(session, **kwargs):
        session._state_machine._state = SessionState.DEAD

    for cls in (TmuxSession, CodexTmuxSession):
        monkeypatch.setattr(cls, "connect", connect)
        monkeypatch.setattr(cls, "disconnect", disconnect)
    with TestClient(app):
        assert len(observed) == 1
        actual, resume, gate, preview, committed = observed[0]
        assert (actual, resume) == ("main", "main-id")
        assert gate == {("sample", "main"), ("primary", "main")}
        assert set(app.state.broker._streaming["sample"]) == {"main"}
        assert "private marker" not in preview + committed
        assert "private task" not in preview + committed
        _assert_action(capsys, "sample", label, "restore_main")
