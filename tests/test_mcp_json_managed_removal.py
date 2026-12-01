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

def review_workspace(tmp_path, monkeypatch):
    monkeypatch.setattr(api, "SHARED_MCP_ENABLED", False)
    monkeypatch.setattr(api, "_get_agent_tool_gates", lambda *args: [])
    work = tmp_path / "workspace"
    work.mkdir()
    manual = {"command": "manual-fixture", "args": ["keep", 7, None]}
    (work / ".mcp.json").write_text(json.dumps({"mcpServers": {"manual-tool": manual}}))
    return work, manual


def test_review_sidecar_link_to_config_preserves_unmanaged_entry(tmp_path, monkeypatch):
    work, manual = review_workspace(tmp_path, monkeypatch)
    (work / ".mcp.managed.json").symlink_to(work / ".mcp.json")
    api._write_mcp_json(work, "worker")
    actual = json.loads((work / ".mcp.json").read_text())
    assert actual.get("mcpServers", {}).get("manual-tool") == manual, actual


def test_review_inside_sidecar_alias_does_not_overwrite_manual_file(tmp_path, monkeypatch):
    work, _ = review_workspace(tmp_path, monkeypatch)
    target = work / "manual-ledger.json"
    before = b'{"fixtureMetadata":"keep this file"}'
    target.write_bytes(before)
    (work / ".mcp.managed.json").symlink_to(target)
    api._write_mcp_json(work, "worker")
    assert target.read_bytes() == before


def test_review_resolve_then_read_swap_cannot_claim_external_names(tmp_path, monkeypatch):
    work, manual = review_workspace(tmp_path, monkeypatch)
    sidecar = work / ".mcp.managed.json"
    sidecar.write_text(json.dumps({"version": 1, "names": sorted(CORE)}))
    external = tmp_path / "external.json"
    external.write_text(json.dumps({"version": 1, "names": ["manual-tool"]}))
    before = external.read_bytes()
    resolve = api.resolve_agent_path
    swapped = []

    def checked_then_swapped(agent, root, *parts):
        path = resolve(agent, root, *parts)
        if parts == (".mcp.managed.json",) and not swapped:
            # The real containment helper has returned its checked path.
            # This is exactly the subsequent open's leaf-swap window.
            assert path == sidecar
            sidecar.unlink()
            sidecar.symlink_to(external)
            swapped.append(True)
        return path

    monkeypatch.setattr(api, "resolve_agent_path", checked_then_swapped)
    api._write_mcp_json(work, "worker")
    actual = json.loads((work / ".mcp.json").read_text())
    assert external.read_bytes() == before
    assert actual.get("mcpServers", {}).get("manual-tool") == manual, {
        "result": actual, "swapped_after_real_containment": bool(swapped),
    }


def test_review_publish_then_chmod_swap_cannot_change_external_mode(tmp_path, monkeypatch):
    work, _ = review_workspace(tmp_path, monkeypatch)
    external = tmp_path / "external-mode.json"
    external.write_text("fixture")
    external.chmod(0o640)
    replace = api.replace_agent_text
    swapped = []

    def published_then_swapped(agent, root, path, content, **kwargs):
        result = replace(agent, root, path, content, **kwargs)
        if Path(path).name == ".mcp.managed.json":
            result.unlink()
            result.symlink_to(external)
            swapped.append(True)
        return result

    monkeypatch.setattr(api, "replace_agent_text", published_then_swapped)
    api._write_mcp_json(work, "worker")
    actual_mode = stat.S_IMODE(external.stat().st_mode)
    assert actual_mode == 0o640, {"actual_mode": oct(actual_mode), "swapped": bool(swapped)}


