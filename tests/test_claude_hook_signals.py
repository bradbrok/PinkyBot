"""What the managed Claude Code hooks report: window, model, interrupts, failures.

Row and payload shapes below were recorded from Claude Code 2.1.354.
"""

from __future__ import annotations

import io
import json
import subprocess
import urllib.request
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi.testclient import TestClient

from pinky_daemon import agent_registry, tmux_session
from pinky_daemon.agent_registry import AgentRegistry, _tmux_wake_hook_source
from pinky_daemon.codex_tmux_session import CodexTmuxSession
from pinky_daemon.streaming_session import StreamingSessionConfig
from pinky_daemon.tmux_session import TmuxSession, _InflightMeta, _QueuedTurn, _TmuxControl
from pinky_daemon.tmux_transcript import TmuxTranscriptTailer
from pinky_daemon.transport_state import SessionState

MODEL_1M = "claude-opus-4-8"
MODEL_200K = "claude-haiku-4-5"


# ── Hook script ───────────────────────────────────────────────


def run_wake_hook(monkeypatch, payload) -> dict:
    sent = {}
    monkeypatch.setenv("PINKY_AGENT_KEY", "test-key")
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(payload)))
    monkeypatch.setattr(
        urllib.request, "urlopen", lambda req, timeout=0: sent.update(json.loads(req.data)),
    )
    exec(compile(_tmux_wake_hook_source("sample"), "<hook>", "exec"), {"__name__": "__main__"})
    return sent


BASE_BODY = {"event": "stop_hook_summary", "session_id": "s1", "agent_id": "", "agent_type": ""}


def test_stop_hook_forwards_only_model_and_window(monkeypatch):
    body = run_wake_hook(monkeypatch, {
        "session_id": "s1", "hook_event_name": "Stop", "prompt_id": "p1",
        "model": MODEL_200K, "context_window": {"context_window_size": 200000, "other": 1},
        "last_assistant_message": "private reply", "transcript_path": "/private.jsonl",
    })
    assert body == {**BASE_BODY, "model": MODEL_200K, "context_window_size": 200000}


@pytest.mark.parametrize("extra", [{}, {"context_window": None}, {"context_window": "big"}])
def test_stop_hook_body_is_unchanged_without_the_fields(monkeypatch, extra):
    assert run_wake_hook(monkeypatch, {"session_id": "s1", **extra}) == BASE_BODY


def test_interrupt_is_sent_as_its_own_event(monkeypatch):
    body = run_wake_hook(monkeypatch, {
        "session_id": "s1", "prompt_id": "p1", "hook_event_name": "Interrupt",
        "source": "user", "reason": "stop", "via": "terminal",
    })
    assert body == {**BASE_BODY, "event": "interrupt", "prompt_id": "p1"}


# ── settings.json ─────────────────────────────────────────────


def managed(settings, event, script):
    return [hook for bucket in settings["hooks"].get(event, [])
            for hook in bucket["hooks"] if script in hook["command"]]


def test_only_the_policy_hook_blocks_on_failure(tmp_path):
    AgentRegistry._setup_hooks(tmp_path, "sample")
    settings = json.loads((tmp_path / ".claude/settings.json").read_text())
    blocking = [hook["command"] for buckets in settings["hooks"].values()
                for bucket in buckets for hook in bucket["hooks"] if "onFailure" in hook]
    assert len(blocking) == 1 and "hook_tool_policy.py" in blocking[0]
    assert managed(settings, "PreToolUse", "hook_tool_policy.py")[0]["onFailure"] == "block"


def test_existing_settings_gain_on_failure_once(tmp_path):
    AgentRegistry._setup_hooks(tmp_path, "sample")
    path = tmp_path / ".claude/settings.json"
    settings = json.loads(path.read_text())
    managed(settings, "PreToolUse", "hook_tool_policy.py")[0].pop("onFailure", None)
    user = {"matcher": "Bash", "hooks": [
        {"type": "command", "command": "my-guard", "onFailure": "continue"}]}
    settings["hooks"]["PreToolUse"].append(user)
    path.write_text(json.dumps(settings))

    AgentRegistry._setup_hooks(tmp_path, "sample")
    first = path.read_bytes()
    settings = json.loads(first)
    assert managed(settings, "PreToolUse", "hook_tool_policy.py")[0]["onFailure"] == "block"
    assert user in settings["hooks"]["PreToolUse"]
    AgentRegistry._setup_hooks(tmp_path, "sample")
    assert path.read_bytes() == first


