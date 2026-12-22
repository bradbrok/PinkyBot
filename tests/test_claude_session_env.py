"""Shared Claude Code defaults reach every session launch path."""

from __future__ import annotations

import shlex
from unittest.mock import MagicMock

import claude_agent_sdk
import pytest

from pinky_daemon import claude_session_env, tmux_session
from pinky_daemon.codex_tmux_session import CodexTmuxSession
from pinky_daemon.sdk_runner import SDKRunner, SDKRunnerConfig
from pinky_daemon.streaming_session import StreamingSession, StreamingSessionConfig
from pinky_daemon.tmux_dream_runner import TmuxDreamConfig, TmuxDreamRunner
from pinky_daemon.tmux_session import TmuxSession

FILE_MENTIONS = "CLAUDE_CODE_DISABLE_FILE_MENTIONS"
CONCURRENT = "CLAUDE_CODE_MAX_CONCURRENT_SUBAGENTS"
DEPTH = "CLAUDE_CODE_MAX_SUBAGENT_SPAWN_DEPTH"
SUMMARIES = "CLAUDE_CODE_DISABLE_AGENT_PROGRESS_SUMMARIES"
ACCOUNT_DIALOG = "CLAUDE_CODE_DISABLE_ACCOUNT_DIALOG"
SHARED = {FILE_MENTIONS: "1", CONCURRENT: "6", DEPTH: "2", SUMMARIES: "1"}
PATHS = ("tmux", "streaming", "sdk_runner")
PROVIDERS = ({}, {"provider_url": "http://localhost:9/v1", "provider_key": "synthetic"})


@pytest.fixture(autouse=True)
def unset_operator_values(monkeypatch):
    for name in (*SHARED, ACCOUNT_DIALOG):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(claude_session_env, "_warned", set())


async def launch_env(path, tmp_path, monkeypatch, **provider):
    """The env a launch path hands to Claude Code, captured before any process starts."""
    if path == "tmux":
        config = StreamingSessionConfig(agent_name="sample", working_dir=str(tmp_path), **provider)
        return TmuxSession(config, tmux_control=MagicMock())._build_repl_env()

    captured = []

    class StopBeforeConnectError(Exception):
        pass

    if path == "streaming":
        def client(options):
            captured.append(options)
            raise StopBeforeConnectError

        monkeypatch.setattr(claude_agent_sdk, "ClaudeSDKClient", client)
        config = StreamingSessionConfig(agent_name="sample", working_dir=str(tmp_path), **provider)
        with pytest.raises(StopBeforeConnectError):
            await StreamingSession(config).connect()
    else:
        async def query(*, prompt, options):
            captured.append(options)
            return
            yield

        monkeypatch.setattr(claude_agent_sdk, "query", query)
        await SDKRunner(SDKRunnerConfig(working_dir=str(tmp_path), **provider)).run("synthetic")
    return captured[0].env


@pytest.mark.parametrize("provider", PROVIDERS, ids=("default", "custom-provider"))
@pytest.mark.parametrize("path", PATHS)
async def test_every_launch_path_carries_the_defaults(tmp_path, monkeypatch, path, provider):
    env = await launch_env(path, tmp_path, monkeypatch, **provider)
    assert {name: env.get(name) for name in SHARED} == SHARED
    # Only an unattended pane has a dialog to answer.
    assert env.get(ACCOUNT_DIALOG) == ("1" if path == "tmux" else None)


async def test_dream_pane_carries_the_defaults(tmp_path, monkeypatch):
    """The dream builder makes its own env, and its wrapper unsets names it does not carry."""
    monkeypatch.setenv(CONCURRENT, "11")
    launched = {}

    async def new_session(*, cwd, command, env, codex_headers=False):
        launched.update(command=command, env=env)
        raise RuntimeError("stop before a process starts")

    async def tmux(*args):
        return 0, ""

    runner = TmuxDreamRunner(TmuxDreamConfig(working_dir=str(tmp_path)), agent_name="sample")
    monkeypatch.setattr(runner, "_tmux", tmux)
    monkeypatch.setattr(runner, "_seed_trust", lambda project_dir: False)
    monkeypatch.setattr(runner._control, "new_session", new_session)
    await runner.run("synthetic")

    expected = {**SHARED, CONCURRENT: "11", ACCOUNT_DIALOG: "1"}
    assert {name: launched["env"].get(name) for name in expected} == expected
    assert not set(expected) & set(shlex.split(launched["command"]))


