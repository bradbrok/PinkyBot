"""Written launch policies preserve manual rules and reconcile managed denies."""

import json
import subprocess
import sys
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest

from pinky_daemon import agent_registry as registry_module
from pinky_daemon import tmux_session as tmux_module
from pinky_daemon.command_runner import CommandResult, ContainerCommandRunner, LocalCommandRunner
from pinky_daemon.streaming_session import StreamingSessionConfig
from pinky_daemon.tmux_session import TmuxSession
from tests.isolated_policy_support import closure
from tests.isolated_policy_support import daemon as daemon
from tests.test_tmux_container_isolation import _FakeAgent, _FakeRegistry
from tests.test_tmux_session import _make_mock_tmux

pytestmark = pytest.mark.real_auth
MANAGED = "_pinkyManagedDeny"
NATIVES = {"SendMessage", "ListAgents"}
PATTERN = """Bash(python -c "print('a:b(*)')":*)"""
HAND_RULE = "Bash(manual:*)"


def _isolate_launch(session, tmp_path, monkeypatch, container):
    session._tmux = _make_mock_tmux()
    session._skip_wake_prompt_for_tests = True
    session._config.api_readiness = None
    monkeypatch.setattr(session, "_ensure_container_started", AsyncMock())
    monkeypatch.setattr(session, "_seed_container_claude_creds", lambda: None)
    monkeypatch.setattr(session, "_seed_container_home_creds", AsyncMock())
    monkeypatch.setattr(
        "pinky_daemon.tmux_session._seed_claude_trust_file",
        lambda *args: False,
    )
    if container:
        config = tmp_path / "container-config"
        config.mkdir()
        runner = MagicMock(spec=ContainerCommandRunner)

        async def execute_seed(argv, **kwargs):
            assert argv[:2] == ["python3", "-c"]
            result = subprocess.run(
                [sys.executable, *argv[1:]],
                env={"HOME": str(tmp_path), "CLAUDE_CONFIG_DIR": str(config)},
                capture_output=True,
                timeout=10,
            )
            assert result.returncode == 0, result.stderr.decode()
            return CommandResult(result.returncode, result.stdout, result.stderr)

        runner.run = AsyncMock(side_effect=execute_seed)
        path = config / "settings.json"
    else:
        runner = LocalCommandRunner()
        path = Path(session._config.working_dir) / ".claude" / "settings.json"
    monkeypatch.setattr(session, "_select_command_runner", lambda *args: runner)
    path.parent.mkdir(parents=True, exist_ok=True)
    return path


async def _launch(session):
    try:
        await session.connect()
    finally:
        await session.disconnect()


@pytest.mark.parametrize("container", [False, True], ids=["local", "container"])
@pytest.mark.parametrize("mode", ["off", "shadow", "enforce"])
async def test_stored_denies_reach_settings_and_refresh_removals(
    daemon,
    monkeypatch,
    tmp_path,
    container,
    mode,
):
    d = daemon(mode)
    monkeypatch.setenv("PINKY_CONTAINER_RUNTIME", "podman")
    d.agents.update(
        "tenant",
        runtime="claude_sdk",
        transport="tmux",
        isolation_mode="container" if container else "local",
        disallowed_tools=["Read", PATTERN],
    )
    assert d.agents.get("tenant").disallowed_tools == ["Read", PATTERN]
    session = await closure(d.app, "_prepare_streaming_session")("tenant")
    assert isinstance(session, TmuxSession)
    path = _isolate_launch(session, tmp_path, monkeypatch, container)
    path.write_text(
        json.dumps(
            {
                "theme": "dark",
                "permissions": {"deny": ["Read", HAND_RULE], "allow": ["Edit"]},
            }
        )
    )

    await _launch(session)

    settings = json.loads(path.read_text())
    denied = settings["permissions"]["deny"]
    assert PATTERN in denied
    assert set(session._config.disallowed_tools) <= set(denied)
    assert {"mcp__pinky-self__restart_daemon", "mcp__pinky-self__add_skill"} <= set(denied)
    assert NATIVES <= set(denied)
    assert PATTERN in settings[MANAGED]
    assert "Read" not in settings[MANAGED] and HAND_RULE not in settings[MANAGED]
    assert settings["permissions"]["allow"] == ["Edit"] and settings["theme"] == "dark"
    project_settings = Path(session._config.working_dir) / ".claude" / "settings.json"
    project_denies = json.loads(project_settings.read_text())["permissions"]["deny"]
    assert set(session._config.disallowed_tools) | NATIVES <= set(project_denies)
    original = (path.read_bytes(), path.stat().st_mtime_ns, path.stat().st_ino)

    await _launch(session)

    assert (path.read_bytes(), path.stat().st_mtime_ns, path.stat().st_ino) == original
    d.agents.update("tenant", disallowed_tools=[])
    d.app.state._refresh_streaming_launch_config("tenant", session)

    await _launch(session)

    settings = json.loads(path.read_text())
    denied = settings["permissions"]["deny"]
    assert PATTERN not in denied and PATTERN not in settings[MANAGED]
    assert PATTERN not in json.loads(project_settings.read_text())["permissions"]["deny"]
    assert {"Read", HAND_RULE} <= set(denied)
    assert set(session._config.disallowed_tools) <= set(denied)
    assert NATIVES <= set(denied)
    assert {"mcp__pinky-self__restart_daemon", "mcp__pinky-self__add_skill"} <= set(denied)
    assert settings["permissions"]["allow"] == ["Edit"] and settings["theme"] == "dark"


