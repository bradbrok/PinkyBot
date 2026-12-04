"""Managed compaction windows and early-compaction visibility."""

from __future__ import annotations

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from pinky_daemon import context_window
from pinky_daemon.agent_registry import AgentRegistry
from pinky_daemon.streaming_session import StreamingSession, StreamingSessionConfig
from pinky_daemon.tmux_session import TmuxSession

MODEL = "claude-opus-5-5"
MARKER = "_managedAutoCompactWindow"


@pytest.fixture
def registered(tmp_path):
    registry = AgentRegistry(db_path=str(tmp_path / "agents.db"))
    workspace = tmp_path / "workspace"
    registry.register("sample", model=MODEL, working_dir=str(workspace))
    try:
        yield registry, workspace / ".claude" / "settings.json"
    finally:
        registry.close()


def model_entry(path, model=MODEL):
    return json.loads(path.read_text()).get("modelSettings", {}).get(model, {})


def test_sync_creates_window_in_new_settings(registered):
    registry, path = registered
    path.unlink()
    registry.ensure_workspace_hooks("sample")
    assert model_entry(path).get("autoCompactWindow") == 1_000_000
    assert model_entry(path).get(MARKER) == 1_000_000


def test_sync_merges_window_and_preserves_user_keys(registered):
    registry, path = registered
    path.write_text(json.dumps({
        "custom": {"keep": [1, 2]},
        "modelSettings": {MODEL: {"effortLevel": "high"}, "other": {"keep": True}},
    }))
    registry.ensure_workspace_hooks("sample")
    data = json.loads(path.read_text())
    assert data["custom"] == {"keep": [1, 2]}
    assert data["modelSettings"]["other"] == {"keep": True}
    assert model_entry(path).get("effortLevel") == "high"
    assert model_entry(path).get("autoCompactWindow") == 1_000_000


@pytest.mark.parametrize("value", [200_000, 1_000_000, "auto", None])
def test_sync_preserves_explicit_per_model_value(registered, value):
    registry, path = registered
    path.write_text(json.dumps({"modelSettings": {MODEL: {"autoCompactWindow": value}}}))
    registry.ensure_workspace_hooks("sample")
    assert model_entry(path) == {"autoCompactWindow": value}


def test_sync_is_byte_idempotent(registered):
    registry, path = registered
    registry.ensure_workspace_hooks("sample")
    assert model_entry(path).get("autoCompactWindow") == 1_000_000
    before = path.read_bytes()
    registry.ensure_workspace_hooks("sample")
    assert path.read_bytes() == before


@pytest.mark.parametrize("model,runtime", [
    ("claude-haiku-4-5", "claude_sdk"),
    (MODEL, "codex_cli"),
    (MODEL, "opencode"),
])
def test_sync_removes_only_unchanged_owned_window(registered, model, runtime):
    registry, path = registered
    path.write_text(json.dumps({"modelSettings": {
        MODEL: {"autoCompactWindow": 1_000_000, MARKER: 1_000_000, "effortLevel": "high"},
        "other": {"autoCompactWindow": 250_000},
    }}))
    registry.update("sample", model=model, runtime=runtime)
    registry.ensure_workspace_hooks("sample")
    data = json.loads(path.read_text())
    assert data["modelSettings"][MODEL] == {"effortLevel": "high"}
    assert data["modelSettings"]["other"] == {"autoCompactWindow": 250_000}


def test_sync_relinquishes_ownership_after_user_change(registered):
    registry, path = registered
    path.write_text(json.dumps({"modelSettings": {
        MODEL: {"autoCompactWindow": 650_000, MARKER: 1_000_000},
    }}))
    registry.update("sample", model="claude-haiku-4-5")
    registry.ensure_workspace_hooks("sample")
    assert model_entry(path) == {"autoCompactWindow": 650_000}


@pytest.mark.parametrize("model,runtime", [
    ("claude-haiku-4-5", "claude_sdk"),
    ("gpt-5.6-sol", "codex_cli"),
    (MODEL, "opencode"),
])
def test_sync_does_not_seed_other_models(registered, model, runtime):
    registry, path = registered
    registry.update("sample", model=model, runtime=runtime)
    path.write_text(json.dumps({"custom": True}))
    registry.ensure_workspace_hooks("sample")
    assert "modelSettings" not in json.loads(path.read_text())


def make_tmux(tmp_path, model=MODEL):
    config = StreamingSessionConfig(agent_name="sample", model=model, working_dir=str(tmp_path))
    return TmuxSession(config, tmux_control=MagicMock())


def test_raw_window_tracks_the_settings_constant(tmp_path, monkeypatch):
    monkeypatch.setattr(context_window, "CLAUDE_1M_WINDOW_TOKENS", 1_200_000, raising=False)
    monkeypatch.delenv("CLAUDE_AUTOCOMPACT_PCT_OVERRIDE", raising=False)
    session = make_tmux(tmp_path)
    assert session._raw_max_tokens_for_model() == 1_200_000
    assert session.get_context_info()["maxTokens"] == 1_167_000