@pytest.mark.parametrize("kind", ["non-utf8", "directory", "unreadable", "readonly"])
def test_review_bad_sidecar_is_best_effort(tmp_path, monkeypatch, kind):
    work, manual = review_workspace(tmp_path, monkeypatch)
    sidecar = work / ".mcp.managed.json"
    if kind == "directory":
        sidecar.mkdir()
    elif kind == "non-utf8":
        sidecar.write_bytes(b"\xff\xfe\x00")
    else:
        sidecar.write_text(json.dumps({"version": 1, "names": sorted(CORE)}))
        sidecar.chmod(0 if kind == "unreadable" else 0o400)
    api._write_mcp_json(work, "worker")
    actual = json.loads((work / ".mcp.json").read_text())
    assert actual["mcpServers"]["manual-tool"] == manual
    if kind != "directory":
        assert json.loads(sidecar.read_text()) == {"version": 1, "names": sorted(CORE)}
        assert stat.S_IMODE(sidecar.stat().st_mode) == 0o600


def test_review_registry_refuses_shared_owner_root(configuration):
    from pinky_daemon.agent_registry import AgentWorkspaceOverlapError
    f = configuration
    with pytest.raises(AgentWorkspaceOverlapError):
        f.agents.register("peer", working_dir=str(f.work))


def test_review_concurrent_pair_does_not_forget_a_produced_name(tmp_path, monkeypatch):
    import threading
    work, manual = review_workspace(tmp_path, monkeypatch)
    class Skills:
        def __init__(self, names):
            self.names = names
        def materialize_for_agent(self, agent):
            return {"mcp_servers": {name: ENTRY for name in self.names}}
    api._write_mcp_json(work, "worker", skill_store=Skills([]))
    first_config, second_done = threading.Event(), threading.Event()
    replace = api.replace_agent_text
    errors = []

    def publication(agent, root, path, content, **kwargs):
        result = replace(agent, root, path, content, **kwargs)
        if (Path(path).name == ".mcp.json"
                and threading.current_thread().name == "first-writer"):
            first_config.set()
            # A correct writer lock keeps the second publication out until
            # this bounded pause is released.
            second_done.wait(2)
        return result

    def first():
        try:
            api._write_mcp_json(work, "worker", skill_store=Skills([]))
        except BaseException as exc:
            errors.append(exc)
            first_config.set()

    def second():
        try:
            assert first_config.wait(5)
            api._write_mcp_json(work, "worker", skill_store=Skills(["new-tool"]))
        except BaseException as exc:
            errors.append(exc)
        finally:
            second_done.set()

    with monkeypatch.context() as patch:
        patch.setattr(api, "replace_agent_text", publication)
        threads = [threading.Thread(target=first, name="first-writer"),
                   threading.Thread(target=second, name="second-writer")]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(7)
        assert not any(thread.is_alive() for thread in threads)
    assert errors == []
    before = json.loads((work / ".mcp.json").read_text())["mcpServers"]
    names = (json.loads((work / ".mcp.managed.json").read_text())["names"]
             if (work / ".mcp.managed.json").exists() else [])
    # This is a later, successful write after the newly produced skill stops.
    api._write_mcp_json(work, "worker", skill_store=Skills([]))
    actual = json.loads((work / ".mcp.json").read_text())["mcpServers"]
    assert actual["manual-tool"] == manual
    assert "new-tool" not in actual, {"config_had_new_tool": "new-tool" in before,
        "ledger_had_new_tool": "new-tool" in names, "survived_next_write": "new-tool" in actual}


