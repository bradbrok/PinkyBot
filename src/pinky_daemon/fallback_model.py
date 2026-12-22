"""Choose the model that answers a turn when an agent's main model cannot.

Claude Code moves a request to ``--fallback-model`` when the main model is
overloaded or unavailable, for the current turn only; rate and usage limits do
not trigger it. See
https://code.claude.com/docs/en/model-config#fallback-model-chains
"""

from __future__ import annotations

import re
import sys

from pinky_daemon.runtime_model_catalog import (
    _RATE_FIELDS,
    incoherent_fields,
    list_provider_models,
    strip_tier,
)

AUTO = "auto"
OFF = "off"
_SETTING = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:/@\[\]-]{0,199}")
_CLAUDE_ID = re.compile(r"(claude-([a-z]+)-(\d+)(?:-(\d{1,2}))?)(?:-\d{8})?")


def validate_fallback_model(value: object) -> str:
    """Return the setting to store ("auto", "off" or a model id) or raise ValueError."""
    setting = value.strip() if isinstance(value, str) else ""
    if not _SETTING.fullmatch(setting):
        raise ValueError('fallback_model must be "auto", "off" or one model id')
    return setting.lower() if setting.lower() in (AUTO, OFF) else setting


def _family_version(model_id: str) -> tuple[str, int, int]:
    match = _CLAUDE_ID.fullmatch(model_id)
    return (match[2], int(match[3]), int(match[4] or 0)) if match else ("", 0, 0)


def _newest(rows: list[dict]) -> dict | None:
    if not rows:
        return None
    newest = max(_family_version(row["model_id"]) for row in rows)
    matches = [row for row in rows if _family_version(row["model_id"]) == newest]
    return matches[0] if len(matches) == 1 else None


def _find(model: str, rows: list[dict]) -> dict | None:
    """Resolve identity before checking rates so a broken row cannot change the main model."""
    if model in {"opus", "sonnet", "haiku"}:
        return _newest([
            row for row in rows
            if row["active"] and _family_version(row["model_id"])[0] == model
        ])
    match = _CLAUDE_ID.fullmatch(model)
    if not match:
        return None
    matches = [row for row in rows if row["model_id"] == model]
    if not matches:
        matches = [
            row for row in rows
            if (other := _CLAUDE_ID.fullmatch(row["model_id"])) and other[1] == match[1]
        ]
    return matches[0] if len(matches) == 1 else None


def _known_window(row: dict) -> bool:
    window = row.get("context_window")
    return type(window) is int and window > 0


def _dearer(row: dict, main: dict) -> bool:
    return any(row[field] > main[field] for field in _RATE_FIELDS)


def resolve_fallback_model(
    setting: str | None, main_model: str | None, *, runtime: str = "claude_sdk",
    provider_url: str = "", provider_key: str = "",
) -> str:
    """Return the ``--fallback-model`` value for a launch, or "" for none.

    ``auto`` picks the next older active model of the main model's family that is
    not dearer on any rate and has no smaller context window.
    """
    setting = (setting or OFF).strip()
    main_model = (main_model or "").strip()
    custom = bool(provider_url or provider_key)
    if runtime != "claude_sdk" or setting == OFF or provider_url == "codex_cli":
        return ""
    if custom and setting == AUTO:
        return ""
    if not main_model:
        # A launch without --model resumes on the model the session was saved
        # on, so nothing would bring the agent back to its main model.
        if setting != AUTO:
            _log(f"fallback model {setting} not used: no main model is configured")
        return ""
    base = strip_tier(main_model)
    if strip_tier(setting) == base:
        return ""
    if custom:
        return setting  # The endpoint owns its model names; the catalog does not apply.

    rows = list_provider_models("anthropic")
    main = _find(base, rows)
    if setting != AUTO:
        chosen = _find(strip_tier(setting), rows)
        if main and chosen:
            if chosen is main:
                return ""
            if (not incoherent_fields(chosen) and not incoherent_fields(main)
                    and _dearer(chosen, main)):
                _log(f"fallback model {setting} costs more than {main_model}")
            if (_known_window(chosen) and _known_window(main)
                    and chosen["context_window"] < main["context_window"]):
                _log(f"fallback model {setting} has a smaller context window than {main_model}")
        return setting
    if main is None or incoherent_fields(main) or not _known_window(main):
        return ""
    family, *version = _family_version(main["model_id"])
    fallback = _newest([
        row for row in rows
        if row["active"]
        and _family_version(row["model_id"])[0] == family
        and list(_family_version(row["model_id"])[1:]) < version
        and not incoherent_fields(row) and _known_window(row)
        and row["context_window"] >= main["context_window"]
        and not _dearer(row, main)
    ])
    return fallback["model_id"] + main_model[len(base):] if fallback else ""


def _log(message: str) -> None:
    print(message, file=sys.stderr, flush=True)