@pytest.fixture
def seed_session(tmp_path, monkeypatch, request):
    container = request.param
    monkeypatch.setenv("PINKY_CONTAINER_RUNTIME", "podman")
    work = tmp_path / "project"
    work.mkdir()
    registry = _FakeRegistry(
        _FakeAgent(
            "sample",
            "container" if container else "local",
            working_dir=str(work),
        )
    )
    session = TmuxSession(
        StreamingSessionConfig(agent_name="sample", working_dir=str(work)),
        registry=registry,
        tmux_control=_make_mock_tmux(),
    )
    path = _isolate_launch(session, tmp_path, monkeypatch, container)
    return session, path


@pytest.mark.parametrize("seed_session", [False, True], indirect=True, ids=["local", "container"])
@pytest.mark.parametrize(
    "initial",
    [
        "invalid json",
        [],
        {"theme": "dark", "permissions": None},
        {"theme": "dark", "permissions": []},
        {"theme": "dark", "permissions": {"deny": None, "allow": ["Edit"]}},
        {"theme": "dark", "permissions": {"deny": "Read"}},
        {"theme": "dark", "permissions": {"deny": {"Read": True}}},
    ],
)
async def test_seed_repairs_settings_shapes(seed_session, initial):
    session, path = seed_session
    session._config.disallowed_tools = ["Write", PATTERN]
    path.write_text(initial if isinstance(initial, str) else json.dumps(initial))

    await _launch(session)

    settings = json.loads(path.read_text())
    assert NATIVES | {"Write", PATTERN} <= set(settings["permissions"]["deny"])
    if isinstance(initial, dict):
        assert settings["theme"] == "dark"
        if isinstance(initial.get("permissions"), dict) and "allow" in initial["permissions"]:
            assert settings["permissions"]["allow"] == ["Edit"]


@pytest.mark.parametrize("seed_session", [False, True], indirect=True, ids=["local", "container"])
async def test_removal_retires_only_one_owned_occurrence(seed_session):
    session, path = seed_session
    path.write_text(
        json.dumps(
            {
                "permissions": {"deny": ["Read", "Write", "Write"]},
                MANAGED: ["Write"],
            }
        )
    )

    await _launch(session)

    settings = json.loads(path.read_text())
    assert settings["permissions"]["deny"].count("Write") == 1
    assert "Read" in settings["permissions"]["deny"]
    assert "Write" not in settings[MANAGED]
    assert NATIVES <= set(settings["permissions"]["deny"])