@pytest.mark.parametrize("path", PATHS)
async def test_operator_cannot_turn_file_mentions_back_on(tmp_path, monkeypatch, path):
    monkeypatch.setenv(FILE_MENTIONS, "0")
    env = await launch_env(path, tmp_path, monkeypatch)
    assert env[FILE_MENTIONS] == "1"


@pytest.mark.parametrize("path", PATHS)
async def test_valid_operator_values_win(tmp_path, monkeypatch, path):
    chosen = {CONCURRENT: "12", DEPTH: "1", SUMMARIES: "0"}
    for name, value in chosen.items():
        monkeypatch.setenv(name, value)
    env = await launch_env(path, tmp_path, monkeypatch)
    assert {name: env[name] for name in chosen} == chosen


@pytest.mark.parametrize("name,value", [
    *((name, value) for name in (CONCURRENT, DEPTH)
      for value in ("0", "-1", "1.5", "4x", "+3", "1e2", "\u0663")),
    (SUMMARIES, "maybe"),
    (SUMMARIES, "2"),
])
def test_junk_falls_back_with_one_log_line(monkeypatch, capsys, name, value):
    monkeypatch.setenv(name, value)
    for _ in range(3):
        assert claude_session_env.build_env()[name] == SHARED[name]
    lines = capsys.readouterr().err.splitlines()
    assert len(lines) == 1
    assert name in lines[0]


def test_junk_value_is_not_logged(monkeypatch, capsys):
    monkeypatch.setenv(DEPTH, "synthetic-misplaced-value")
    claude_session_env.build_env()
    assert "synthetic-misplaced-value" not in capsys.readouterr().err


@pytest.mark.parametrize("value", ["", "  "])
def test_blank_operator_value_means_unset(monkeypatch, capsys, value):
    for name in (CONCURRENT, DEPTH, SUMMARIES):
        monkeypatch.setenv(name, value)
    assert claude_session_env.build_env() == SHARED
    assert capsys.readouterr().err == ""


@pytest.mark.parametrize("value", ["1", "true", "YES", "on", "0", "False", "no", "off"])
def test_summaries_accept_documented_switch_values(monkeypatch, value):
    monkeypatch.setenv(SUMMARIES, value)
    assert claude_session_env.build_env()[SUMMARIES] == value


def test_pane_command_keeps_the_names(tmp_path):
    config = StreamingSessionConfig(agent_name="sample", working_dir=str(tmp_path))
    env = TmuxSession(config, tmux_control=MagicMock())._build_repl_env()
    names = {*SHARED, ACCOUNT_DIALOG}
    assert names <= tmux_session._CLAUDE_BUILDER_ENV_NAMES
    assert not names & set(shlex.split(tmux_session._claude_host_command("true", env)))


def test_codex_pane_env_is_unchanged(tmp_path):
    config = StreamingSessionConfig(agent_name="sample", working_dir=str(tmp_path))
    env = CodexTmuxSession(config, tmux_control=MagicMock())._build_repl_env()
    assert not {*SHARED, ACCOUNT_DIALOG} & env.keys()


@pytest.mark.parametrize("path", ["streaming", "sdk_runner"])
@pytest.mark.parametrize(
    ("url", "key", "expected_token"),
    [
        ("", "", None),
        ("", "fixture", ""),
        ("endpoint", "", "no-key-configured"),
        ("endpoint", "fixture", "fixture"),
    ],
    ids=["unchanged", "key-only", "url-only", "url-and-key"],
)
async def test_sdk_provider_credentials(tmp_path, monkeypatch, path, url, key, expected_token):
    inherited = {
        "ANTHROPIC_API_KEY": "parent-key",
        "ANTHROPIC_AUTH_TOKEN": "parent-token",
        "CLAUDE_CODE_OAUTH_TOKEN": "parent-login",
    }
    for name, value in inherited.items():
        monkeypatch.setenv(name, value)
    env = await launch_env(path, tmp_path, monkeypatch, provider_url=url, provider_key=key)
    if expected_token is None:
        assert not inherited.keys() & env.keys()
        assert "ANTHROPIC_BASE_URL" not in env
        return
    assert env.get("ANTHROPIC_BASE_URL", "") == url
    assert env["ANTHROPIC_API_KEY"] == key
    assert env["ANTHROPIC_AUTH_TOKEN"] == expected_token
    assert env["CLAUDE_CODE_OAUTH_TOKEN"] == ""
