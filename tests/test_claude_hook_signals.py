"""What the managed Claude Code hooks report: window, model and failures.
"""

from __future__ import annotations

import io
import json
import urllib.request
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi.testclient import TestClient

from pinky_daemon import tmux_session
from pinky_daemon.agent_registry import AgentRegistry, _tmux_wake_hook_source
from pinky_daemon.codex_tmux_session import CodexTmuxSession
from pinky_daemon.streaming_session import StreamingSessionConfig
from pinky_daemon.tmux_session import TmuxCommandResult, TmuxSession
from pinky_daemon.transport_state import SessionState
from tests.test_tmux_session import _make_mock_tmux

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


# ── Session: reported window ──────────────────────────────────


@pytest.fixture(autouse=True)
def plain_gauge(monkeypatch):
    monkeypatch.delenv("CLAUDE_AUTOCOMPACT_PCT_OVERRIDE", raising=False)
    monkeypatch.delenv("PINKY_MODEL_CONTEXT_SIZES", raising=False)


def make_session(model=MODEL_200K, cls=TmuxSession, bound="s1", working_dir="/tmp/hook-signals",
                 **config):
    session = cls(
        StreamingSessionConfig(agent_name="sample", working_dir=str(working_dir),
                               model=model, **config),
        tmux_control=_make_mock_tmux(),
    )
    session._emit_stream_event = AsyncMock()
    if bound:
        bind(session, bound)
    return session


def bind(session, session_id):
    """What the SessionStart hook does."""
    assert session.set_transcript_path(f"/tmp/hook-signals/{session_id}.jsonl",
                                       session_id=session_id)


def report(session, *, model="", window=None, session_id="s1", **extra):
    session.record_harness_report(session_id=session_id, model=model, window=window, **extra)


def reported(session):
    info = session.get_context_info()
    return info["reported_model"], info["reported_context_window"]


async def switch_live(session, model):
    """A real ``/model`` switch on an idle pane."""
    session._state_machine._state = SessionState.CONNECTED
    session._type_repl_command = AsyncMock(return_value=True)
    session._tmux.capture_pane = AsyncMock(return_value=TmuxCommandResult(0, "", ""))
    assert await session.apply_model_live(model) == "live"


@pytest.mark.parametrize("model,window", [(MODEL_1M, 200_000), (MODEL_200K, 1_000_000)])
def test_reported_window_wins_in_both_directions_for_the_same_model(model, window):
    session = make_session(model)
    assert session._raw_max_tokens_for_model() != window
    report(session, model=model, window=window)
    assert session._raw_max_tokens_for_model() == window
    assert session.get_context_info()["raw_max_tokens"] == window
    assert reported(session) == (model, window)


@pytest.mark.parametrize("model,window", [
    *((MODEL_200K, window) for window in (None, 0, -5, "", "big", True, 1.5, [], 10**12)),
    *((model, 1_000_000) for model in (None, "", "  ", 5, [])),
])
def test_incomplete_report_changes_nothing(model, window):
    session = make_session(MODEL_200K)
    report(session, model=model, window=window)
    assert reported(session) == ("", 0)
    assert session._raw_max_tokens_for_model() == 200_000
    report(session, model=MODEL_200K, window=180_000)
    report(session, model=model, window=window)
    assert reported(session) == (MODEL_200K, 180_000)
    assert session._raw_max_tokens_for_model() == 180_000


@pytest.mark.parametrize("bound,session_id", [
    pytest.param("s1", "", id="missing-id"),
    pytest.param("s1", "other", id="foreign-id"),
    pytest.param("", "", id="missing-id-before-the-bind"),
    pytest.param("", "other", id="foreign-id-before-the-bind"),
])
def test_report_must_name_the_bound_conversation(bound, session_id):
    session = make_session(bound=bound)
    report(session, model=MODEL_200K, window=1_000_000, session_id=session_id)
    assert reported(session) == ("", 0)
    assert session._raw_max_tokens_for_model() == 200_000


def test_subagent_report_is_ignored_by_the_session():
    session = make_session()
    report(session, model=MODEL_200K, window=1_000_000, agent_id="child")
    assert session._raw_max_tokens_for_model() == 200_000


# ── Session: how long a report lasts ──────────────────────────


@pytest.fixture
async def pane(tmp_path, monkeypatch):
    """A session that launches real (mocked tmux) panes."""
    monkeypatch.setattr(tmux_session, "_POST_SPAWN_LIVENESS_DELAY_SEC", 0)
    monkeypatch.setattr(TmuxSession, "_spawn_cleanup_state_dir", lambda self: tmp_path)
    session = make_session(bound="", working_dir=tmp_path)
    monkeypatch.setattr(session, "_prepare_tmux_spawn", lambda: None)
    monkeypatch.setattr(session, "_project_dir", lambda: tmp_path)
    yield session
    await session._stop_tailer()


