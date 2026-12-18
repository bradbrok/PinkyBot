"""Label isolation across transport edits, operator actions, Slack and reboot."""

import json
import os
import shlex
import time
from unittest.mock import AsyncMock, Mock
from urllib.parse import quote

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient

from pinky_daemon import api, tmux_session
from pinky_daemon.scheduler import ScheduleWakeReceipt
from pinky_daemon.tmux_session import TmuxSession, _TmuxControl
from pinky_daemon.transport_state import SessionState
from tests.recovery_test_support import lifecycle_harness as lifecycle_harness
from tests.recovery_test_support import set_flags
from tests.slack_mention_only_support import AGENT, CHANNEL, CHILD, ROOT, configure, message
from tests.slack_mention_only_support import gateway as gateway
from tests.test_tmux_cold_start_probe import EMPTY, MISSING, OTHER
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
from tests.test_tmux_startup_dispatch import commands
from tests.test_tmux_startup_dispatch import managed as managed
from tests.test_transcript_report_before_register import _launch, _path, _pending, _post, _session
from tests.test_transcript_report_before_register import rig as rig


async def _switch_to_sdk(client, state, name):
    response = await client.put(f"/agents/{name}", json={"transport": "sdk"})
    assert response.status_code == 200 and state.agents.get(name).transport == "sdk"


@pytest.mark.parametrize("mode", ["off", "b"])
@pytest.mark.parametrize("name", AGENTS)
@pytest.mark.parametrize("entry,label", [
    ("wake", "notes"), ("scheduler", "notes"), ("chat", ""),
])
async def test_edit_does_not_redirect_to_tmux(
    managed, monkeypatch, tmp_path, capsys, mode, name, entry, label,
):
    app, sessions, pane = managed
    set_flags(monkeypatch, mode)
    _record_panes(monkeypatch, tmp_path)
    main = await app.state.broker._ensure_session_callback(name)
    app.state.agents.set_working_status(name, "idle")
    before, previous = pane(main), commands(main)
    assert before and main.state == SessionState.CONNECTED
    async with _client(app) as client:
        await _switch_to_sdk(client, app.state, name)
        assert app.state.broker.get_streaming_session(name) is main
        capsys.readouterr()
        result = await _try_label(app, client, name, entry, label)
        path = tmp_path / "main.input"
        if getattr(result, "status_code", None) != 409:
            # On a regression, let both the paste and its bookkeeping finish before teardown.
            await _wait_for_input(main, path, "private input")
        assert not path.exists() or b"private input" not in path.read_bytes()
        _assert_refused(result)
        _assert_action(capsys, name, label)
        assert commands(main) == previous and pane(main) == before and sessions == [main]


@pytest.mark.parametrize("mode", ["off", "b"])
@pytest.mark.parametrize("runtime", ["claude_sdk", "codex_cli"])
async def test_edit_cannot_commit_scheduler_receipt(
    lifecycle_harness, monkeypatch, capsys, runtime, mode,
):
    h = lifecycle_harness
    set_flags(monkeypatch, mode)
    main = h.seed((runtime, "tmux"))
    await _switch_to_sdk(h.client, h.app.state, "sample")
    agents = h.app.state.agents
    schedule = agents.add_schedule("sample", "*/5 * * * *", name="test", prompt="private")
    fired = time.time()
    claimed, pending = agents.claim_schedule_fire(
        schedule.id, timestamp=fired, expected_last_run=schedule.last_run, agent_name="sample",
        schedule_name=schedule.name, prompt=schedule.prompt,
    )
    assert claimed
    receipt = ScheduleWakeReceipt(agents, schedule.id, fired)
    sent = []

    async def accept(prompt, *, on_accept):
        sent.append(prompt)
        return on_accept()

    monkeypatch.setattr(main, "send_scheduler_prompt", accept)
    capsys.readouterr()
    result = await _try_label(h.app, h.client, "sample", "scheduler", "notes", receipt)
    assert not agents.get_schedule_wake_by_fire(schedule.id, fired).accepted_at
    assert [row.id for row in agents.list_pending_schedule_wakes("sample")] == [pending.id]
    assert agents.get_schedule(schedule.id).last_delivered == 0 and not sent
    _assert_refused(result)
    _assert_action(capsys, "sample", "notes")


