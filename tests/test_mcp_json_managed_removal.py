"""Managed MCP entries expire without taking ownership of manual entries."""

import inspect
import json
import stat
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from pinky_daemon import api
from tests.isolated_policy_support import closure

CORE = {"pinky-memory", "pinky-self", "pinky-messaging"}
ENTRY = {"command": "fixture-tool", "args": ["--fixture"], "env": {"MODE": "test"}}


@pytest.fixture
def configuration(tmp_path, monkeypatch):
    monkeypatch.setattr(api, "SHARED_MCP_ENABLED", False)
    root = tmp_path / "application"
    root.mkdir()
    app = api.create_api(db_path=str(root / "registry.db"), default_working_dir=str(root))
    work = root / "worker"
    work.mkdir()
    app.state.agents.register("worker", working_dir=str(work))
    skills = inspect.getclosurevars(closure(app, "_prepare_streaming_session")).nonlocals["skills"]
    client = TestClient(app)
    try:
        yield SimpleNamespace(
            app=app, agents=app.state.agents, skills=skills, work=work, client=client,
        )
    finally:
        client.close()
        app.state.agents._fire_trace.close()
        app.state.store_catalog.close()


def write_config(fixture, **kwargs):
    api._write_mcp_json(
        fixture.work, "worker", agent_registry=fixture.agents, skill_store=fixture.skills,
        **kwargs,
    )


def read_config(fixture):
    return json.loads((fixture.work / ".mcp.json").read_text())


def add_server(fixture, name="database-tool"):
    response = fixture.client.post("/agents/worker/mcp-servers", json={
        "name": name, "command": ENTRY["command"], "args": ENTRY["args"], "env": ENTRY["env"],
    })
    assert response.status_code == 200, response.text
    assert read_config(fixture)["mcpServers"][name] == ENTRY


def test_toggle_removes_then_restores_the_same_entry(configuration):
    f = configuration
    add_server(f)
    response = f.client.post("/agents/worker/mcp-servers/database-tool/toggle?enabled=false")
    assert response.status_code == 200, response.text
    assert "database-tool" not in read_config(f)["mcpServers"]
    assert f.agents.list_mcp_servers("worker")[0]["enabled"] is False
    response = f.client.post("/agents/worker/mcp-servers/database-tool/toggle?enabled=true")
    assert response.status_code == 200, response.text
    assert read_config(f)["mcpServers"]["database-tool"] == ENTRY


@pytest.mark.parametrize("tracked", [True, False], ids=["tracked", "legacy"])
def test_delete_removes_with_or_without_a_sidecar(configuration, tracked):
    f = configuration
    add_server(f)
    if not tracked:
        (f.work / ".mcp.managed.json").unlink(missing_ok=True)
    response = f.client.delete("/agents/worker/mcp-servers/database-tool")
    assert response.status_code == 200, response.text
    assert f.agents.list_mcp_servers("worker") == []
    assert "database-tool" not in read_config(f)["mcpServers"]


def test_skill_unassign_removes_at_the_next_write(configuration):
    f = configuration
    f.skills.register("assigned-tool", mcp_server_config=ENTRY)
    response = f.client.post("/agents/worker/skills/assigned-tool", json={})
    assert response.status_code == 200, response.text
    write_config(f)
    assert read_config(f)["mcpServers"]["assigned-tool"] == ENTRY
    response = f.client.delete("/agents/worker/skills/assigned-tool")
    assert response.status_code == 200, response.text
    response = f.client.post("/agents/worker/skills/apply")
    assert response.status_code == 200, response.text
    assert response.json()["session_restarted"] is False
    assert "assigned-tool" not in read_config(f)["mcpServers"]