def test_sync_uses_the_same_window_constant(registered, monkeypatch):
    registry, path = registered
    path.write_text("{}")
    monkeypatch.setattr(context_window, "CLAUDE_1M_WINDOW_TOKENS", 1_200_000, raising=False)
    registry.ensure_workspace_hooks("sample")
    assert model_entry(path).get("autoCompactWindow") == 1_200_000


def boundary(trigger="auto", pre_tokens=368_375):
    return {"type": "system", "subtype": "compact_boundary", "compactMetadata": {
        "trigger": trigger, "preTokens": pre_tokens,
    }}


def test_low_auto_compaction_warns_once_and_sets_status_flag(tmp_path, capsys):
    session = make_tmux(tmp_path)
    session._bound_transcript_session_id = "session-one"
    capsys.readouterr()
    session._on_transcript_entry(boundary())
    session._on_transcript_entry(boundary())
    warning = capsys.readouterr().err
    assert warning.count("WARNING") == 1
    assert all(value in warning for value in ("sample", "368375", "400000"))
    assert session.get_context_info().get("auto_compact_degraded") is True


@pytest.mark.parametrize("trigger,pre_tokens,model", [
    ("manual", 100_000, MODEL),
    ("auto", 400_000, MODEL),
    ("auto", 450_000, MODEL),
    ("auto", 100_000, "claude-haiku-4-5"),
    ("auto", None, MODEL),
    ("auto", True, MODEL),
])
def test_other_compactions_do_not_warn(tmp_path, capsys, trigger, pre_tokens, model):
    session = make_tmux(tmp_path, model)
    capsys.readouterr()
    session._on_transcript_entry(boundary(trigger, pre_tokens))
    assert "WARNING" not in capsys.readouterr().err
    assert session.get_context_info().get("auto_compact_degraded", False) is False


def test_warning_and_status_are_scoped_to_session(tmp_path, capsys):
    session = make_tmux(tmp_path)
    session._bound_transcript_session_id = "session-one"
    capsys.readouterr()
    session._on_transcript_entry(boundary())
    assert session.get_context_info().get("auto_compact_degraded") is True
    session._bound_transcript_session_id = "session-two"
    assert session.get_context_info().get("auto_compact_degraded", False) is False
    session._on_transcript_entry(boundary())
    assert capsys.readouterr().err.count("WARNING") == 2


def test_warning_uses_configured_restart_threshold(tmp_path, capsys):
    session = make_tmux(tmp_path)
    session._registry = SimpleNamespace(get=lambda _: SimpleNamespace(
        restart_threshold_pct=20, restart_tokens_cap=0,
    ))
    capsys.readouterr()
    session._on_transcript_entry(boundary(pre_tokens=200_000))
    assert "WARNING" not in capsys.readouterr().err
    session._on_transcript_entry(boundary(pre_tokens=180_000))
    warning = capsys.readouterr().err
    assert "WARNING" in warning and "193400" in warning


@pytest.mark.asyncio
async def test_sdk_options_keep_project_settings_loading(tmp_path, monkeypatch):
    import claude_agent_sdk
    from claude_agent_sdk._internal.transport.subprocess_cli import SubprocessCLITransport

    captured = []

    class Client:
        def __init__(self, options):
            captured.append(options)

        async def connect(self):
            pass

        async def get_server_info(self):
            return None

    monkeypatch.setattr(claude_agent_sdk, "ClaudeSDKClient", Client)
    session = StreamingSession(StreamingSessionConfig(
        agent_name="sample", model=MODEL, working_dir=str(tmp_path), wake_context="",
    ))
    session._analytics_session_started = MagicMock()
    session._reader_loop = AsyncMock()
    await session.connect()
    await session._reader_task
    options = captured[0]
    assert options.cwd == str(tmp_path)
    assert options.setting_sources is None or "project" in options.setting_sources
    options.cli_path = "/synthetic/claude"
    command = SubprocessCLITransport(
        prompt="", options=options,
    )._build_command()
    source_flags = [arg for arg in command if arg.startswith("--setting-sources=")]
    assert not source_flags or "project" in source_flags[0].split("=", 1)[1].split(",")


def test_local_provider_override_removes_the_old_managed_pin(registered):
    registry, path = registered
    registry.ensure_workspace_hooks("sample")
    registry.update("sample", provider_model="external-model")
    registry.ensure_workspace_hooks("sample")
    assert "autoCompactWindow" not in model_entry(path)


def test_prelaunch_resolved_model_controls_the_pin(registered):
    registry, path = registered
    registry.update("sample", model="claude-haiku-4-5")
    registry.ensure_workspace_hooks("sample")
    error = None
    try:
        registry.ensure_workspace_hooks("sample", model=MODEL)
    except TypeError as exc:
        error = str(exc)
    assert error is None, error
    assert model_entry(path).get("autoCompactWindow") == 1_000_000