@pytest.mark.parametrize("name", AGENTS)
@pytest.mark.parametrize("label", ["notes", " main"])
@pytest.mark.parametrize("edited", [False, True])
async def test_effort_cannot_touch_main(managed, monkeypatch, tmp_path, capsys, name, label, edited):
    app, _, pane = managed
    _record_panes(monkeypatch, tmp_path)
    main = await app.state.broker._ensure_session_callback(name)
    app.state.agents.set_working_status(name, "idle")
    before, previous = pane(main), commands(main)
    override = main._effort_override
    launch_effort = getattr(main, "_reasoning_effort", None)
    async with _client(app) as client:
        if edited:
            await _switch_to_sdk(client, app.state, name)
        capsys.readouterr()
        result = await client.post(
            f"/agents/{name}/sessions/{quote(label)}/effort", json={"effort": "high"},
        )
    _assert_refused(result)
    _assert_action(capsys, name, label)
    assert before and pane(main) == before and commands(main) == previous
    assert main._effort_override == override
    assert getattr(main, "_reasoning_effort", None) == launch_effort
    path = tmp_path / "main.input"
    assert not path.exists() or b"/effort" not in path.read_bytes()


@pytest.mark.parametrize("endpoint", ["effort", "streaming/status", "session-meta"])
@pytest.mark.parametrize("label", ["notes", " main", ""])
@pytest.mark.parametrize("edited", [False, True])
async def test_no_main_read_alias(lifecycle_harness, capsys, endpoint, label, edited):
    h = lifecycle_harness
    h.seed(("claude_sdk", "tmux"))
    if edited:
        await _switch_to_sdk(h.client, h.app.state, "sample")
    path = f"/agents/sample/{endpoint}"
    assert (await h.client.get(path, params={"label": "main"})).status_code == 200
    capsys.readouterr()
    _assert_refused(await h.client.get(path, params={"label": label}))
    _assert_action(capsys, "sample", label)


@pytest.mark.parametrize("entry", ["chat", "wake", "ensure", "post", "mapping", "broker"])
async def test_retained_non_main_tmux_also_blocks_aliases(
    lifecycle_harness, monkeypatch, capsys, entry,
):
    h = lifecycle_harness
    set_flags(monkeypatch, "off")
    retained = h.seed(("codex_cli", "tmux"), label="old")
    retained._state_machine._state = SessionState.IDLE_SLEEPING
    main = h.seed()
    state = h.app.state
    assert state.agents.get("sample").transport == "sdk"
    monkeypatch.setattr(main, "send", AsyncMock(return_value=True))
    label = "" if entry == "wake" else "notes"
    capsys.readouterr()
    if entry == "broker":
        state.agents.set_channel_session("sample", "channel", label)
        assert state.broker.streaming_route_error("sample", "channel") == NOTICE
        assert state.broker._get_streaming_session("sample", label=label) is None
    elif entry == "mapping":
        _assert_refused(await h.client.put(
            "/agents/sample/channel-sessions/channel", params={"session_label": label},
        ))
        assert not state.agents.list_channel_sessions("sample")
    else:
        _assert_refused(await _try_label(h.app, h.client, "sample", entry, label))
    main.send.assert_not_awaited()
    assert h.sessions == [retained, main]
    _assert_action(capsys, "sample", label)


def _slack_route(g):
    g.agents.register(AGENT, transport="tmux")
    g.agents.approve_user(AGENT, CHANNEL, approved_by="fixture")
    g.agents.set_channel_session(AGENT, CHANNEL, "notes")


@pytest.mark.parametrize("case", ["ordinary", "tagged", "reply"])
async def test_slack_refusal_destination(gateway, capsys, case):
    g = gateway
    _slack_route(g)
    inbound = message(metadata={"mentions_self": True})
    if case != "ordinary":
        configure(g)
    if case == "reply":
        assert g.broker.mention_only_admit(AGENT, "slack", CHANNEL, ROOT, ROOT, True)
        inbound = message(message_id=CHILD, reply_to=ROOT, metadata={"thread_ts": ROOT})
    capsys.readouterr()
    await g.broker.handle_inbound(inbound)
    _assert_action(capsys, AGENT, "notes")
    g.adapter.send_message.assert_called_once()
    call = g.adapter.send_message.call_args
    assert call.args == (CHANNEL, NOTICE)
    assert call.kwargs["thread_ts"] == (None if case == "ordinary" else ROOT)
    assert len(g.app.state.activity.list(agent_name=AGENT, event_type="message_sent")) == 1


