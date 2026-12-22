"""Public context projection, launch handoff, and compaction ownership regressions."""

from __future__ import annotations

import ast
import copy
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

from pinky_daemon import claude_model_settings
from pinky_daemon.agent_registry import AgentRegistry
from pinky_daemon.async_settings import run_settings_worker
from pinky_daemon.streaming_session import StreamingSessionConfig
from pinky_daemon.tmux_session import TmuxSession
from pinky_daemon.tmux_transcript import TmuxTranscriptTailer
from pinky_daemon.transport_state import SessionState

MODEL = "claude-opus-5-5"
MARKER = "_managedAutoCompactWindow"


def api_function(name):
    source = Path(claude_model_settings.__file__).with_name("api.py")
    matches = [
        node for node in ast.walk(ast.parse(source.read_text()))
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == name
    ]
    assert len(matches) == 1
    return copy.deepcopy(matches[0])


def bind_function(node, dependencies):
    code = ast.fix_missing_locations(ast.Module(body=[node], type_ignores=[]))
    exec(compile(code, "<isolated-api-function>", "exec"), dependencies)
    return dependencies[node.name]


@pytest.mark.parametrize("flag", [True, False, None], ids=["degraded", "healthy", "absent"])
def test_streaming_status_context_projects_degradation(flag):
    snapshot = {"total_tokens": 123, "max_tokens": 967_000, "percentage": 0.1}
    if flag is not None:
        snapshot["auto_compact_degraded"] = flag

    async def context_info(_session):
        return dict(snapshot)

    synthetic_session = SimpleNamespace(
        resume_handle="synthetic-session", state=SessionState.CONNECTED, stats={"turns": 1},
    )
    app = FastAPI()
    bind_function(api_function("streaming_session_status"), {
        "app": app,
        "broker": SimpleNamespace(_streaming={"sample": {"main": synthetic_session}}),
        "_get_streaming_restart_guard": lambda *_: {"restart_safe": True},
        "_streaming_context_info": context_info,
        "TransportSessionState": SessionState,
        "HTTPException": HTTPException,
    })
    with TestClient(app) as client:
        response = client.get("/agents/sample/streaming/status")
    assert response.status_code == 200
    context = response.json()["context"]
    assert context.get("auto_compact_degraded") is (flag is True)
    assert context["total_tokens"] == 123 and context["max_tokens"] == 967_000


def test_context_tier_suffix_seeds_only_the_canonical_model_key():
    settings = {}
    claude_model_settings.sync_compaction_window(
        settings, model=MODEL + "[1m]", runtime="claude_sdk",
    )
    models = settings.get("modelSettings", {})
    assert set(models) == {MODEL}
    assert models.get(MODEL, {}).get("autoCompactWindow") == 1_000_000


@pytest.mark.asyncio
@pytest.mark.parametrize("resolved,reference", [
    (MODEL, ""),
    (MODEL + "[1m]", "synthetic-provider"),
    ("claude-haiku-4-5", "synthetic-provider"),
], ids=["provider-override", "provider-reference-tier", "provider-reference-small"])
async def test_api_preparation_passes_the_resolved_model_to_settings(tmp_path, resolved, reference):
    stored_model = "claude-sonnet-4-6"
    assert stored_model != resolved
    agent = SimpleNamespace(
        enabled=True, working_dir=str(tmp_path), restart_threshold_pct=80,
        allowed_tools=[], disallowed_tools=[], model=stored_model, provider_ref=reference,
    )
    received = []
    provider_reads = []

    def provider(record):
        provider_reads.append(record)
        return "https://synthetic.invalid", "", resolved

    def sync(name, **options):
        received.append((name, options))

    construct = MagicMock(side_effect=AssertionError("session construction is outside this probe"))
    dependencies = {
        "agents": SimpleNamespace(get=lambda _: agent, list=lambda: [], ensure_workspace_hooks=sync),
        "skills": SimpleNamespace(materialize_for_agent=lambda _: {"tool_grants": []}),
        "_storage_hold_for": lambda _: None,
        "_get_shared_mode_disallowed_tools": lambda *a, **kw: [],
        "_runtime_transport": lambda _: ("claude_sdk", "tmux"),
        "_enforce_isolation_runnable": lambda _: None,
        "_resolve_agent_provider": provider,
        "_resolved_runtime": lambda _: "claude_sdk",
        "_session_class": construct,
        "SHARED_MCP_ENABLED": False, "Path": Path, "_log": lambda *_: None,
        "run_settings_worker": run_settings_worker,
    }
    bind_function(api_function("_effective_launch_model"), dependencies)
    preparation = api_function("_prepare_streaming_session")
    boundaries = [
        index for index, statement in enumerate(preparation.body)
        if isinstance(statement, ast.Try)
        and any(
            isinstance(node, ast.Attribute) and node.attr == "ensure_workspace_hooks"
            for node in ast.walk(statement)
        )
    ]
    assert len(boundaries) == 1
    preparation.body = preparation.body[:boundaries[0] + 1]
    await bind_function(preparation, dependencies)("sample")
    assert provider_reads == [agent]
    assert received == [("sample", {"model": resolved, "interrupt_hook": False})]
    construct.assert_not_called()


