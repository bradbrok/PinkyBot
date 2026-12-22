"""Dedicated login checks must only ever spawn the test executable."""

import asyncio
import json
import os
import pwd
import subprocess
import sys
import threading
import time
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from fastapi.testclient import TestClient

from pinky_daemon.agent_registry import AgentRegistry
from pinky_daemon.api import create_api

PRIVATE = "private-field-marker"


@pytest.fixture
def fake_cli(tmp_path, monkeypatch):
    binary = tmp_path / "claude"
    binary.write_text(f"#!{sys.executable}\n" + """
import os
import signal
import sys
import time
from pathlib import Path

root = Path(__file__).parent
config = Path(os.environ["CLAUDE_CONFIG_DIR"])
assert sys.argv[1:] == ["auth", "status", "--json"]
assert sys.stdin.read() == ""
assert not any(k.startswith("ANTHROPIC_") for k in os.environ)
assert "CLAUDE_CODE_OAUTH_TOKEN" not in os.environ
assert config.name == ".claude-local" and config.parent.parent == root
with (root / "calls").open("a") as f:
    print(config.parent.name, file=f)
lock = root / "active"
lock.mkdir()
try:
    print("private-field-marker", file=sys.stderr)
    if not os.environ.get("USER"):
        print('{"loggedIn":false,"authMethod":"none"}')
        sys.exit(1)
    assert os.environ["USER"] == "test-user"
    if (root / "slow").exists():
        def stop(*args):
            (root / "terminated").touch()
            sys.exit(1)
        signal.signal(signal.SIGTERM, stop)
        print("private-field-marker", flush=True)
        time.sleep(15)
    sys.stdout.buffer.write((root / "reply").read_bytes())
    if (root / "fail").exists():
        sys.exit(1)
finally:
    lock.rmdir()
""")
    binary.chmod(0o700)
    monkeypatch.setenv("PATH", str(tmp_path) + os.pathsep + os.environ["PATH"])
    monkeypatch.setenv("USER", "test-user")
    monkeypatch.setenv("LOGNAME", "different-user")
    monkeypatch.setenv("ANTHROPIC_UNRELATED", "test")
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", "test")
    return tmp_path


def reply(root, expires):
    status = {
        "loggedIn": True, "authMethod": "claude.ai", "loginExpiresAt": expires,
        "email": PRIVATE, "orgName": PRIVATE,
    }
    (root / "reply").write_text(json.dumps(status))


def register(agents, root, name="test-agent", **options):
    options.setdefault("dedicated_config_dir", True)
    return agents.register(name, working_dir=str(root / name), **options)


def assert_settings_private(registry):
    for key, value in registry._db.execute("SELECT key,value FROM system_settings"):
        assert PRIVATE not in str((key, value))


def test_background_check_reaches_health_and_watchdog(fake_cli, caplog, stub_sdk_transport):
    root = fake_cli
    expires = (datetime.now(UTC) + timedelta(days=20)).isoformat()
    reply(root, expires)
    app = create_api(db_path=str(root / "memory.db"))
    register(app.state.agents, root)
    register(app.state.agents, root, "shared", dedicated_config_dir=False)
    with TestClient(app) as client:
        deadline = time.monotonic() + 3
        while True:
            health = client.get("/agents/test-agent/health").json()
            if health.get("login_expires_at") or time.monotonic() >= deadline:
                break
            time.sleep(0.05)
        assert health.get("login_expires_at") == expires
        assert not client.get("/agents/shared/health").json().get("login_expires_at")
        watchdog = client.get("/admin/watchdog").json()
        assert watchdog["auth_status"]["status"] == "ok"
        assert watchdog["login_expires_at"] == {"test-agent": expires}
        assert PRIVATE not in str((health, watchdog))
    assert (root / "calls").read_text().splitlines() == ["test-agent"]
    assert PRIVATE not in caplog.text
    assert app.state.login_expiry_task.done()


@pytest.fixture
def scenario(fake_cli):
    from pinky_daemon.login_expiry import LoginExpiryMonitor

    root = fake_cli
    db = str(root / "registry.db")
    registry = AgentRegistry(db_path=db)
    registry.set_owner_profile({"timezone": "America/New_York"})
    registry.set_setting("operator_chat_id", "123")
    registry.set_setting("operator_platform", "slack")
    agent = register(registry, root, "test-agent")
    s = SimpleNamespace(
        root=root, now=datetime(2026, 3, 7, 23, tzinfo=UTC), agent=agent,
        send=AsyncMock(return_value={"sent": True}), registry=registry,
    )

    def monitor():
        return LoginExpiryMonitor(s.registry, s.send, clock=lambda: s.now)

    s.monitor = monitor
    yield s
    s.registry.close()