@pytest.mark.parametrize("result", [{"sent": False}, None, {"sent": 1}])
async def test_slack_failed_refusal_is_not_a_send(gateway, monkeypatch, capsys, result):
    g = gateway
    _slack_route(g)
    configure(g)
    send = AsyncMock(return_value=result)
    monkeypatch.setattr(g.broker, "_send_callback", send)
    capsys.readouterr()
    await g.broker.handle_inbound(message(metadata={"mentions_self": True}))
    send.assert_awaited_once()
    assert not g.app.state.activity.list(agent_name=AGENT, event_type="message_sent")
    lines = capsys.readouterr().err.splitlines()
    assert sum("Slack routing notice failed" in line and AGENT in line for line in lines) == 1
    assert sum(line.startswith("tmux label: ") for line in lines) == 1


@pytest.mark.parametrize("runtime", ["claude_sdk", "codex_cli"])
@pytest.mark.parametrize("label,replay", [("notes", False), ("notes", True), ("main", False)])
def test_boot_dispatch_after_label_migration(tmp_path, monkeypatch, capsys, runtime, label, replay):
    """The stored tmux handle names a pane. It cannot select the correct transcript."""
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / ".claude"))
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "codex"))
    monkeypatch.setenv("PINKY_MCP_READINESS_CAP_SEC", "0")
    monkeypatch.setattr(api, "SHARED_MCP_ENABLED", False)
    monkeypatch.setattr(tmux_session, "_seed_claude_trust_file", lambda *_: False)
    app = api.create_api(db_path=str(tmp_path / "api.db"), default_working_dir=str(tmp_path))
    agents = app.state.agents
    work = tmp_path / "sample"
    work.mkdir()
    agents.register("sample", transport="tmux", runtime=runtime, working_dir=str(work))
    agents.set_main_agent("sample")
    codex = runtime == "codex_cli"
    target = "pinky-codex-sample" if codex else "pinky-sample"
    for key in ("main", "notes"):
        agents.set_streaming_session_id("sample", target, label=key)
    (tmp_path / "restart_manifest.json").write_text(json.dumps({
        "agents": {"sample": {"label": label, "activity_log": ["prior activity"]}},
    }))

    initialize = TmuxSession.__init__

    def seed_transcripts(session, *args, **kwargs):
        initialize(session, *args, **kwargs)
        session._skip_wake_prompt_for_tests = True
        session._prepare_tmux_spawn = Mock()
        session._build_repl_env = Mock(return_value={})
        session._start_tailer = AsyncMock()
        root = session._project_dir()
        assert root.resolve().is_relative_to(tmp_path.resolve())
        root.mkdir(parents=True, exist_ok=True)
        for key in ("main", "notes"):
            path = root / (("rollout-" if codex else "") + key + ".jsonl")
            path.write_text(json.dumps({
                "type": "session_meta", "payload": {"id": key, "cwd": str(work)},
            }) + "\n")
            stamp = 1700000000 + (key == label)
            os.utime(path, (stamp, stamp))
        assert label in session._discover_transcript_path().name

    def dispatch(*, before_dispatch, **kwargs):
        before_dispatch()
        return EMPTY

    socket = tmp_path / "socket"
    socket.touch()
    ctrl = _TmuxControl(target, socket_path=str(socket))
    ctrl._run = AsyncMock(side_effect=[MISSING, OTHER, EMPTY])
    ctrl.new_session = AsyncMock(side_effect=dispatch)
    ctrl.kill_session = AsyncMock(return_value=EMPTY)
    monkeypatch.setattr(tmux_session, "production_tmux_control", lambda *a, **kw: ctrl)
    monkeypatch.setattr(TmuxSession, "__init__", seed_transcripts)
    replayed = []
    if replay:
        # Without an attached listener the approved backlog can cold-start
        # main before the regular per-agent startup loop.
        async def reconcile():
            if not replayed:
                replayed.append(await app.state.broker._ensure_session_callback("sample"))
            return 0

        monkeypatch.setattr(app.state.broker, "reconcile_approved_pending_messages", reconcile)
    capsys.readouterr()
    with TestClient(app):
        session = app.state.broker.get_streaming_session("sample")
        if replay:
            assert replayed == [session]
        assert session and session.state == SessionState.CONNECTED
        ctrl.new_session.assert_awaited_once()
        command = shlex.split(ctrl.new_session.await_args.kwargs["command"])
        if command[-3:-1] == ["/bin/sh", "-c"]:
            command = shlex.split(command[-1])
        assert session._config.label == "main" and session._config.resume_handle == target
        assert ("prior activity" in session._config.wake_context) == (label == "main")
        assert ("--continue" in command) == (not codex and label == "main")
        assert ("resume" in command) == ("--last" in command) == (codex and label == "main")
        logs = capsys.readouterr().err.splitlines()
        migrations = [line for line in logs if "fresh start after label migration" in line]
        assert len(migrations) == (label != "main")
        if migrations:
            assert "sample" in migrations[0]