def test_manual_entries_and_other_keys_survive_three_rewrites(configuration):
    f = configuration
    f.skills.register("catalog-tool", mcp_server_config=ENTRY)
    manual = {
        "operator-tool": {"url": "https://manual.example/mcp", "headers": {"X-Mode": "fixture"}},
        "catalog-tool": {"command": "manual-command", "args": ["", "λ", 7, None, True]},
    }
    other = {"fixtureMetadata": {"nested": [1, False, None, {"key": "value"}]}}
    (f.work / ".mcp.json").write_text(json.dumps({**other, "mcpServers": manual}))
    before = {name: json.dumps(value, sort_keys=True) for name, value in manual.items()}
    for _ in range(3):
        write_config(f)
        actual = read_config(f)
        assert actual["fixtureMetadata"] == other["fixtureMetadata"]
        for name, value in before.items():
            assert json.dumps(actual["mcpServers"][name], sort_keys=True) == value
        assert json.loads((f.work / ".mcp.managed.json").read_text()) == {
            "version": 1, "names": sorted(CORE),
        }


def test_first_write_removes_only_disabled_and_explicit_names(configuration):
    f = configuration
    f.skills.register("catalog-tool", mcp_server_config=ENTRY)
    for name in ("disabled-tool", "enabled-tool"):
        f.agents.add_mcp_server("worker", name, command="fixture-tool")
    f.agents.toggle_mcp_server("worker", "disabled-tool", False)
    keep = {"catalog-tool": ENTRY, "untracked-tool": {"url": "https://manual.example/mcp"}}
    (f.work / ".mcp.json").write_text(json.dumps({"mcpServers": {
        **keep, "disabled-tool": ENTRY, "deleted-tool": ENTRY, "pinky-outreach": ENTRY,
    }}))
    write_config(f, drop={"deleted-tool"})
    actual = read_config(f)["mcpServers"]
    assert set(actual) == CORE | set(keep) | {"enabled-tool"}
    assert {name: actual[name] for name in keep} == keep
    sidecar = f.work / ".mcp.managed.json"
    assert json.loads(sidecar.read_text()) == {
        "version": 1, "names": sorted(CORE | {"enabled-tool"}),
    }
    assert stat.S_IMODE(sidecar.stat().st_mode) == 0o600
    assert stat.S_IMODE((f.work / ".mcp.json").stat().st_mode) == 0o600


@pytest.mark.parametrize("contents", [
    "not json", "[]", "null", "{}", '{"version":2,"names":["manual-tool"]}',
    '{"version":true,"names":["manual-tool"]}', '{"version":1,"names":"manual-tool"}',
    '{"version":1,"names":["manual-tool",3]}', '{"names":["manual-tool"]}',
])
def test_corrupt_sidecar_is_empty_and_replaced(configuration, capsys, contents):
    f = configuration
    (f.work / ".mcp.json").write_text(json.dumps({"mcpServers": {"manual-tool": ENTRY}}))
    sidecar = f.work / ".mcp.managed.json"
    sidecar.write_text(contents)
    write_config(f)
    assert read_config(f)["mcpServers"]["manual-tool"] == ENTRY
    assert json.loads(sidecar.read_text()) == {"version": 1, "names": sorted(CORE)}
    assert stat.S_IMODE(sidecar.stat().st_mode) == 0o600
    assert "managed MCP" in capsys.readouterr().err


def test_missing_sidecar_is_logged_and_does_not_claim_manual_entries(configuration, capsys):
    f = configuration
    (f.work / ".mcp.json").write_text(json.dumps({"mcpServers": {"manual-tool": ENTRY}}))
    write_config(f)
    assert read_config(f)["mcpServers"]["manual-tool"] == ENTRY
    assert "managed MCP" in capsys.readouterr().err


@pytest.mark.parametrize("mode", ["stdio", "shared", "container", "container-shared"])
def test_produced_core_entries_win_over_all_removal_sources(configuration, monkeypatch, mode):
    f = configuration
    monkeypatch.setattr(api, "SHARED_MCP_ENABLED", "shared" in mode)
    if mode.startswith("container"):
        f.agents.update("worker", isolation_mode="container")
    write_config(f)
    before = read_config(f)["mcpServers"]
    assert set(before) == CORE
    if mode != "stdio":
        host = "host.containers.internal" if mode.startswith("container") else api._mcp_connect_host()
        for name in CORE:
            entry = before[name]
            assert entry["type"] == "sse"
            assert entry["url"] == f"http://{host}:{api.SHARED_MCP_PORT}/mcp/{name[6:]}/sse"
            assert entry["headers"]["X-Agent-Name"] == "worker"
            assert entry["headers"]["Authorization"].startswith("Bearer ")
            assert entry["alwaysLoad"] is True
    for name in CORE:
        f.agents.add_mcp_server("worker", name, command="ignored")
        f.agents.toggle_mcp_server("worker", name, False)
    write_config(f, drop=CORE)
    assert read_config(f)["mcpServers"] == before