@pytest.mark.parametrize("inherited", [True, False])
async def test_probe_supplies_keychain_user(scenario, monkeypatch, inherited):
    s = scenario
    if not inherited:
        monkeypatch.delenv("USER")
    lookup = Mock(return_value=SimpleNamespace(pw_name="test-user"))
    monkeypatch.setattr(pwd, "getpwuid", lookup)
    end = (s.now + timedelta(days=20)).isoformat()
    reply(s.root, end)
    await s.monitor().check()
    assert s.monitor().expires_at(s.agent) == end
    if inherited:
        lookup.assert_not_called()
    else:
        lookup.assert_called_once_with(os.getuid())


async def test_logged_out_exit_one_clears_cached_expiry(scenario, caplog):
    from pinky_daemon.login_expiry import _SETTING, _login_scope

    s = scenario
    end = (s.now + timedelta(days=1)).isoformat()
    state = {"scope": _login_scope(s.agent), "expires_at": end}
    s.registry.set_agent_setting(s.agent.name, _SETTING, json.dumps(state))
    assert s.monitor().expires_at(s.agent) == end
    (s.root / "reply").write_text('{"loggedIn":false,"authMethod":"none"}')
    (s.root / "fail").touch()
    await s.monitor().check()
    assert s.monitor().expires_at(s.agent) is None
    s.send.assert_not_awaited()
    assert PRIVATE not in caplog.text
    assert_settings_private(s.registry)


async def test_owner_day_restart_and_single_final_notice(scenario, caplog):
    s = scenario
    end = s.now + timedelta(days=7)
    reply(s.root, end.isoformat().replace("+00:00", "Z"))
    m = s.monitor()
    await m.check()
    s.send.assert_awaited_once()
    name, platform, chat, body = s.send.await_args.args
    assert (name, platform, chat) == (s.agent.name, "slack", "123")
    assert name in body and "2026-03-14 19:00 EDT" in body
    assert f"CLAUDE_CONFIG_DIR={s.agent.working_dir}/.claude-local claude auth login" in body
    assert "restart" in body.lower()
    assert m.expires_at(s.agent) == end.isoformat()
    assert PRIVATE not in str(s.send.await_args)
    assert_settings_private(s.registry)

    s.registry.close()
    s.registry = AgentRegistry(db_path=str(s.root / "registry.db"))
    s.now += timedelta(hours=3)  # UTC date changed, owner date stayed the same.
    await s.monitor().check()
    assert s.send.await_count == 1
    assert len((s.root / "calls").read_text().splitlines()) == 1
    s.now = datetime(2026, 3, 8, 5, 10, tzinfo=UTC)  # 00:10 EST
    await s.monitor().check()
    assert len((s.root / "calls").read_text().splitlines()) == 2
    assert s.send.await_count == 1
    s.now = datetime(2026, 3, 8, 12, 59, tzinfo=UTC)  # 08:59 EDT
    await s.monitor().check()
    assert s.send.await_count == 1
    s.now += timedelta(minutes=1)
    await s.monitor().check()
    assert s.send.await_count == 2
    assert "expires" in s.send.await_args.args[-1]
    s.now += timedelta(minutes=15)
    await s.monitor().check()
    assert s.send.await_count == 2
    assert len((s.root / "calls").read_text().splitlines()) == 2
    s.now = end - timedelta(minutes=1)
    await s.monitor().check()
    assert s.send.await_count == 3
    s.now = end
    await s.monitor().check()
    assert "expired" in s.send.await_args.args[-1]
    assert s.send.await_count == 4
    assert len((s.root / "calls").read_text().splitlines()) == 3
    for days in (0, 1, 5):
        s.now = end + timedelta(days=days)
        await s.monitor().check()
    assert s.send.await_count == 4
    assert PRIVATE not in caplog.text


async def test_overnight_expiry_is_reported_on_the_next_check(scenario):
    s = scenario
    end = datetime(2026, 3, 8, 7, tzinfo=UTC)  # 03:00 EDT
    reply(s.root, end.isoformat())
    s.now = end - timedelta(minutes=5)
    await s.monitor().check()
    s.send.assert_not_awaited()
    s.now += timedelta(minutes=15)
    await s.monitor().check()
    s.send.assert_awaited_once()
    assert "expired on 2026-03-08 03:00 EDT" in s.send.await_args.args[-1]
    s.now += timedelta(hours=6)
    await s.monitor().check()
    s.send.assert_awaited_once()
    assert len((s.root / "calls").read_text().splitlines()) == 1


