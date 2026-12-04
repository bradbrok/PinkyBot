"""Merge an owned compaction window without replacing user model settings."""

from __future__ import annotations

from pinky_daemon import context_window
from pinky_daemon.pricing import strip_tier

_WINDOW = "autoCompactWindow"
_OWNED_WINDOW = "_managedAutoCompactWindow"


def sync_compaction_window(settings: dict, *, model: str, runtime: str) -> bool:
    """Own only a seeded field whose value still matches its ownership marker.

    Per-model settings permit extra fields; the marker records the exact value
    we wrote. An edited value becomes user-owned. Removing an unchanged owned
    field preserves every other field in that model's entry.
    """
    from pinky_daemon.streaming_session import is_1m_model

    target = (
        strip_tier(model)
        if (
            _WINDOW not in settings
            and runtime == "claude_sdk"
            and model.startswith("claude-")
            and is_1m_model(model)
        )
        else None
    )
    models = settings.get("modelSettings", {})
    if not isinstance(models, dict):
        return False
    changed = False
    for key, entry in list(models.items()):
        if not isinstance(entry, dict):
            continue
        owned = entry.get(_OWNED_WINDOW)
        if type(owned) is not int:
            continue
        unchanged = type(entry.get(_WINDOW)) is int and entry[_WINDOW] == owned
        if unchanged and key == target:
            continue
        if unchanged:
            del entry[_WINDOW]
        del entry[_OWNED_WINDOW]
        if not entry:
            del models[key]
        changed = True

    if target is not None:
        if target not in models:
            models[target] = {}
        entry = models[target]
        if isinstance(entry, dict) and _WINDOW not in entry and _OWNED_WINDOW not in entry:
            entry[_WINDOW] = context_window.CLAUDE_1M_WINDOW_TOKENS
            entry[_OWNED_WINDOW] = entry[_WINDOW]
            settings["modelSettings"] = models
            changed = True
    return changed