def test_disabled_database_name_does_not_remove_an_assigned_skill(configuration):
    f = configuration
    f.skills.register("shared-name", mcp_server_config=ENTRY)
    f.skills.assign_to_agent("worker", "shared-name")
    f.agents.add_mcp_server("worker", "shared-name", command="ignored")
    f.agents.toggle_mcp_server("worker", "shared-name", False)
    write_config(f, drop={"shared-name"})
    assert read_config(f)["mcpServers"]["shared-name"] == ENTRY
    f.skills.remove_from_agent("worker", "shared-name")
    write_config(f)
    assert "shared-name" not in read_config(f)["mcpServers"]


def test_sidecar_read_failure_is_best_effort(configuration, monkeypatch, capsys):
    f = configuration
    original = Path.read_text

    def unreadable(path, *args, **kwargs):
        if path == f.work / ".mcp.managed.json":
            raise PermissionError("fixture-sidecar-detail")
        return original(path, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", unreadable)
    add_server(f)
    assert read_config(f)["mcpServers"]["database-tool"] == ENTRY
    log = capsys.readouterr().err
    assert "managed MCP" in log and "fixture-sidecar-detail" not in log


@pytest.mark.parametrize("failure", ["publish", "chmod"])
def test_sidecar_write_failure_does_not_block_config(configuration, monkeypatch, capsys, failure):
    f = configuration
    replace = api.replace_agent_text
    chmod = api.os.chmod
    events = []

    def publish(agent_name, work, path, content, **kwargs):
        events.append(Path(path).name)
        if Path(path).name == ".mcp.managed.json" and failure == "publish":
            raise OSError("fixture-sidecar-detail")
        return replace(agent_name, work, path, content, **kwargs)

    def harden(path, mode, *args, **kwargs):
        if Path(path).name == ".mcp.managed.json" and failure == "chmod":
            raise OSError("fixture-sidecar-detail")
        return chmod(path, mode, *args, **kwargs)

    monkeypatch.setattr(api, "replace_agent_text", publish)
    monkeypatch.setattr(api.os, "chmod", harden)
    add_server(f)
    assert events == [".mcp.json", ".mcp.managed.json"]
    log = capsys.readouterr().err
    assert "managed MCP" in log and "fixture-sidecar-detail" not in log


def test_failed_config_publication_does_not_advance_sidecar(configuration, monkeypatch):
    f = configuration
    write_config(f)
    sidecar = f.work / ".mcp.managed.json"
    before = sidecar.read_bytes()
    replace = api.replace_agent_text

    def publish(agent_name, work, path, content, **kwargs):
        if Path(path).name == ".mcp.json":
            raise OSError("fixture config failure")
        return replace(agent_name, work, path, content, **kwargs)

    monkeypatch.setattr(api, "replace_agent_text", publish)
    f.agents.add_mcp_server("worker", "new-tool", command="fixture-tool")
    with pytest.raises(OSError, match="fixture config failure"):
        write_config(f)
    assert sidecar.read_bytes() == before
    assert "new-tool" not in read_config(f)["mcpServers"]


def test_sidecar_cannot_escape_workspace(configuration, tmp_path, capsys):
    f = configuration
    outside = tmp_path / "outside.json"
    outside.write_text('{"version":1,"names":["manual-tool"]}')
    before = outside.read_bytes()
    (f.work / ".mcp.managed.json").symlink_to(outside)
    (f.work / ".mcp.json").write_text(json.dumps({"mcpServers": {"manual-tool": ENTRY}}))
    write_config(f)
    assert read_config(f)["mcpServers"]["manual-tool"] == ENTRY
    assert outside.read_bytes() == before
    assert "managed MCP" in capsys.readouterr().err
