"""The trace lock watchdog must release its resources even when an operation fails."""

from threading import Event
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from tests import test_schedule_fire_trace_isolation as trace_tests


@pytest.mark.parametrize("failure", ["begin", "start", "join", "close"])
def test_exclusive_lock_cleanup(monkeypatch, failure):
    error = RuntimeError(failure)
    lock = Mock()
    guard = Mock(ident=None)

    def start():
        guard.ident = 1
        if failure == "start":
            raise error

    guard.start.side_effect = start
    if failure == "begin":
        lock.execute.side_effect = error
    elif failure == "join":
        guard.join.side_effect = error
    elif failure == "close":
        lock.close.side_effect = error

    monkeypatch.setattr(trace_tests, "sqlite3", SimpleNamespace(connect=Mock(return_value=lock)))
    monkeypatch.setattr(
        trace_tests, "threading", SimpleNamespace(Event=Event, Thread=Mock(return_value=guard))
    )

    with pytest.raises(RuntimeError) as caught:
        with trace_tests.exclusive_until_signal("unused.db") as (release, _):
            release()

    assert caught.value is error
    lock.execute.assert_called_once_with("BEGIN EXCLUSIVE")
    if failure == "begin":
        guard.start.assert_not_called()
        guard.join.assert_not_called()
    else:
        guard.start.assert_called_once_with()
        guard.join.assert_called_once_with()
    lock.close.assert_called_once_with()