@pytest.mark.parametrize("action", ["disable", "delete"])
def test_review_catalog_removal_schedules_a_following_config_write(configuration, monkeypatch, action):
    f = configuration
    f.skills.register("catalog-tool", mcp_server_config=ENTRY)
    f.skills.assign_to_agent("worker", "catalog-tool")
    write_config(f)
    write = api._write_mcp_json
    calls = []
    def counted(*args, **kwargs):
        calls.append(True)
        return write(*args, **kwargs)
    monkeypatch.setattr(api, "_write_mcp_json", counted)
    response = (f.client.post("/skills/catalog-tool/disable") if action == "disable"
                else f.client.delete("/skills/catalog-tool"))
    assert response.status_code == 200, response.text
    assert "catalog-tool" not in f.skills.materialize_for_agent("worker")["mcp_servers"]
    retained = "catalog-tool" in read_config(f)["mcpServers"]
    writes_after_action = len(calls)
    listed = f.client.get("/agents/worker/mcp-servers")
    assert listed.status_code == 200
    assert all(row["name"] != "catalog-tool" for row in listed.json()["servers"])
    # A separate manual Apply is a useful causal control, not an automatic
    # part of either catalog operation above.
    applied = f.client.post("/agents/worker/skills/apply")
    assert applied.status_code == 200, applied.text
    assert "catalog-tool" not in read_config(f)["mcpServers"]
    assert not retained, {"action": action, "automatic_writes": writes_after_action,
        "stale_file_while_API_hides_server": retained, "separate_manual_apply_fixes_it": True}


@pytest.mark.parametrize("existing", ["missing", "file", "link"])
def test_published_sidecar_has_owner_only_mode(configuration, existing):
    f = configuration
    sidecar = f.work / ".mcp.managed.json"
    manual = f.work / "manual.json"
    manual.write_text("manual bytes")
    if existing == "file":
        sidecar.write_text("{}")
        sidecar.chmod(0o666)
    elif existing == "link":
        sidecar.symlink_to(manual)
    write_config(f)
    assert not sidecar.is_symlink()
    assert stat.S_IMODE(sidecar.stat().st_mode) == 0o600
    assert json.loads(sidecar.read_text()) == {"version": 1, "names": sorted(CORE)}
    assert manual.read_text() == "manual bytes"


@pytest.mark.parametrize("kind", ["fifo", "oversized"])
def test_sidecar_bounds_ignore_untrusted_names(tmp_path, monkeypatch, kind):
    import os

    work, manual = review_workspace(tmp_path, monkeypatch)
    sidecar = work / ".mcp.managed.json"
    if kind == "fifo":
        os.mkfifo(sidecar)
    else:
        sidecar.write_text(json.dumps({
            "version": 1, "names": ["manual-tool"], "padding": "x" * (1024 * 1024),
        }))
    api._write_mcp_json(work, "worker")
    assert json.loads((work / ".mcp.json").read_text())["mcpServers"]["manual-tool"] == manual
    assert sidecar.is_file()
    assert stat.S_IMODE(sidecar.stat().st_mode) == 0o600


def test_sidecar_publication_refuses_a_swapped_parent(tmp_path, monkeypatch):
    from pinky_daemon import agent_registry

    work, _ = review_workspace(tmp_path, monkeypatch)
    outside = tmp_path / "external-directory"
    outside.mkdir()
    target = outside / ".mcp.managed.json"
    target.write_text("external bytes")
    target.chmod(0o640)
    opening = agent_registry.os.open
    publish = api.replace_agent_text
    publishing, swapped = [], []

    def publication(agent, root, path, content, **kwargs):
        if Path(path).name == ".mcp.managed.json":
            publishing.append(True)
        return publish(agent, root, path, content, **kwargs)

    def swap_parent(path, flags, *args, **kwargs):
        if (publishing and not swapped and Path(path) == work
                and flags & agent_registry.os.O_DIRECTORY):
            work.rename(tmp_path / "original-directory")
            work.symlink_to(outside, target_is_directory=True)
            swapped.append(True)
        return opening(path, flags, *args, **kwargs)

    monkeypatch.setattr(api, "replace_agent_text", publication)
    monkeypatch.setattr(agent_registry.os, "open", swap_parent)
    api._write_mcp_json(work, "worker")
    assert swapped == [True]
    assert target.read_text() == "external bytes"
    assert stat.S_IMODE(target.stat().st_mode) == 0o640