@pytest.mark.parametrize("entry", ["keys", "stream", "rename", "delete"])
async def test_operator_cannot_target_retained_tmux_label(
    lifecycle_harness, monkeypatch, capsys, entry,
):
    h = lifecycle_harness
    retained = h.seed(("claude_sdk", "tmux"), label="notes")
    await _switch_to_sdk(h.client, h.app.state, "sample")
    sender = AsyncMock(return_value=True)
    monkeypatch.setattr(retained, "send_pane_keys", sender)
    capsys.readouterr()
    path = "/agents/sample/streaming-sessions/notes"
    if entry == "keys":
        result = await h.client.post(
            "/agents/sample/tmux/pane/keys", json={"label": "notes", "text": "private"},
        )
    elif entry == "stream":
        # Check the response before consuming an unbounded stream or resizing the pane.
        endpoint = next(r.endpoint for r in h.app.routes if r.path.endswith("/tmux/pane/stream"))
        try:
            result = await endpoint("sample", label="notes", cols=99, rows=42)
        except HTTPException as exc:
            result = exc
    elif entry == "rename":
        result = await h.client.patch(path, json={"label": "renamed"})
    else:
        result = await h.client.delete(path)
    _assert_refused(result)
    sender.assert_not_awaited()
    assert h.app.state.broker.get_streaming_session("sample", "notes") is retained
    assert retained.state == SessionState.CONNECTED
    _assert_action(capsys, "sample", "notes")


async def test_slack_refusals_in_one_thread_deduped_once(gateway, monkeypatch, capsys):
    g = gateway
    _slack_route(g)
    configure(g)
    route = AsyncMock()
    monkeypatch.setattr(g.broker, "_route_streaming", route)
    capsys.readouterr()
    await g.broker.handle_inbound(message(metadata={"mentions_self": True}))
    await g.broker.handle_inbound(message(
        message_id=CHILD, reply_to=ROOT, metadata={"thread_ts": ROOT},
    ))
    route.assert_not_awaited()
    g.adapter.send_message.assert_called_once()
    assert g.adapter.send_message.call_args.kwargs["thread_ts"] == ROOT
    assert g.broker.stats["deduped"] == 1
    assert len(g.app.state.activity.list(agent_name=AGENT, event_type="message_sent")) == 1
    lines = capsys.readouterr().err.splitlines()
    assert sum(line.startswith("tmux label: ") for line in lines) == 2
    assert sum("Slack routing notice deduped" in line for line in lines) == 1
    assert not any("Slack routing notice failed" in line for line in lines)


async def test_sdk_without_tmux_keeps_label_fallback(lifecycle_harness, monkeypatch, capsys):
    h = lifecycle_harness
    set_flags(monkeypatch, "off")
    main = h.seed()
    monkeypatch.setattr(main, "send", AsyncMock(return_value=True))
    capsys.readouterr()
    response = await h.client.post("/agents/sample/sessions/notes/effort", json={"effort": "high"})
    assert response.status_code == 200 and main._effort_override == "high"
    assert (await h.client.get("/agents/sample/effort?label=notes")).json()["effective"] == "high"
    assert (await _try_label(h.app, h.client, "sample", "wake", "notes")).status_code == 200
    main.send.assert_awaited_once()
    assert "tmux label: " not in capsys.readouterr().err


async def test_exact_transcript_report_never_binds_to_main(rig, monkeypatch):
    main = _session(rig, monkeypatch)

    def report():
        path = _path(rig, filename="notes.jsonl")
        assert _post(rig, path, label="notes").json()["held"] is True

    await _launch(rig, monkeypatch, main, report)
    main.bind.assert_not_called()
    assert list(_pending(rig)) == [("worker", "notes")]
    assert rig.broker.get_streaming_session("worker", "notes") is None
