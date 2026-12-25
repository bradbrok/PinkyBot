"""Shared scheduler delivery policy and turn receipt handling."""

import math
import os
from collections.abc import Callable

# One normal receipt window. A marked paste keeps its late receipt and
# replay fence, but must not serialize unrelated work for the whole hour.
PASTE_HOLD_SECONDS = 600.0


def accept_in_turn(on_accept) -> tuple[bool, Callable[[], bool] | None]:
    """Return the exact fire's completion callback only for a tracked acceptance."""
    owner = getattr(on_accept, "__self__", None)
    record_end = getattr(owner, "record_turn_end", None)
    if not callable(record_end):
        return on_accept(), None
    accepted = on_accept(track_turn=True)
    return accepted, record_end if accepted is True else None


def scheduler_busy_delay(value=None) -> float:
    """Resolve an explicit setting or environment value, defaulting to 600s."""
    if value is None or value == "":
        value = os.environ.get("SCHEDULER_BUSY_DELIVER_AFTER_S", "600")
    try:
        delay = float(value)
    except (TypeError, ValueError):
        delay = 600.0
    return delay if math.isfinite(delay) and delay > 0 else 600.0