def shared_mcp_recipients(fixture):
    peer = fixture.work.parent / "recipient"
    peer.mkdir()
    fixture.agents.register("recipient", working_dir=str(peer))
    fixture.skills.register("shared-tool", shared=True, mcp_server_config=ENTRY)
    paths = {"recipient": peer, "worker": fixture.work}
    for name, path in paths.items():
        api._write_mcp_json(
            path, name, agent_registry=fixture.agents, skill_store=fixture.skills,
        )
        assert json.loads((path / ".mcp.json").read_text())["mcpServers"]["shared-tool"] == ENTRY
    return paths


@pytest.mark.parametrize("action", ["disable", "delete"])
def test_shared_catalog_removal_rewrites_each_recipient(configuration, action):
    f = configuration
    paths = shared_mcp_recipients(f)
    response = (f.client.post("/skills/shared-tool/disable") if action == "disable"
                else f.client.delete("/skills/shared-tool"))
    assert response.status_code == 200
    for name, path in paths.items():
        assert "shared-tool" not in f.skills.materialize_for_agent(name)["mcp_servers"]
        assert "shared-tool" not in json.loads((path / ".mcp.json").read_text())["mcpServers"]


@pytest.mark.parametrize("action", ["disable", "delete"])
def test_catalog_rewrite_failure_does_not_block_other_recipients(
    configuration, monkeypatch, capsys, action,
):
    f = configuration
    paths = shared_mcp_recipients(f)
    write = api._write_mcp_json
    calls = []

    def fail_first(work, agent, **kwargs):
        calls.append(agent)
        if agent == "recipient":
            raise OSError("fixture-private-detail")
        return write(work, agent, **kwargs)

    monkeypatch.setattr(api, "_write_mcp_json", fail_first)
    response = (f.client.post("/skills/shared-tool/disable") if action == "disable"
                else f.client.delete("/skills/shared-tool"))
    assert response.status_code == 200
    assert calls == ["recipient", "worker"]
    assert "shared-tool" in json.loads((paths["recipient"] / ".mcp.json").read_text())["mcpServers"]
    assert "shared-tool" not in read_config(f)["mcpServers"]
    log = capsys.readouterr().err
    assert "MCP rewrite for recipient failed: OSError" in log
    assert "fixture-private-detail" not in log


@pytest.mark.parametrize("existing", [False, True])
def test_registration_snapshot_restores_managed_sidecar(configuration, existing):
    f = configuration
    sidecar = f.work / ".mcp.managed.json"
    before = b'{"version": 1, "names": ["previous-tool"]}'
    if existing:
        sidecar.write_bytes(before)
        sidecar.chmod(0o640)
    capture = closure(f.app, "_capture_registration_workspace")
    restore = closure(f.app, "_restore_registration_workspace")
    snapshot = capture("worker", f.work)
    try:
        write_config(f)
        assert sidecar.is_file()
    finally:
        restore(snapshot)
    if existing:
        assert sidecar.read_bytes() == before
        assert stat.S_IMODE(sidecar.stat().st_mode) == 0o640
    else:
        assert not sidecar.exists()


@pytest.mark.parametrize("target_name", [".mcp.json", "manual-ledger.json"])
def test_registration_snapshot_restores_the_named_sidecar_link(configuration, target_name):
    f = configuration
    target = f.work / target_name
    before = b'{"mcpServers": {"manual-tool": {"command": "manual"}}}'
    target.write_bytes(before)
    sidecar = f.work / ".mcp.managed.json"
    sidecar.symlink_to(target)
    capture = closure(f.app, "_capture_registration_workspace")
    restore = closure(f.app, "_restore_registration_workspace")
    snapshot = capture("worker", f.work)
    try:
        write_config(f)
    finally:
        restore(snapshot)
    assert sidecar.is_symlink()
    assert sidecar.readlink() == target
    assert target.read_bytes() == before