@pytest.mark.parametrize("failure", [
    "timeout", "exit-1", "broken-json", "bad-status", "bad-method", "bad-date",
])
async def test_failed_probe_keeps_cached_expiry_and_morning_warning(
    scenario, failure, monkeypatch, caplog,
):
    from pinky_daemon import login_expiry

    s = scenario
    end = (s.now + timedelta(days=7, hours=1)).isoformat()
    reply(s.root, end)
    await s.monitor().check()
    s.send.assert_not_awaited()

    if failure == "timeout":
        monkeypatch.setattr(login_expiry, "PROBE_TIMEOUT", 1)
        (s.root / "slow").touch()
    elif failure == "exit-1":
        reply(s.root, (s.now + timedelta(days=45)).isoformat())
        (s.root / "fail").touch()
    elif failure == "broken-json":
        (s.root / "reply").write_text("{" + PRIVATE)
    elif failure == "bad-status":
        (s.root / "reply").write_text('{"loggedIn":"false"}')
    elif failure == "bad-method":
        (s.root / "reply").write_text('{"loggedIn":true,"authMethod":[]}')
    else:
        reply(s.root, PRIVATE)

    s.now = datetime(2026, 3, 8, 5, 10, tzinfo=UTC)  # 00:10 EST
    await s.monitor().check()
    assert s.monitor().expires_at(s.agent) == end
    s.send.assert_not_awaited()
    s.now = datetime(2026, 3, 8, 13, tzinfo=UTC)  # 09:00 EDT
    await s.monitor().check()
    s.send.assert_awaited_once()
    assert "expires on 2026-03-14 20:00 EDT" in s.send.await_args.args[-1]
    assert len((s.root / "calls").read_text().splitlines()) == 2
    assert PRIVATE not in caplog.text
    assert_settings_private(s.registry)


@pytest.mark.parametrize("status", [
    {"loggedIn": False},
    {"loggedIn": True},
    {"loggedIn": True, "authMethod": "api_key", "loginExpiresAt": "2026-03-10T00:00:00Z"},
    {"loggedIn": True, "authMethod": "claude.ai"},
    {"loggedIn": True, "authMethod": "claude.ai", "loginExpiresAt": None},
])
async def test_definitive_no_expiry_clears_cached_date(scenario, status):
    s = scenario
    end = (s.now + timedelta(days=7, hours=1)).isoformat()
    reply(s.root, end)
    await s.monitor().check()
    assert s.monitor().expires_at(s.agent) == end
    (s.root / "reply").write_text(json.dumps(status))
    s.now += timedelta(days=1)
    await s.monitor().check()
    assert s.monitor().expires_at(s.agent) is None
    s.send.assert_not_awaited()


async def test_window_boundary_and_renewal(scenario):
    s = scenario
    end = s.now + timedelta(days=7, seconds=1)
    reply(s.root, end.isoformat())
    m = s.monitor()
    await m.check()
    assert m.expires_at(s.agent) == end.isoformat()
    s.send.assert_not_awaited()
    s.now += timedelta(seconds=1)
    await m.check()
    s.send.assert_awaited_once()
    s.now += timedelta(days=1)
    renewed = s.now + timedelta(days=45)
    reply(s.root, renewed.isoformat())
    await m.check()
    assert m.expires_at(s.agent) == renewed.isoformat()
    s.send.assert_awaited_once()


@pytest.mark.parametrize("bad", [
    {"loggedIn": False}, {"loggedIn": "true"}, {"authMethod": "api_key"},
    {"authMethod": PRIVATE}, {"loginExpiresAt": None}, {"loginExpiresAt": PRIVATE},
    {"loginExpiresAt": "2026-03-08"}, {"loginExpiresAt": {"value": PRIVATE}},
    "old", "failed", "malformed", "non-utf8", "not-installed",
])
async def test_unsupported_or_private_result_is_silent(scenario, bad, caplog, monkeypatch):
    s = scenario
    caplog.set_level("DEBUG")
    reply(s.root, (s.now + timedelta(days=1)).isoformat())
    if isinstance(bad, dict):
        data = json.loads((s.root / "reply").read_text())
        (s.root / "reply").write_text(json.dumps({**data, **bad}))
    elif bad == "old":
        (s.root / "reply").write_text('{"loggedIn":true,"authMethod":"claude.ai"}')
    elif bad == "failed":
        (s.root / "fail").touch()
    elif bad == "malformed":
        (s.root / "reply").write_text("{" + PRIVATE)
    elif bad == "non-utf8":
        (s.root / "reply").write_bytes(b"\xff" + PRIVATE.encode())
    else:
        (s.root / "claude").unlink()
        monkeypatch.setenv("PATH", str(s.root))
    m = s.monitor()
    await m.check()
    await m.check()
    assert m.expires_at(s.agent) is None
    s.send.assert_not_awaited()
    assert PRIVATE not in caplog.text
    assert_settings_private(s.registry)