@pytest.fixture
def registry(tmp_path):
    registry = AgentRegistry(db_path=str(tmp_path / "agents.db"))
    registry.register("sample", working_dir=str(tmp_path / "sample"))
    yield registry
    registry.close()


def cli(monkeypatch, version):
    def run(argv, **_kwargs):
        assert argv == ["claude", "--version"]
        if isinstance(version, Exception):
            raise version
        return subprocess.CompletedProcess(argv, 0, stdout=version, stderr="")
    monkeypatch.setattr(agent_registry.subprocess, "run", run)


def interrupt_hooks(tmp_path):
    settings = json.loads((tmp_path / "sample/.claude/settings.json").read_text())
    return settings["hooks"].get("Interrupt")


def test_interrupt_hook_follows_the_cli_version(tmp_path, monkeypatch, registry):
    """Before 2.1.335 an unknown event name stops each interactive start at a dialog."""
    cli(monkeypatch, "2.1.334 (Claude Code)\n")
    registry.ensure_workspace_hooks("sample", interrupt_hook=True)
    assert interrupt_hooks(tmp_path) is None

    cli(monkeypatch, "2.1.335 (Claude Code)\n")
    registry.ensure_workspace_hooks("sample", interrupt_hook=True)
    [bucket] = interrupt_hooks(tmp_path)
    [hook] = bucket["hooks"]
    assert "hook_tmux_wake.py" in hook["command"]
    path = tmp_path / "sample/.claude/settings.json"
    first = path.read_bytes()
    registry.ensure_workspace_hooks("sample", interrupt_hook=True)
    assert path.read_bytes() == first

    cli(monkeypatch, "2.1.334 (Claude Code)\n")
    registry.ensure_workspace_hooks("sample", interrupt_hook=True)
    assert "Interrupt" not in json.loads(path.read_text())["hooks"]


@pytest.mark.parametrize("version", ["", "unknown", FileNotFoundError(),
                                     subprocess.TimeoutExpired("claude", 5)])
def test_unknown_cli_version_gets_no_interrupt_hook(tmp_path, monkeypatch, registry, version):
    cli(monkeypatch, version)
    registry.ensure_workspace_hooks("sample", interrupt_hook=True)
    assert interrupt_hooks(tmp_path) is None


def test_removing_the_interrupt_hook_keeps_user_entries(tmp_path, monkeypatch, registry):
    cli(monkeypatch, "2.1.354 (Claude Code)")
    registry.ensure_workspace_hooks("sample", interrupt_hook=True)
    path = tmp_path / "sample/.claude/settings.json"
    settings = json.loads(path.read_text())
    user = {"matcher": "user", "hooks": [{"type": "command", "command": "log-it"}]}
    settings["hooks"]["Interrupt"].append(user)
    path.write_text(json.dumps(settings))
    registry.ensure_workspace_hooks("sample")
    assert interrupt_hooks(tmp_path) == [user]


@pytest.mark.parametrize("change", [{"runtime": "codex_cli"}, {"isolation_mode": "container"}])
def test_interrupt_hook_is_for_host_claude_agents(tmp_path, monkeypatch, registry, change):
    cli(monkeypatch, "2.1.354 (Claude Code)")
    registry.update("sample", **change)
    registry.ensure_workspace_hooks("sample", interrupt_hook=True)
    assert interrupt_hooks(tmp_path) is None


def test_new_settings_file_can_include_the_interrupt_hook(tmp_path, monkeypatch, registry):
    cli(monkeypatch, "2.1.354 (Claude Code)")
    (tmp_path / "sample/.claude/settings.json").unlink()
    registry.ensure_workspace_hooks("sample", interrupt_hook=True)
    assert len(interrupt_hooks(tmp_path)) == 1


# ── Session: reported window ──────────────────────────────────


def make_session(model=MODEL_200K, cls=TmuxSession, **config):
    tmux = MagicMock(spec=_TmuxControl)
    tmux.session_name = "pinky-test"
    session = cls(
        StreamingSessionConfig(agent_name="sample", working_dir="/tmp/hook-signals",
                               model=model, **config),
        tmux_control=tmux,
    )
    session._emit_stream_event = AsyncMock()
    return session


