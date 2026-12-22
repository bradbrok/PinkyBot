"""Claude Code settings PinkyBot puts in the environment of tmux and SDK Claude sessions.

These control client behaviour, not authentication, so sessions on a custom
provider get them too. A CLI that does not know a name ignores it.
"""

from __future__ import annotations

import os
import sys

# Inbound chat text is untrusted. By default Claude Code replaces ``@/path`` in a
# prompt with the file's contents, without a tool call that a hook could check.
# Needs CLI 2.1.299 or later; an older CLI, such as one bundled with the Agent SDK,
# ignores the name and still inserts the contents.
_FIXED = {"CLAUDE_CODE_DISABLE_FILE_MENTIONS": "1"}

# Nobody is at a pane to answer the "session belongs to another account" dialog.
_PANE_ONLY = {"CLAUDE_CODE_DISABLE_ACCOUNT_DIALOG": "1"}

# Wide or nested subagent fan-out can exhaust the host, and Claude Code's own
# defaults (64 at once, 3 layers) change between releases.
_LIMITS = {
    "CLAUDE_CODE_MAX_CONCURRENT_SUBAGENTS": "6",
    "CLAUDE_CODE_MAX_SUBAGENT_SPAWN_DEPTH": "2",
}

# Each progress summary costs a model request, and nobody reads them here.
_SWITCHES = {"CLAUDE_CODE_DISABLE_AGENT_PROGRESS_SUMMARIES": "1"}
_SWITCH_VALUES = frozenset({"1", "true", "yes", "on", "0", "false", "no", "off"})

NAMES = frozenset({*_FIXED, *_PANE_ONLY, *_LIMITS, *_SWITCHES})

_warned: set[str] = set()


def _log(msg: str) -> None:
    print(msg, file=sys.stderr, flush=True)


def _valid(name: str, value: str) -> bool:
    if name in _LIMITS:
        return value.isascii() and value.isdigit() and value.strip("0") != ""
    return value.lower() in _SWITCH_VALUES


def build_env(*, pane: bool = False) -> dict[str, str]:
    """Session env; a valid value in the daemon's environment replaces a limit or switch."""
    env = dict(_FIXED)
    if pane:
        env.update(_PANE_ONLY)
    for name, default in (*_LIMITS.items(), *_SWITCHES.items()):
        value = os.environ.get(name, "").strip()
        if value and not _valid(name, value):
            # Builders run several times per launch; the daemon's environment is fixed.
            if name not in _warned:
                _warned.add(name)
                _log(f"claude session env: ignoring invalid {name}; using {default}")
            value = ""
        env[name] = value or default
    return env
