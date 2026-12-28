"""Compare a compiled prompt's equipped list with the live catalog at wake time."""

from __future__ import annotations

import os
import stat
from pathlib import Path

from pinky_daemon.agent_registry import Agent, resolve_agent_path
from pinky_daemon.codex_home import codex_home_for, per_agent_codex_home_enabled, shared_codex_home
from pinky_daemon.sessions import resolved_runtime
from pinky_daemon.skill_loader import _CONSECUTIVE_HYPHENS, _NAME_RE
from pinky_daemon.skill_store import SkillStore

MAX_PROMPT_BYTES = 256 * 1024
MAX_NOTICE_CHARS = 512


def _prompt_path(agent: Agent) -> Path | None:
    if resolved_runtime(agent) == "codex_cli":
        # Only a private Codex home receives this agent's compiled prompt.
        if not per_agent_codex_home_enabled():
            return None
        home = codex_home_for(agent)
        if home.resolve() == shared_codex_home().expanduser().resolve():
            return None
        return home / "AGENTS.md"
    return resolve_agent_path(agent.name, agent.working_dir) / "CLAUDE.md"


def _equipped_line(path: Path) -> str | None:
    # Refuse links and special files. Never interpret a truncated list or
    # miss a second Equipped line past the read limit.
    parent = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        fd = os.open(path.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
    finally:
        os.close(parent)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size > MAX_PROMPT_BYTES:
            return None
        data = os.read(fd, info.st_size + 1)
    finally:
        os.close(fd)
    if len(data) != info.st_size:
        return None
    lines = [line.strip() for line in data.decode("utf-8").splitlines()]
    lists = [line.removeprefix("Equipped:") for line in lines if line.startswith("Equipped:")]
    return lists[0] if len(lists) == 1 else None


def _valid_name(name: str) -> bool:
    return (
        len(name) <= 64
        and _NAME_RE.fullmatch(name) is not None
        and not _CONSECUTIVE_HYPHENS.search(name)
    )


def _summarize(names: set[str], budget: int) -> str:
    """Keep whole names and include the omitted count in the budget."""
    shown = result = ""
    for index, name in enumerate(sorted(names), 1):
        shown = f"{shown}, {name}" if shown else name
        remaining = len(names) - index
        candidate = f"{shown} and {remaining} more" if remaining else shown
        if len(candidate) > budget:
            break
        result = candidate
    return result


def skill_list_notice(agent: Agent, skills: SkillStore) -> str:
    """Return one advisory line or nothing. A failed comparison must never block startup."""
    try:
        path = _prompt_path(agent)
        if path is None:
            return ""
        line = _equipped_line(path)
        if line is None:
            return ""
        catalog = skills.materialize_for_agent(agent.name)["catalog"]
        if not isinstance(catalog, list):
            return ""
        names = [entry["name"] for entry in catalog]
        # The compiler joins names without escaping. A delimiter inside a
        # legacy catalog name could make a fresh file look stale.
        if any("," in n or n.splitlines() != [n] or n != n.strip() for n in names):
            return ""
        listed = {name for name in map(str.strip, line.split(",")) if _valid_name(name)}
        current = {name for name in names if _valid_name(name)}

        changes = []
        if added := current - listed:
            changes.append((" Also equipped now: ", added))
        if removed := listed - current:
            changes.append((" No longer equipped: ", removed))
        if not changes:
            return ""

        notice = f"Skill list in {path.name} is out of date."
        budget = (MAX_NOTICE_CHARS - len(notice)) // len(changes)
        for label, changed in changes:
            notice += label + _summarize(changed, budget - len(label) - 1) + "."
        return notice
    except Exception:
        return ""