def report(session, *, model="", window=None, session_id="s1"):
    session.record_harness_report(session_id=session_id, model=model, window=window)


@pytest.mark.parametrize("model,window", [(MODEL_1M, 200_000), (MODEL_200K, 1_000_000)])
def test_reported_window_wins_in_both_directions(model, window):
    session = make_session(model)
    assert session._raw_max_tokens_for_model() != window
    report(session, model=model, window=window)
    assert session._raw_max_tokens_for_model() == window
    info = session.get_context_info()
    assert info["raw_max_tokens"] == window
    assert info["reported_context_window"] == window
    assert info["reported_model"] == model


@pytest.mark.parametrize("window", [None, 0, -5, "", "big", True, 1.5, [], 10**12])
def test_bad_window_is_never_trusted(window):
    session = make_session(MODEL_1M)
    report(session, model=MODEL_1M, window=window)
    assert session._raw_max_tokens_for_model() == 1_000_000


def test_model_change_drops_the_reported_window():
    session = make_session(MODEL_1M)
    report(session, model=MODEL_1M, window=200_000)
    session._config.model = MODEL_200K
    report_free = session.get_context_info()
    assert (report_free["reported_model"], report_free["reported_context_window"]) == ("", 0)
    session._config.model = "claude-sonnet-4-5"
    assert session._raw_max_tokens_for_model() == 200_000


@pytest.mark.asyncio
async def test_new_pane_drops_the_reported_window(tmp_path, monkeypatch):
    session = make_session(MODEL_1M)
    session._tailer = MagicMock(start=AsyncMock(), stop=AsyncMock())
    report(session, model=MODEL_1M, window=200_000)
    await session._start_tailer()
    await session._stop_tailer()
    assert session._raw_max_tokens_for_model() == 1_000_000


def test_another_conversation_cannot_set_the_window():
    session = make_session(MODEL_1M)
    session._bound_transcript_session_id = "s1"
    report(session, model=MODEL_1M, window=200_000, session_id="other")
    assert session._raw_max_tokens_for_model() == 1_000_000
    report(session, model=MODEL_1M, window=200_000)
    assert session._raw_max_tokens_for_model() == 200_000


@pytest.mark.parametrize("config", [{"provider_url": "http://localhost:1"}, {"provider_key": "k"}])
def test_custom_provider_keeps_the_model_name_window(config):
    session = make_session(MODEL_1M, **config)
    report(session, model=MODEL_1M, window=200_000)
    assert session._raw_max_tokens_for_model() == 1_000_000


def test_codex_ignores_claude_reports():
    session = make_session("gpt-5.6-luna", cls=CodexTmuxSession)
    report(session, model=MODEL_1M, window=1_000_000)
    assert session._raw_max_tokens_for_model() == 272_000
    assert session.get_context_info()["reported_model"] == ""


@pytest.mark.parametrize("configured,reported,logged", [
    (MODEL_1M, "claude-opus-4-5", True),
    ("claude-opus-4-5", "claude-opus-4", True),
    ("claude-opus-4", "claude-opus-4-5", True),
    (MODEL_1M, MODEL_1M + "[1m]", False),
    (MODEL_200K, MODEL_200K + "-20251001", False),
    ("opus", MODEL_1M, False),
    ("sonnet", MODEL_1M, True),
    ("", MODEL_1M, False),
])
def test_model_mismatch_is_logged_once(monkeypatch, configured, reported, logged):
    lines = []
    monkeypatch.setattr(tmux_session, "_log", lines.append)
    session = make_session(configured)
    for _ in range(3):
        report(session, model=reported, window=200_000)
    assert len([line for line in lines if "differs from configured" in line]) == int(logged)


# ── Session: interrupted turns ────────────────────────────────


def user_row(text, prompt_id, **extra):
    return {"type": "user", "isSidechain": False, "promptId": prompt_id,
            "message": {"role": "user", "content": text}, **extra}


def assistant_row(text):
    return {"type": "assistant", "isSidechain": False,
            "message": {"role": "assistant", "content": [{"type": "text", "text": text}],
                        "usage": {"input_tokens": 10, "output_tokens": 5}}}


def interrupt_row(prompt_id, suffix=""):
    return user_row([{"type": "text", "text": f"[Request interrupted by user{suffix}]"}],
                    prompt_id, rowSource="harness")


STOP_ROW = {"type": "system", "subtype": "stop_hook_summary"}


