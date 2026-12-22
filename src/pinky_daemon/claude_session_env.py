"""Claude Code settings PinkyBot puts in the environment of tmux and SDK Claude sessions.

Client settings apply to every provider. SDK provider credentials are isolated
separately because the SDK launches its CLI with a copy of the parent environment.
"""

from __future__ import annotations

import os
import sys
from collections.abc import Mapping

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

PROVIDER_SWITCHES = (
    "CLAUDE_CODE_USE_BEDROCK", "CLAUDE_CODE_USE_VERTEX", "CLAUDE_CODE_USE_FOUNDRY",
    "CLAUDE_CODE_USE_MANTLE", "CLAUDE_CODE_USE_ANTHROPIC_AWS",
)

# The SDK CLI requires a credential before it will contact a keyless local server.
_KEYLESS_PROVIDER_TOKEN = "no-key-configured"

_warned: set[str] = set()


def _log(msg: str) -> None:
    print(msg, file=sys.stderr, flush=True)


def _valid(name: str, value: str) -> bool:
    if name in _LIMITS:
        return value.isascii() and value.isdigit() and value.strip("0") != ""
    return value.lower() in _SWITCH_VALUES


def uses_custom_provider(env: Mapping[str, str], provider_url: str, provider_key: str) -> bool:
    """An agent override or an inherited endpoint can select a custom provider."""
    return bool(provider_url or provider_key or env.get("ANTHROPIC_BASE_URL", "").strip()) or any(
        env.get(name, "").strip().lower() in {"1", "true", "yes", "on"}
        for name in PROVIDER_SWITCHES
    )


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


def sdk_env(*, provider_url: str, provider_key: str) -> dict[str, str]:
    """Keep the parent login only for an unconfigured SDK provider."""
    env = build_env()
    if provider_url or provider_key:
        if provider_url:
            env["ANTHROPIC_BASE_URL"] = provider_url
        # Omitting a name would inherit it from the launching process.
        env["ANTHROPIC_API_KEY"] = provider_key or ""
        # A first-party API key belongs only in x-api-key.
        env["ANTHROPIC_AUTH_TOKEN"] = (
            (provider_key or _KEYLESS_PROVIDER_TOKEN) if provider_url else ""
        )
        env["CLAUDE_CODE_OAUTH_TOKEN"] = ""
    return env
