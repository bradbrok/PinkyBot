"""SDK channel assignments must preserve the exact key the sessions API lists."""

from unittest.mock import AsyncMock

import pytest

from tests.recovery_test_support import lifecycle_harness as lifecycle_harness
from tests.recovery_test_support import set_flags
from tests.test_tmux_label_ownership import _assert_action, _assert_refused

SESSIONS = "/agents/sample/streaming-sessions"
MAPPINGS = "/agents/sample/channel-sessions"
CHANNEL = MAPPINGS + "/channel"
VALID = [
    "team\U0001fa77",  # Pink heart is unassigned in Python 3.11's Unicode database.
    "Ops\u00a0East",
    " Ops East ",
    "team\u200dEast",  # Format character, not a C0/C1 control.
    "team\u0378",
]
INVALID = ["", "  ", "\u00a0", "a\x1bb", "a\x7fb", "a\x85b"]


@pytest.mark.parametrize("runtime", ["claude_sdk", "codex_cli"])
@pytest.mark.parametrize("mode", ["off", "both"])
@pytest.mark.parametrize("label", VALID)
async def test_sdk_assignment_replays_to_exact_session(
    lifecycle_harness, monkeypatch, runtime, mode, label,
):
    h = lifecycle_harness
    set_flags(monkeypatch, mode)
    main = h.seed((runtime, "sdk"))
    agents, broker = h.app.state.agents, h.app.state.broker
    agents.approve_user("sample", "sender")
    agents.set_channel_session("sample", "channel", "main")

    created = await h.client.post(SESSIONS, params={"label": label})
    assert created.status_code == 200, created.text
    listed = (await h.client.get(SESSIONS)).json()["sessions"]
    assert {row["label"] for row in listed} == {"main", label}
    target = broker.get_streaming_session("sample", label)
    assert target is not None and target is not main
    for session in (target, main):
        monkeypatch.setattr(session, "send", AsyncMock(return_value=True))

    response = await h.client.put(CHANNEL, params={"session_label": label})
    saved, = (await h.client.get(MAPPINGS)).json()["mappings"]
    agents.queue_pending_message(
        "sample", "web", "sender", "fixture", "input", reply_chat_id="channel",
    )
    delivered = await broker.handle_approval("sample", "sender")
    assert (response.status_code, saved["session_label"], delivered,
            target.send.await_count, main.send.await_count) == (200, label, 1, 1, 0)
    assert not agents.get_pending_messages("sample", "sender")


@pytest.mark.parametrize("label", INVALID)
async def test_sdk_control_or_blank_keeps_previous_assignment(lifecycle_harness, label):
    h = lifecycle_harness
    agents = h.app.state.agents
    agents.register("sample", transport="sdk")
    agents.set_channel_session("sample", "channel", "previous")
    response = await h.client.put(CHANNEL, params={"session_label": label})
    assert response.status_code == 400
    assert agents.get_channel_session("sample", "channel") == "previous"


@pytest.mark.parametrize("label", VALID + INVALID)
async def test_tmux_conflict_precedes_text_validation(lifecycle_harness, capsys, label):
    h = lifecycle_harness
    agents = h.app.state.agents
    agents.register("sample", transport="tmux")
    agents.set_channel_session("sample", "channel", "main")
    capsys.readouterr()
    response = await h.client.put(CHANNEL, params={"session_label": label})
    _assert_refused(response)
    _assert_action(capsys, "sample", label)
    assert agents.get_channel_session("sample", "channel") == "main"