class Pane:
    """A session with a real tailer over a scripted transcript."""

    def __init__(self, tmp_path, *prompts, **config):
        self.path = tmp_path / "session.jsonl"
        self.path.write_text("")
        self.session = make_session(**config)
        self.session._state_machine._state = SessionState.CONNECTED
        self.replies = []
        self.session._response_callback = self.replies.append
        self.session._tailer = TmuxTranscriptTailer(
            transcript_path=self.path, on_turn_complete=self.session._handle_turn_complete,
            agent_name="sample",
        )
        self.session._apply_interrupt_policy()
        for prompt in prompts:
            self.session._inflight_metas.append(_InflightMeta(
                meta={"platform": "test", "chat_id": prompt}, completion_event=None,
                internal=False, dispatched_at=1.0, turn=_QueuedTurn(prompt=prompt),
            ))
        self.session._head_started_at = 1.0

    async def write(self, *rows):
        with self.path.open("a") as stream:
            stream.writelines(json.dumps(row) + "\n" for row in rows)
        await self.session._tailer.read_once()

    @property
    def waiting(self):
        return [entry.meta["chat_id"] for entry in self.session._inflight_metas]


@pytest.mark.asyncio
@pytest.mark.parametrize("suffix", ["", " for tool use"])
async def test_interrupted_turn_ends_without_a_reply_or_a_count(tmp_path, suffix):
    pane = Pane(tmp_path, "first")
    pane.session._inflight_tool_calls["tool-1"] = 1.0
    await pane.write(user_row("go", "p1"), assistant_row("partial"), interrupt_row("p1", suffix))
    assert pane.waiting == []
    assert pane.replies == []
    assert pane.session._inflight_tool_calls == {}
    assert pane.session.usage.total_turns == 0
    assert pane.session._has_completed_turn is False
    assert pane.session._emit_stream_event.await_args.args[0]["stop_reason"] == "interrupted"


@pytest.mark.asyncio
async def test_queued_prompt_after_an_interrupt_gets_only_its_own_reply(tmp_path):
    pane = Pane(tmp_path, "first", "second")
    await pane.write(
        user_row("go", "p1"), assistant_row("partial"), interrupt_row("p1"),
        user_row("next", "p2"), assistant_row("ok"), STOP_ROW,
    )
    assert [(reply.chat_id, reply.text) for reply in pane.replies] == [("second", "ok")]
    assert pane.waiting == []
    assert pane.session.usage.total_turns == 1


@pytest.mark.asyncio
async def test_interrupt_before_the_first_token_with_a_queued_prompt(tmp_path):
    pane = Pane(tmp_path, "first", "second")
    await pane.write(user_row("go", "p1"), interrupt_row("p1"), user_row("next", "p2"),
                     assistant_row("ok"), STOP_ROW)
    assert [reply.chat_id for reply in pane.replies] == ["second"]


@pytest.mark.asyncio
async def test_quoted_marker_and_subagent_rows_do_not_end_the_turn(tmp_path):
    pane = Pane(tmp_path, "first")
    await pane.write(
        user_row("[Request interrupted by user]", "p1", origin={"kind": "human"}),
        assistant_row("answer"),
        {**interrupt_row("p1"), "isSidechain": True},
        STOP_ROW,
    )
    assert [reply.text for reply in pane.replies] == ["answer"]


@pytest.fixture
def no_grace(monkeypatch):
    monkeypatch.setattr(tmux_session, "_INTERRUPT_ROW_GRACE_SEC", 0)


@pytest.mark.asyncio
async def test_hook_settles_a_turn_that_left_no_interrupt_row(tmp_path, no_grace):
    """Esc before the first token with nothing queued writes no row at all."""
    pane = Pane(tmp_path, "first")
    await pane.write(user_row("go", "p1"))
    await pane.session.handle_interrupt(session_id="s1", prompt_id="p1")
    assert pane.waiting == []
    assert pane.replies == []
    await pane.session.handle_interrupt(session_id="s1", prompt_id="p1")  # repeat is harmless


