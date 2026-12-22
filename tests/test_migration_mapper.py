"""Offline request and response checks for the migration mapper."""

from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from pinky_daemon.migration import mapper


@pytest.fixture
def create(monkeypatch):
    client = Mock()
    monkeypatch.setattr(mapper, "_get_anthropic_client", lambda: client)
    client.messages.create.return_value = _response("[]")
    return client.messages.create


def _response(text, reason="end_turn"):
    return SimpleNamespace(
        stop_reason=reason, content=[SimpleNamespace(type="text", text=text)]
    )


def test_mapper_request(create, capsys):
    assert mapper._call_claude("instructions", "document") == "[]"
    assert capsys.readouterr().err == ""
    create.assert_called_once_with(
        model="claude-haiku-5-5",
        max_tokens=2800,
        thinking={"type": "disabled"},
        system="instructions",
        messages=[{"role": "user", "content": "document"}],
    )


@pytest.mark.parametrize(
    ("operation", "limit"),
    [
        (mapper.split_soul_boundaries, 5500),
        (mapper.parse_heartbeat_schedules, 2800),
        (mapper.classify_memories, 5500),
        (mapper.split_directives, 5500),
    ],
)
def test_mapper_call_site_limits(create, operation, limit):
    if operation is mapper.split_soul_boundaries:
        create.return_value = _response('{"soul":"document","boundaries":""}')
    operation("document")
    create.assert_called_once()
    assert create.call_args.kwargs["max_tokens"] == limit


@pytest.mark.parametrize("text", ["answer", ""])
def test_mapper_skips_non_text_blocks(create, text):
    content = [SimpleNamespace(type="thinking", thinking="private thought")]
    if text:
        content.append(SimpleNamespace(type="text", text=text))
    create.return_value = SimpleNamespace(content=content, stop_reason="end_turn")
    assert mapper._call_claude("instructions", "document") == text


@pytest.mark.parametrize("reason", ["refusal", "max_tokens"])
def test_mapper_stop_log_contains_only_reason(create, capsys, reason):
    create.return_value = _response("private reply", reason)
    mapper._call_claude("private system", "private prompt")
    assert capsys.readouterr().err.splitlines() == [f"mapper: stop_reason={reason}"]


@pytest.mark.parametrize(
    ("operation", "reply"),
    [
        (mapper.split_soul_boundaries, "private reply"),
        (mapper.parse_heartbeat_schedules, "private reply"),
        (mapper.classify_memories, '[{"content":"x","salience":"private reply"}]'),
        (mapper.split_directives, '[{"directive":"x","priority":"private reply"}]'),
    ],
)
def test_mapper_parse_errors_omit_input_and_output(create, capsys, operation, reply):
    create.return_value = _response(reply)
    operation("private prompt")
    err = capsys.readouterr().err
    assert "private" not in err
    assert "ValueError" in err
    assert f"reply_chars={len(reply)}" in err


@pytest.mark.parametrize("reason", ["refusal", "max_tokens"])
def test_stopped_mapper_reply_preserves_fallback_without_logging_text(create, capsys, reason):
    create.return_value = _response("private reply", reason)
    assert mapper.split_soul_boundaries("private prompt") == ("private prompt", "")
    err = capsys.readouterr().err
    assert err.count(f"stop_reason={reason}") == 1
    assert "private" not in err