@pytest.mark.asyncio
@pytest.mark.parametrize("resumed", [False, True], ids=["fresh", "resumed"])
async def test_delayed_stop_between_a_spawn_and_its_bind_is_ignored(pane, monkeypatch, resumed):
    await pane._spawn_tmux_repl()
    bind(pane, "s1")
    report(pane, model=MODEL_200K, window=1_000_000)
    assert reported(pane) == (MODEL_200K, 1_000_000)

    monkeypatch.setattr(pane, "_has_prior_transcript", lambda: resumed)
    pane._config.force_fresh_context_once = not resumed
    await pane._spawn_tmux_repl()
    assert pane._last_launch_used_continue is resumed
    assert reported(pane) == ("", 0)
    report(pane, model=MODEL_200K, window=1_000_000)  # the old pane's Stop, late
    assert reported(pane) == ("", 0)
    assert pane._raw_max_tokens_for_model() == 200_000

    session_id = "s1" if resumed else "s2"
    bind(pane, session_id)
    assert reported(pane) == ("", 0)
    report(pane, model=MODEL_200K, window=180_000, session_id=session_id)
    assert pane._raw_max_tokens_for_model() == 180_000


@pytest.mark.asyncio
async def test_bind_that_beats_the_tailer_start_counts_for_the_new_pane(pane):
    launch = pane._tmux.new_session

    async def start_and_bind(**kwargs):
        bind(pane, "s1")
        return await launch(**kwargs)

    pane._tmux.new_session = AsyncMock(side_effect=start_and_bind)
    await pane._spawn_tmux_repl()
    report(pane, model=MODEL_200K, window=180_000)
    assert pane._raw_max_tokens_for_model() == 180_000


def test_only_a_bind_to_another_conversation_drops_the_report():
    session = make_session()
    report(session, model=MODEL_200K, window=1_000_000)
    bind(session, "s1")  # SessionStart repeats after a compaction
    assert reported(session) == (MODEL_200K, 1_000_000)
    session._tailer_first_bind_pending = True
    bind(session, "s2")
    assert reported(session) == ("", 0)
    assert session._raw_max_tokens_for_model() == 200_000


@pytest.mark.asyncio
async def test_delayed_old_model_stop_after_a_live_model_change_cannot_raise_the_window():
    session = make_session(MODEL_1M)
    report(session, model=MODEL_1M, window=1_000_000)
    await switch_live(session, MODEL_200K)
    assert reported(session) == ("", 0)
    report(session, model=MODEL_1M, window=1_000_000)
    assert session._raw_max_tokens_for_model() == 200_000
    report(session, model=MODEL_200K, window=1_000_000)
    assert session._raw_max_tokens_for_model() == 1_000_000


@pytest.mark.asyncio
@pytest.mark.parametrize("live", [True, False], ids=["live", "config-refresh"])
async def test_report_does_not_come_back_after_a_model_round_trip(live):
    async def switch(model):
        if live:
            await switch_live(session, model)
        else:
            session._config.model = model

    session = make_session(MODEL_200K)
    report(session, model=MODEL_200K, window=1_000_000)
    await switch(MODEL_200K)
    assert reported(session) == (MODEL_200K, 1_000_000)  # not a change
    await switch(MODEL_1M)
    await switch(MODEL_200K)
    assert reported(session) == ("", 0)
    assert session._raw_max_tokens_for_model() == 200_000


# ── Session: a model that is not the configured one ───────────


@pytest.mark.parametrize("configured,model,window,expected", [
    (MODEL_200K, MODEL_1M, 1_000_000, 200_000),
    (MODEL_1M, MODEL_200K, 200_000, 200_000),
    (MODEL_1M, "claude-opus-4-5", 1_000_000, 1_000_000),
    # The same model with a [1m] that is no longer, or was never, asked for.
    ("claude-sonnet-4-5", "claude-sonnet-4-5[1m]", 1_000_000, 200_000),
    ("sonnet", "claude-sonnet-4-5[1m]", 1_000_000, 200_000),
    ("sonnet[1m]", "claude-sonnet-4-5[1m]", 1_000_000, 1_000_000),
])
def test_another_model_can_only_lower_the_window(configured, model, window, expected):
    session = make_session(configured)
    report(session, model=model, window=window)
    assert session._raw_max_tokens_for_model() == expected
    assert reported(session) == (model, window)


@pytest.mark.parametrize("configured,model,logged", [
    (MODEL_1M, "claude-opus-4-5", True),
    ("claude-opus-4-5", "claude-opus-4", True),
    ("claude-opus-4", "claude-opus-4-5", True),
    (MODEL_1M, MODEL_1M + "[1m]", True),
    (MODEL_1M + "[1m]", MODEL_1M, False),
    (MODEL_200K, MODEL_200K + "-20251001", False),
    ("claude-sonnet-4-5[1m]", "claude-sonnet-4-5-20250929[1m]", False),
    ("opus", MODEL_1M, False),
    ("sonnet", MODEL_1M, True),
    ("", MODEL_1M, False),
])
def test_model_mismatch_is_logged_once(monkeypatch, configured, model, logged):
    lines = []
    monkeypatch.setattr(tmux_session, "_log", lines.append)
    session = make_session(configured)
    for _ in range(3):  # also when the running model goes back and forth
        report(session, model=model, window=200_000)
        report(session, model=configured, window=200_000)
    assert len([line for line in lines if "differs from configured" in line]) == int(logged)