@pytest.mark.asyncio
@pytest.mark.parametrize("bound,prompt_id", [("s1", "p1"), ("s1", ""), ("other", "p2")])
async def test_hook_leaves_every_other_turn_alone(tmp_path, no_grace, bound, prompt_id):
    pane = Pane(tmp_path, "first", "second")
    pane.session._bound_transcript_session_id = bound
    await pane.write(user_row("go", "p1"), assistant_row("partial"), interrupt_row("p1"),
                     user_row("next", "p2"))
    await pane.session.handle_interrupt(session_id="s1", prompt_id=prompt_id)
    assert pane.waiting == ["second"]


@pytest.mark.asyncio
async def test_custom_provider_turns_are_not_closed_by_the_row(tmp_path):
    pane = Pane(tmp_path, "first", provider_url="http://localhost:1")
    await pane.write(user_row("go", "p1"), assistant_row("partial"), interrupt_row("p1"))
    assert pane.waiting == ["first"]


# ── Endpoint ──────────────────────────────────────────────────


@pytest.fixture
def api(tmp_path):
    from pinky_daemon.api import create_api

    app = create_api(max_sessions=10, default_working_dir="/tmp", db_path=str(tmp_path / "t.db"))
    client = TestClient(app)
    assert client.post("/agents", json={"name": "sample", "model": "sonnet"}).status_code == 200
    session = MagicMock(handle_interrupt=AsyncMock())
    app.state.broker._streaming["sample"] = {"main": session}
    app.state.auth_tracker.record_success = MagicMock()
    client.session, client.auth_ok = session, app.state.auth_tracker.record_success
    yield client
    app.state.broker._streaming.clear()


def wake(client, **body):
    response = client.post("/agents/sample/transport/wake", json=body)
    assert response.status_code == 200
    return response.json()


def test_stop_report_reaches_the_session_before_the_wake(api):
    wake(api, event="stop_hook_summary", session_id="s1", model=MODEL_1M,
         context_window_size=200_000)
    assert [call[0] for call in api.session.method_calls] == [
        "record_harness_report", "notify_tail"]
    api.session.record_harness_report.assert_called_once_with(
        session_id="s1", model=MODEL_1M, window=200_000)


@pytest.mark.parametrize("fields", [
    {}, {"model": None, "context_window_size": "junk"}, {"model": 5, "context_window_size": [1]}])
def test_malformed_report_never_loses_the_wake(api, fields):
    wake(api, event="stop_hook_summary", **fields)
    api.session.notify_tail.assert_called_once_with()


def test_subagent_report_is_ignored(api):
    wake(api, event="stop_hook_summary", agent_id="child", model=MODEL_200K,
         context_window_size=200_000)
    api.session.record_harness_report.assert_not_called()


def test_interrupt_marks_idle_and_settles_without_auth_credit(api):
    api.post("/agents/sample/status", json={"status": "working"})
    wake(api, event="interrupt", session_id="s1", prompt_id="p1")
    assert api.get("/agents/sample/status").json()["status"] == "idle"
    api.session.notify_tail.assert_called_once_with()
    api.session.handle_interrupt.assert_awaited_once_with(session_id="s1", prompt_id="p1")
    api.auth_ok.assert_not_called()


def test_subagent_interrupt_is_ignored(api):
    api.post("/agents/sample/status", json={"status": "working"})
    wake(api, event="interrupt", agent_id="child", prompt_id="p1")
    assert api.get("/agents/sample/status").json()["status"] == "working"
    api.session.handle_interrupt.assert_not_awaited()


# ── context_status ────────────────────────────────────────────


def test_status_endpoint_carries_the_reported_values(api):
    session = make_session(MODEL_1M)
    session._state_machine._state = SessionState.CONNECTED
    report(session, model=MODEL_1M, window=200_000)
    api.app.state.broker._streaming["sample"] = {"main": session}
    context = api.get("/agents/sample/streaming/status").json()["context"]
    assert context["reported_model"] == MODEL_1M
    assert context["reported_context_window"] == 200_000


@pytest.mark.parametrize("reported", [
    {"reported_model": MODEL_1M, "reported_context_window": 200_000}, {}])
def test_context_status_shows_both_reported_values(reported):
    from pinky_self.server import create_server
    from tests.test_pinky_self_tools import _mock_api, _tools

    status = {"context": {"percentage": 1.0, "total_tokens": 1, "max_tokens": 2, **reported}}
    with _mock_api({"/streaming/status": status}):
        text = _tools(create_server(agent_name="sample"))["context_status"]()
    line = f"Claude Code reports: model {MODEL_1M} | window 200,000 tokens"
    assert (line in text) == bool(reported)