@pytest.mark.parametrize("choice,owned", [
    (300_000, False), ("auto", False), (300_000, True), ("auto", True),
], ids=["number-existing", "auto-existing", "number-after-pin", "auto-after-pin"])
def test_project_top_level_choice_prevents_and_retires_owned_pins(tmp_path, choice, owned):
    registry = AgentRegistry(db_path=str(tmp_path / "registry.db"))
    workspace = tmp_path / "workspace"
    registry.register("sample", model=MODEL, working_dir=str(workspace))
    path = workspace / ".claude/settings.json"
    try:
        current = {"effortLevel": "high"}
        if owned:
            seeded = json.loads(path.read_text())["modelSettings"][MODEL]
            current.update(seeded)
        data = {
            "autoCompactWindow": choice,
            "custom": {"keep": True},
            "modelSettings": {
                MODEL: current,
                "edited": {"autoCompactWindow": 650_000, MARKER: 1_000_000, "keep": True},
                "manual": {"autoCompactWindow": "auto"},
            },
        }
        path.write_text(json.dumps(data))
        registry.ensure_workspace_hooks("sample")
        result = json.loads(path.read_text())
        models = result.get("modelSettings", {})
        assert result["autoCompactWindow"] == choice and result["custom"] == {"keep": True}
        assert models.get("manual") == {"autoCompactWindow": "auto"}
        assert models.get("edited") == {"autoCompactWindow": 650_000, "keep": True}
        assert models.get(MODEL, {}).get("effortLevel") == "high"
        assert "autoCompactWindow" not in models.get(MODEL, {})
        assert MARKER not in models.get(MODEL, {})
        before = path.read_bytes()
        registry.ensure_workspace_hooks("sample")
        assert path.read_bytes() == before
    finally:
        registry.close()


def auto_boundary(session_id=None):
    event = {
        "type": "system", "subtype": "compact_boundary",
        "compactMetadata": {"trigger": "auto", "preTokens": 100_000},
    }
    if session_id is not None:
        event["sessionId"] = session_id
    return event


def session_with_transcript(workspace, event_id):
    workspace.mkdir(parents=True, exist_ok=True)
    session = TmuxSession(
        StreamingSessionConfig(agent_name="sample", model=MODEL, working_dir=str(workspace)),
        tmux_control=MagicMock(),
    )
    path = workspace / "first.jsonl"
    path.write_text(json.dumps(auto_boundary(event_id)) + "\n")
    session._tailer = TmuxTranscriptTailer(
        path, lambda _response: None, on_entry=session._on_transcript_entry,
    )
    session._tailer_first_bind_pending = True
    return session, path


@pytest.mark.asyncio
async def test_first_accepted_bind_carries_only_matching_observed_compaction(tmp_path, capsys):
    first_id, next_id = "observed-conversation", "new-conversation"
    session, path = session_with_transcript(tmp_path / "matching", first_id)
    capsys.readouterr()
    await session._tailer.read_once()
    warnings = capsys.readouterr().err.count("WARNING")
    assert warnings == 1 and session.get_context_info()["auto_compact_degraded"] is True
    assert session.set_transcript_path(path, session_id=first_id) is True
    assert session.get_context_info()["auto_compact_degraded"] is True
    with path.open("a") as stream:
        stream.write(json.dumps(auto_boundary(first_id)) + "\n")
    await session._tailer.read_once()
    warnings += capsys.readouterr().err.count("WARNING")
    assert warnings == 1

    assert session.set_transcript_path(path, session_id="") is False
    assert session.set_transcript_path(path, session_id="foreign-conversation") is False
    assert session._bound_transcript_session_id == first_id
    assert session.get_context_info()["auto_compact_degraded"] is True
    assert capsys.readouterr().err.count("WARNING") == 0

    following = path.with_name("next.jsonl")
    following.write_text(json.dumps(auto_boundary(next_id)) + "\n")
    session._tailer_first_bind_pending = True
    assert session.set_transcript_path(following, session_id=next_id) is True
    assert session.get_context_info()["auto_compact_degraded"] is False
    await session._tailer.read_once()
    assert session.get_context_info()["auto_compact_degraded"] is True
    warnings += capsys.readouterr().err.count("WARNING")
    assert warnings == 2

    for index, observed in enumerate((None, "different-observed-id")):
        unproven, unproven_path = session_with_transcript(tmp_path / f"unproven-{index}", observed)
        capsys.readouterr()
        await unproven._tailer.read_once()
        assert capsys.readouterr().err.count("WARNING") == 1
        assert unproven.set_transcript_path(unproven_path, session_id="accepted-id") is True
        assert unproven.get_context_info()["auto_compact_degraded"] is False
        with unproven_path.open("a") as stream:
            stream.write(json.dumps(auto_boundary("accepted-id")) + "\n")
        await unproven._tailer.read_once()
        assert capsys.readouterr().err.count("WARNING") == 1
        assert unproven.get_context_info()["auto_compact_degraded"] is True
