"""Managed hooks retain file identity across workspace path spellings."""

from __future__ import annotations

import copy
import json
import shlex
from pathlib import Path

import pytest

from pinky_daemon import agent_registry
from pinky_daemon.agent_registry import AgentRegistry

_POLICY = "hook_tool_policy.py"
_EVENT_COUNTS = {
    "PreToolUse": 4,
    "PostToolUse": 1,
    "Stop": 2,
    "SessionStart": 1,
    "StopFailure": 1,
}


def _command(path: Path) -> str:
    return f"python3 {shlex.quote(str(path))} || true"


def _policy_command(path: Path) -> str:
    return (
        'if [ "${PINKY_TOOL_POLICY:-off}" = "off" ]; then exit 0; fi; '
        f"python3 {shlex.quote(str(path))} || exit 2"
    )


def _entry(path: Path, *, timeout: int = 17) -> dict:
    return {"type": "command", "command": _command(path), "timeout": timeout}


def _script(root: Path) -> Path:
    path = root / "workspace" / ".claude" / _POLICY
    path.parent.mkdir(parents=True)
    path.write_text("# isolated fixture\n")
    return path


def _installation(tmp_path: Path, *, space: bool = False):
    physical = tmp_path / ("physical path" if space else "physical")
    physical.mkdir()
    alias = tmp_path / ("linked path" if space else "linked")
    alias.symlink_to(physical, target_is_directory=True)
    directory = physical / "workspace"
    directory.mkdir()
    AgentRegistry._setup_hooks(directory, "sample")
    settings_path = directory / ".claude" / "settings.json"
    current = json.loads(settings_path.read_text())
    assert {
        event: sum(len(bucket["hooks"]) for bucket in buckets)
        for event, buckets in current["hooks"].items()
    } == _EVENT_COUNTS
    old = copy.deepcopy(current["hooks"])
    for buckets in old.values():
        for bucket in buckets:
            for hook in bucket["hooks"]:
                hook["command"] = hook["command"].replace(str(physical), str(alias))
    return directory, settings_path, current, old


@pytest.mark.parametrize("space", [False, True])
@pytest.mark.parametrize("separate_buckets", [False, True])
def test_all_nine_hooks_deduplicate_a_symlinked_workspace_parent(
    tmp_path,
    space,
    separate_buckets,
):
    directory, path, current, old = _installation(tmp_path, space=space)
    settings = copy.deepcopy(current)
    for event, buckets in settings["hooks"].items():
        if separate_buckets:
            buckets[:0] = old[event]
        else:
            buckets[0]["hooks"][:0] = old[event][0]["hooks"]
    path.write_text(json.dumps(settings))

    AgentRegistry._setup_hooks(directory, "sample")

    assert json.loads(path.read_text())["hooks"] == current["hooks"]


@pytest.mark.parametrize("space", [False, True])
def test_only_the_old_spelling_is_upgraded_in_place(tmp_path, space):
    directory, path, current, old = _installation(tmp_path, space=space)
    settings = copy.deepcopy(current)
    settings["hooks"] = old
    path.write_text(json.dumps(settings))

    AgentRegistry._setup_hooks(directory, "sample")

    assert json.loads(path.read_text())["hooks"] == current["hooks"]


@pytest.mark.parametrize("matcher", [".*", "*", "", None])
def test_the_match_all_copy_survives_instead_of_the_first_narrow_copy(tmp_path, matcher):
    script = _script(tmp_path)
    narrow = {"matcher": "Read", "hooks": [_entry(script)]}
    broad = {"hooks": [_entry(script)]}
    if matcher is not None:
        broad["matcher"] = matcher
    empty = {"matcher": "Never", "hooks": []}
    hooks = {"PreToolUse": [narrow, empty, broad]}
    command = _policy_command(script)

    assert AgentRegistry._merge_hook_into_event(
        hooks,
        "PreToolUse",
        needle=str(script),
        command=command,
        timeout=660,
    )

    assert hooks["PreToolUse"] == [empty, broad]
    assert broad["hooks"] == [{"type": "command", "command": command, "timeout": 660}]
    assert not AgentRegistry._merge_hook_into_event(
        hooks,
        "PreToolUse",
        needle=str(script),
        command=command,
        timeout=660,
    )


def test_copies_only_under_different_narrow_matchers_are_unchanged(tmp_path):
    script = _script(tmp_path)
    hooks = {
        "PreToolUse": [
            {"matcher": "Read", "hooks": [_entry(script)]},
            {"matcher": "Write", "hooks": [_entry(script)]},
        ]
    }
    before = copy.deepcopy(hooks)

    assert not AgentRegistry._merge_hook_into_event(
        hooks,
        "PreToolUse",
        needle=str(script),
        command=_policy_command(script),
        timeout=660,
    )
    assert hooks == before


def test_other_files_and_user_hooks_keep_their_content_and_order(tmp_path):
    script = _script(tmp_path / "owned")
    foreign = _script(tmp_path / "foreign")
    backup = script.with_suffix(".py.backup")
    backup.write_text("# different file\n")
    before_user = {"type": "command", "command": "user-before", "timeout": 5}
    middle_user = {"type": "command", "command": "user-between", "timeout": 7}
    after_user = {"type": "command", "command": "user-after", "timeout": 9}
    foreign_hook = _entry(foreign)
    backup_hook = _entry(backup)
    survivor = _entry(script)
    narrow = {"matcher": "Read", "hooks": [before_user, _entry(script)]}
    broad = {
        "matcher": ".*",
        "hooks": [
            survivor,
            middle_user,
            foreign_hook,
            backup_hook,
            _entry(script),
            after_user,
        ],
    }
    hooks = {"PreToolUse": [narrow, broad]}
    preserved = copy.deepcopy([before_user, middle_user, foreign_hook, backup_hook, after_user])

    assert AgentRegistry._merge_hook_into_event(
        hooks,
        "PreToolUse",
        needle=str(script),
        command=_policy_command(script),
        timeout=660,
    )

    assert narrow["hooks"] == [before_user]
    assert broad["hooks"] == [survivor, middle_user, foreign_hook, backup_hook, after_user]
    assert [before_user, middle_user, foreign_hook, backup_hook, after_user] == preserved


