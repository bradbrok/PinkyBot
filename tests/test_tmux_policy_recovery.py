"""Fresh processes refresh policy without blocking asynchronous lifecycle work."""

import asyncio
import json
import threading
import time
from pathlib import Path

import pytest

from pinky_daemon import agent_registry as registry_module
from pinky_daemon import tmux_session as tmux_module
from pinky_daemon.isolated_policy import GATE_TOOL_NAMES
from pinky_daemon.transport_state import SessionState
from tests.isolated_policy_support import closure
from tests.isolated_policy_support import daemon as daemon
from tests.test_tmux_disallowed_tools import _isolate_launch

pytestmark = pytest.mark.real_auth


async def _prepare(d, tmp_path, monkeypatch, *, container=False, stored=()):
    monkeypatch.setenv("PINKY_CONTAINER_RUNTIME", "podman")
    d.agents.update(
        "tenant",
        runtime="claude_sdk",
        transport="tmux",
        isolation_mode="container" if container else "local",
        disallowed_tools=list(stored),
    )
    session = await closure(d.app, "_prepare_streaming_session")("tenant")
    return session, _isolate_launch(session, tmp_path, monkeypatch, container)


@pytest.mark.parametrize("container", [False, True], ids=["local", "container"])
@pytest.mark.parametrize("change", ["add", "remove"])
@pytest.mark.parametrize("recovery", ["restart", "reconnect"])
async def test_internal_recovery_reloads_stored_policy(
    daemon, tmp_path, monkeypatch, container, change, recovery
):
    d = daemon("off")
    initial = ["Read"] if change == "remove" else []
    updated = [] if change == "remove" else ["Read"]
    session, path = await _prepare(d, tmp_path, monkeypatch, container=container, stored=initial)
    monkeypatch.setattr(tmux_module, "_RECONNECT_BACKOFF", (0,))
    try:
        await session.connect()
        unchanged = tuple(
            getattr(session._config, name)
            for name in (
                "model",
                "provider_url",
                "provider_key",
                "thinking_effort",
            )
        )
        d.agents.update(
            "tenant",
            disallowed_tools=updated,
            model="claude-haiku-4-5",
            thinking_effort="high",
        )
        if recovery == "restart":
            assert await session.force_restart(bypass_guard=True) is True
        else:
            await session.disconnect()
            await session._reconnect_attempts()
            assert session.state == SessionState.CONNECTED
        assert (
            tuple(
                getattr(session._config, name)
                for name in (
                    "model",
                    "provider_url",
                    "provider_key",
                    "thinking_effort",
                )
            )
            == unchanged
        )
        denied = json.loads(path.read_text())["permissions"]["deny"]
        assert ("Read" in denied) == ("Read" in updated)
        project = Path(session._config.working_dir) / ".claude" / "settings.json"
        assert ("Read" in json.loads(project.read_text())["permissions"]["deny"]) == (
            "Read" in updated
        )
    finally:
        await session.disconnect()


@pytest.mark.parametrize("container", [False, True], ids=["local", "container"])
async def test_internal_restart_recomputes_revoked_skill_gates(
    daemon, tmp_path, monkeypatch, container
):
    d = daemon("off")
    d.skills.register("research", description="Fixture entitlement")
    d.skills.assign_to_agent("tenant", "research")
    session, path = await _prepare(d, tmp_path, monkeypatch, container=container)
    gated = {f"mcp__pinky-self__{tool}" for tool in GATE_TOOL_NAMES["research"]}
    try:
        await session.connect()
        assert not gated.intersection(json.loads(path.read_text())["permissions"]["deny"])
        assert d.skills.remove_from_agent("tenant", "research")

        assert await session.force_restart(bypass_guard=True) is True

        assert gated <= set(json.loads(path.read_text())["permissions"]["deny"])
    finally:
        await session.disconnect()


@pytest.mark.parametrize(
    "error", [RuntimeError("missing or disabled"), OSError("registry unavailable")]
)
async def test_failed_policy_refresh_keeps_cached_denies(
    daemon, tmp_path, monkeypatch, capsys, error
):
    d = daemon("off")
    session, path = await _prepare(d, tmp_path, monkeypatch, stored=["Read"])
    try:
        await session.connect()
        cached = session._config.disallowed_tools.copy()

        def fail_refresh():
            raise error

        session._config.disallowed_tools_refresh = fail_refresh
        capsys.readouterr()

        assert await session.force_restart(bypass_guard=True) is True

        assert session._config.disallowed_tools == cached
        assert set(cached) <= set(json.loads(path.read_text())["permissions"]["deny"])
        assert capsys.readouterr().err.count("WARN settings deny policy refresh failed") == 1
    finally:
        await session.disconnect()


@pytest.mark.parametrize("operation", ["spawn", "prepare"])
async def test_contended_settings_lock_keeps_event_loop_responsive(
    daemon, tmp_path, monkeypatch, operation
):
    d = daemon("off")
    session, path = await _prepare(d, tmp_path, monkeypatch, stored=["Read"])
    project = Path(session._config.working_dir)
    path.write_text("{}")
    entered, release = threading.Event(), threading.Event()
    fallback_used = threading.Event()
    errors, observed = [], []
    original_publish = registry_module.replace_agent_text

    def slow_publish(*args, **kwargs):
        if Path(args[2]) == path:
            entered.set()
            assert release.wait(5)
        return original_publish(*args, **kwargs)

    monkeypatch.setattr(registry_module, "replace_agent_text", slow_publish)
    folder = project / ".claude"
    kwargs = {"agent_dir": project, "agent_name": "tenant"}
    for name in (
        "working_path",
        "idle_path",
        "verify_effort_path",
        "tmux_wake_path",
        "tmux_session_start_path",
        "tmux_pre_tool_path",
        "tmux_post_tool_path",
        "tmux_stop_failure_path",
    ):
        kwargs[name] = folder / (name + ".py")

    def holder():
        try:
            registry_module.AgentRegistry._sync_hooks_settings(path, **kwargs)
        except BaseException as exc:
            errors.append(exc)

    writer = threading.Thread(target=holder)
    loop = asyncio.get_running_loop()
    started = time.monotonic()

    def responsive_callback():
        observed.append((time.monotonic() - started, not fallback_used.is_set()))
        release.set()

    if operation == "spawn":
        original = tmux_module._seed_claude_denied_tools

        def checked_seed(*args, **kwargs):
            loop.call_soon_threadsafe(responsive_callback)
            return original(*args, **kwargs)

        monkeypatch.setattr(tmux_module, "_seed_claude_denied_tools", checked_seed)
    else:
        original = d.agents.ensure_workspace_hooks

        def checked_hooks(*args, **kwargs):
            loop.call_soon_threadsafe(responsive_callback)
            return original(*args, **kwargs)

        monkeypatch.setattr(d.agents, "ensure_workspace_hooks", checked_hooks)

    def fallback():
        fallback_used.set()
        release.set()

    timer = threading.Timer(1, fallback)
    writer.start()
    try:
        assert await asyncio.to_thread(entered.wait, 2)
        timer.start()
        if operation == "spawn":
            await session.connect()
        else:
            assert await closure(d.app, "_prepare_streaming_session")("tenant") is not None
        await asyncio.sleep(0)
        assert observed and observed[0][1], "The settings lock blocked the event loop"
    finally:
        release.set()
        timer.cancel()
        await asyncio.to_thread(writer.join, 5)
        if timer.ident is not None:
            await asyncio.to_thread(timer.join, 5)
        await session.disconnect()
    assert not writer.is_alive() and not timer.is_alive() and not errors