async def test_serial_off_loop_and_skips_other_agents(scenario, monkeypatch):
    s = scenario
    for i, options in enumerate((
        {"dedicated_config_dir": False}, {"enabled": False}, {"runtime": "codex_cli"},
        {"runtime": "opencode"}, {"provider_url": "custom"}, {"provider_key": "override"},
        {"isolation_mode": "container"}, {"isolation_mode": "unix_user"},
    )):
        register(s.registry, s.root, f"skip-{i}", **options)
    register(s.registry, s.root, "second")
    reply(s.root, (s.now + timedelta(days=1)).isoformat())
    main = threading.get_ident()
    real_popen = subprocess.Popen
    threads = []

    def record(*args, **kwargs):
        if args[0][0] == "claude":
            threads.append(threading.get_ident())
        return real_popen(*args, **kwargs)

    monkeypatch.setattr(subprocess, "Popen", record)
    m = s.monitor()
    await asyncio.gather(m.check(), m.check())
    assert len(threads) == 2 and main not in threads
    assert (s.root / "calls").read_text().splitlines() == ["second", "test-agent"]
    assert s.send.await_count == 2
    s.registry.update(s.agent.name, dedicated_config_dir=False)
    assert m.expires_at(s.registry.get(s.agent.name)) is None


@pytest.mark.parametrize("failure", [RuntimeError("delivery unavailable"), {"sent": False}])
async def test_delivery_retry_without_second_cli(scenario, failure):
    s = scenario
    reply(s.root, s.now.isoformat())
    s.send.side_effect = [failure, {"sent": True}]
    for _ in range(3):
        await s.monitor().check()
    assert s.send.await_count == 2
    assert len((s.root / "calls").read_text().splitlines()) == 1


async def test_timeout_terminates_gently_and_discards_partial_output(scenario, monkeypatch, caplog):
    from pinky_daemon import login_expiry

    s = scenario
    (s.root / "slow").touch()
    assert login_expiry.PROBE_TIMEOUT == 30
    monkeypatch.setattr(login_expiry, "PROBE_TIMEOUT", 1)
    m = s.monitor()
    await asyncio.wait_for(m.check(), 5)
    assert (s.root / "terminated").is_file()
    assert m.expires_at(s.agent) is None
    s.send.assert_not_awaited()
    assert PRIVATE not in caplog.text


async def test_recheck_eligibility_after_probe(scenario, monkeypatch):
    s = scenario
    reply(s.root, s.now.isoformat())
    m = s.monitor()
    original = m._probe

    def disable_during_probe(directory):
        end = original(directory)
        s.registry.update(s.agent.name, enabled=False)
        return end

    monkeypatch.setattr(m, "_probe", disable_during_probe)
    await m.check()
    assert m.expires_at(s.agent) is None
    s.send.assert_not_awaited()


async def test_moved_workspace_does_not_inherit_another_login(scenario):
    s = scenario
    reply(s.root, s.now.isoformat())
    m = s.monitor()
    await m.check()
    new_dir = s.root / "new directory"
    moved = s.registry.register(s.agent.name, working_dir=str(new_dir))
    assert moved.dedicated_config_dir
    assert m.expires_at(moved) is None
    s.now += timedelta(days=1)
    reply(s.root, (s.now + timedelta(days=1)).isoformat())
    await m.check()
    assert (
        f"CLAUDE_CONFIG_DIR='{new_dir}/.claude-local' claude auth login"
        in s.send.await_args.args[-1]
    )


async def test_missing_operator_can_retry_cached_notice(scenario):
    s = scenario
    reply(s.root, s.now.isoformat())
    s.registry.set_setting("operator_chat_id", "")
    m = s.monitor()
    await m.check()
    s.send.assert_not_awaited()
    s.registry.set_setting("operator_chat_id", "456")
    await m.check()
    assert s.send.await_args.args[2] == "456"
    assert len((s.root / "calls").read_text().splitlines()) == 1


async def test_busy_cli_is_never_killed_or_overlapped(scenario, monkeypatch, caplog):
    s = scenario
    register(s.registry, s.root, "second")
    busy = Mock()
    release = threading.Event()
    started = threading.Event()

    def wait(timeout=None):
        if timeout is not None:
            raise subprocess.TimeoutExpired("claude", timeout, output=PRIVATE.encode())
        started.set()
        release.wait(5)
        return b"", None

    busy.communicate.side_effect = wait
    spawn = Mock(return_value=busy)
    monkeypatch.setattr(subprocess, "Popen", spawn)
    m = s.monitor()
    try:
        await m.check()
        assert started.wait(1)
        busy.terminate.assert_called_once()
        busy.kill.assert_not_called()
        spawn.assert_called_once()
        s.send.assert_not_awaited()
        assert PRIVATE not in caplog.text
    finally:
        release.set()