def test_a_script_path_used_as_user_command_data_is_not_a_script_token(tmp_path):
    script = _script(tmp_path)
    user = {"type": "command", "command": f"printf '%s' {shlex.quote(str(script))}"}
    command = _policy_command(script)
    managed = {"type": "command", "command": command, "timeout": 660}
    hooks = {"PreToolUse": [{"matcher": ".*", "hooks": [user, managed]}]}
    before = copy.deepcopy(hooks)

    assert not AgentRegistry._merge_hook_into_event(
        hooks,
        "PreToolUse",
        needle=str(script),
        command=command,
        timeout=660,
    )
    assert hooks == before


def test_dead_copy_is_removed_but_missing_foreign_paths_are_preserved(tmp_path):
    script = _script(tmp_path / "current")
    dead = tmp_path / "obsolete" / "workspace" / ".claude" / _POLICY
    foreign = tmp_path / "obsolete" / "other-workspace" / ".claude" / _POLICY
    wrong_directory = tmp_path / "obsolete" / "workspace" / "custom" / _POLICY
    foreign_hook = _entry(foreign)
    custom_hook = _entry(wrong_directory)
    command = _policy_command(script)
    managed = {"type": "command", "command": command, "timeout": 660}
    hooks = {
        "PreToolUse": [
            {"matcher": ".*", "hooks": [managed, _entry(dead), foreign_hook, custom_hook]},
        ]
    }

    assert AgentRegistry._merge_hook_into_event(
        hooks,
        "PreToolUse",
        needle=str(script),
        command=command,
        timeout=660,
    )
    assert hooks["PreToolUse"][0]["hooks"] == [managed, foreign_hook, custom_hook]


def test_unparseable_commands_keep_the_text_match_fallback(tmp_path):
    script = _script(tmp_path)
    malformed = {"type": "command", "command": f"python3 {script} 'unterminated"}
    hooks = {
        "PreToolUse": [
            {
                "matcher": ".*",
                "hooks": [
                    copy.deepcopy(malformed),
                    copy.deepcopy(malformed),
                ],
            }
        ]
    }
    command = _policy_command(script)

    assert AgentRegistry._merge_hook_into_event(
        hooks,
        "PreToolUse",
        needle=str(script),
        command=command,
        timeout=660,
    )
    assert hooks["PreToolUse"][0]["hooks"] == [
        {"type": "command", "command": command, "timeout": 660},
    ]
    assert not AgentRegistry._merge_hook_into_event(
        hooks,
        "PreToolUse",
        needle=str(script),
        command=command,
        timeout=660,
    )


def test_policy_is_preserved_through_one_atomic_write_and_a_no_write_second_run(
    tmp_path,
    monkeypatch,
):
    directory, path, current, old = _installation(tmp_path, space=True)
    settings = copy.deepcopy(current)
    for event, buckets in settings["hooks"].items():
        buckets[0]["hooks"][:0] = old[event][0]["hooks"]
    dead = tmp_path / "obsolete" / "workspace" / ".claude" / _POLICY
    settings["hooks"]["PreToolUse"][0]["hooks"].append(_entry(dead))
    path.write_text(json.dumps(settings))
    publishes = []
    replacements = []
    original_publish = agent_registry.replace_agent_text
    original_replace = agent_registry.os.replace

    def assert_policy(data):
        policies = [
            hook
            for bucket in data["hooks"]["PreToolUse"]
            for hook in bucket["hooks"]
            if _POLICY in hook["command"]
        ]
        assert policies, "a settings file without policy must never be published"
        return policies

    def observe_publish(name, workspace, target, content, **kwargs):
        if Path(target) == path:
            assert agent_registry.CLAUDE_SETTINGS_LOCK.locked()
            assert_policy(json.loads(path.read_text()))
            policies = assert_policy(json.loads(content))
            assert len(policies) == 1
            assert policies[0]["timeout"] == agent_registry.TOOL_POLICY_HOOK_TIMEOUT_SEC
            assert policies[0]["command"].endswith(" || exit 2")
            publishes.append(content)
        return original_publish(name, workspace, target, content, **kwargs)

    def observe_replace(source, target):
        if Path(target) == path:
            assert agent_registry.CLAUDE_SETTINGS_LOCK.locked()
            assert_policy(json.loads(path.read_text()))
            assert_policy(json.loads(Path(source).read_text()))
            replacements.append(target)
        return original_replace(source, target)

    monkeypatch.setattr(agent_registry, "replace_agent_text", observe_publish)
    monkeypatch.setattr(agent_registry.os, "replace", observe_replace)

    AgentRegistry._setup_hooks(directory, "sample")

    assert len(publishes) == len(replacements) == 1
    assert json.loads(path.read_text())["hooks"] == current["hooks"]
    content = path.read_bytes()
    mtime = path.stat().st_mtime_ns
    AgentRegistry._setup_hooks(directory, "sample")
    assert path.read_bytes() == content
    assert path.stat().st_mtime_ns == mtime
    assert len(publishes) == len(replacements) == 1