# ── Session: the restart nudge ────────────────────────────────


async def stale_after_model_change(session):
    session._config.model = MODEL_1M
    report(session, model=MODEL_1M, window=1_000_000)
    await switch_live(session, MODEL_200K)
    report(session, model=MODEL_1M, window=1_000_000)


async def stale_without_id(session):
    report(session, model=MODEL_200K, window=1_000_000, session_id="")


async def stale_from_another_conversation(session):
    session._pane_session_id = session._bound_transcript_session_id = ""
    report(session, model=MODEL_200K, window=1_000_000, session_id="old")


@pytest.mark.asyncio
@pytest.mark.parametrize("stale", [
    stale_after_model_change, stale_without_id, stale_from_another_conversation])
async def test_stale_1m_report_does_not_hide_a_nearly_full_200k_window(stale):
    session = make_session(MODEL_200K)
    session._enqueue_internal_prompt = AsyncMock()
    session.usage.last_usage = {"input_tokens": 150_000}
    await stale(session)
    assert session.get_context_info()["percentage"] == pytest.approx(89.8, abs=0.05)
    await session._emit_context_usage_event()
    events = [call.args[0]["type"] for call in session._emit_stream_event.await_args_list]
    assert "restart_nudge" in events
    session._enqueue_internal_prompt.assert_awaited_once()
    assert session._enqueue_internal_prompt.await_args.kwargs["reason"] == (
        "context_autorestart_nudge")


# ── Session: who is left out ──────────────────────────────────


@pytest.mark.parametrize("config", [{"provider_url": "http://localhost:1"}, {"provider_key": "k"}])
def test_custom_provider_keeps_the_model_name_window(config):
    session = make_session(MODEL_1M, **config)
    report(session, model=MODEL_1M, window=200_000)
    assert session._raw_max_tokens_for_model() == 1_000_000


def test_codex_ignores_claude_reports():
    session = make_session("gpt-5.6-luna", cls=CodexTmuxSession)
    report(session, model="gpt-5.6-luna", window=1_000_000)
    assert session._raw_max_tokens_for_model() == 272_000
    assert reported(session) == ("", 0)


# ── Endpoint ──────────────────────────────────────────────────


@pytest.fixture
def api(tmp_path):
    from pinky_daemon.api import create_api

    app = create_api(max_sessions=10, default_working_dir="/tmp", db_path=str(tmp_path / "t.db"))
    client = TestClient(app)
    assert client.post("/agents", json={"name": "sample", "model": "sonnet"}).status_code == 200
    session = MagicMock()
    app.state.broker._streaming["sample"] = {"main": session}
    client.session = session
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
        session_id="s1", agent_id="", model=MODEL_1M, window=200_000)


@pytest.mark.parametrize("fields", [
    {}, {"model": None, "context_window_size": "junk"}, {"model": 5, "context_window_size": [1]}])
def test_malformed_report_never_loses_the_wake(api, fields):
    wake(api, event="stop_hook_summary", **fields)
    api.session.notify_tail.assert_called_once_with()


def test_subagent_report_is_ignored_end_to_end(api):
    session = make_session()
    api.app.state.broker._streaming["sample"] = {"main": session}
    fields = {"session_id": "s1", "model": MODEL_200K, "context_window_size": 180_000}
    wake(api, **{**fields, "context_window_size": 1_000_000}, agent_id="child")
    assert session._raw_max_tokens_for_model() == 200_000
    wake(api, **fields)
    assert session._raw_max_tokens_for_model() == 180_000


# ── context_status ────────────────────────────────────────────


def test_status_endpoint_carries_the_reported_values(api):
    session = make_session(MODEL_1M)
    session._state_machine._state = SessionState.CONNECTED
    report(session, model=MODEL_1M, window=200_000)
    api.app.state.broker._streaming["sample"] = {"main": session}
    context = api.get("/agents/sample/streaming/status").json()["context"]
    assert context["reported_model"] == MODEL_1M
    assert context["reported_context_window"] == 200_000


@pytest.mark.parametrize("values", [
    {"reported_model": MODEL_1M, "reported_context_window": 200_000}, {}])
def test_context_status_shows_both_reported_values(values):
    from pinky_self.server import create_server
    from tests.test_pinky_self_tools import _mock_api, _tools

    status = {"context": {"percentage": 1.0, "total_tokens": 1, "max_tokens": 2, **values}}
    with _mock_api({"/streaming/status": status}):
        text = _tools(create_server(agent_name="sample"))["context_status"]()
    line = f"Claude Code reports: model {MODEL_1M} | window 200,000 tokens"
    assert (line in text) == bool(values)