@pytest.mark.parametrize("seed_session", [False, True], indirect=True, ids=["local", "container"])
@pytest.mark.parametrize(
    "ownership", ["Read", {"Read": True}, [None, {"tool": "Read"}], ["Read", None]]
)
async def test_malformed_ownership_preserves_manual_rules(seed_session, ownership):
    session, path = seed_session
    path.write_text(json.dumps({"permissions": {"deny": ["Read"]}, MANAGED: ownership}))

    await _launch(session)

    settings = json.loads(path.read_text())
    assert "Read" in settings["permissions"]["deny"]
    assert "Read" not in settings[MANAGED]
    assert NATIVES <= set(settings["permissions"]["deny"])


@pytest.mark.parametrize("seed_session", [True], indirect=True, ids=["container"])
async def test_invalid_container_settings_still_disable_prompt(seed_session):
    session, path = seed_session
    session._config.disallowed_tools = ["Write", PATTERN]
    path.write_bytes(b'{"hooks": "\xff"}')

    await _launch(session)

    settings = json.loads(path.read_text())
    assert settings["skipDangerousModePermissionPrompt"] is True
    assert NATIVES | {"Write", PATTERN} <= set(settings["permissions"]["deny"])


@pytest.mark.parametrize("seed_session", [False, True], indirect=True, ids=["local", "container"])
@pytest.mark.parametrize(
    "original",
    [b'{"hooks": {"PreToolUse": [', b'{"hooks": "\xff"}'],
    ids=["invalid-json", "invalid-utf8"],
)
async def test_project_repair_preserves_original_bytes(seed_session, original, capsys):
    session, _ = seed_session
    session._config.disallowed_tools = ["Write", PATTERN]
    path = Path(session._config.working_dir) / ".claude" / "settings.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(original)

    await _launch(session)

    backups = list(path.parent.glob("settings.json.invalid-*"))
    assert len(backups) == 1 and not backups[0].is_symlink()
    assert backups[0].name.endswith("Z")
    assert backups[0].read_bytes() == original
    settings = json.loads(path.read_text())
    assert NATIVES | {"Write", PATTERN} <= set(settings["permissions"]["deny"])
    assert "WARN settings deny seed preserved invalid settings" in capsys.readouterr().err


def test_hook_sync_and_deny_seed_share_settings_lock(tmp_path, monkeypatch):
    assert tmux_module.claude_settings_update is registry_module.claude_settings_update
    registry = registry_module.AgentRegistry(db_path=str(tmp_path / "agents.db"))
    workspace = tmp_path / "workspace"
    try:
        registry.register("sample", working_dir=str(workspace))
        lock = MagicMock()
        monkeypatch.setattr(registry_module, "CLAUDE_SETTINGS_LOCK", lock)

        registry.ensure_workspace_hooks("sample")
        tmux_module._seed_claude_denied_tools("sample", str(workspace), ["Write"])

        assert lock.__enter__.call_count == lock.__exit__.call_count == 2
        settings = json.loads((workspace / ".claude" / "settings.json").read_text())
        assert settings["hooks"]["PreToolUse"]
        assert NATIVES | {"Write"} <= set(settings["permissions"]["deny"])
    finally:
        registry.close()


@pytest.mark.parametrize("seed_session", [False], indirect=True, ids=["local"])
async def test_failed_backup_preserves_settings_and_warns_nonfatally(
    seed_session, monkeypatch, capsys
):
    session, path = seed_session
    original = b'{"hooks": ['
    path.write_bytes(original)

    def fail_backup(*args, **kwargs):
        raise OSError("backup publication unavailable")

    monkeypatch.setattr(tmux_module, "replace_agent_bytes", fail_backup)

    await _launch(session)

    assert path.read_bytes() == original
    assert "WARN settings deny seed failed" in capsys.readouterr().err


def test_backup_publication_refuses_existing_leaf_symlink(tmp_path):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    outside = tmp_path / "manual.json"
    outside.write_bytes(b"preserved")
    backup = workspace / "settings.json.invalid-fixed"
    backup.symlink_to(outside)

    with pytest.raises(FileExistsError):
        registry_module.replace_agent_bytes(
            "sample", workspace, backup, b"original settings", create_only=True, nofollow=True
        )

    assert backup.is_symlink()
    assert outside.read_bytes() == b"preserved"
