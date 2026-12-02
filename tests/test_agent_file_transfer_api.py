"""File transfers use the daemon's copy, authorization and live-delivery boundary."""

from __future__ import annotations

import asyncio
import inspect
import json
import os
from copy import copy
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi.testclient import TestClient

from pinky_daemon import api
from pinky_daemon.auth import SESSION_COOKIE_NAME, create_session_cookie
from pinky_daemon.transport_state import SessionState as TransportSessionState
from pinky_self.server import create_server
from tests.conftest import TEST_SESSION_SECRET
from tests.isolated_policy_support import closure, replace_cell, signed
from tests.isolated_policy_support import daemon as daemon

pytestmark = pytest.mark.real_auth


@pytest.fixture
def transfer_api(daemon, monkeypatch):
    d = daemon()
    d.agents.set_main_agent("normal")
    source = d.root / "payload.bin"
    source.write_bytes(b"synthetic transfer payload\x00\xff")
    delivery = AsyncMock(return_value=(True, True))
    monkeypatch.setattr(d.app.state.broker, "inject_agent_message", delivery)
    ensure = AsyncMock(return_value=None)
    replace_cell(monkeypatch, closure(d.app, "send_agent_message_direct"),
                 "_ensure_streaming_session", ensure)
    client = TestClient(d.app)

    def post(target="dreamer", *, sender="normal", file_path=None,
             description="fixture note", caller="normal"):
        path = f"/agents/{target}/file"
        headers = signed(d, "POST", path, caller) if caller else {
            "Cookie": f"{SESSION_COOKIE_NAME}={create_session_cookie(TEST_SESSION_SECRET)}",
        }
        return client.post(path, headers=headers, json={
            "from_agent": sender,
            "file_path": str(source) if file_path is None else str(file_path),
            "description": description,
        })

    yield SimpleNamespace(d=d, client=client, source=source, post=post,
                          delivery=delivery, ensure=ensure)
    client.close()


def test_transfer_copies_and_records_the_live_message(transfer_api, monkeypatch):
    h = transfer_api
    original = h.d.app.state.comms.send_file
    off_loop = []
    logs = []

    def send_file(*args, **kwargs):
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            off_loop.append(True)
        else:
            off_loop.append(False)
        return original(*args, **kwargs)

    monkeypatch.setattr(h.d.app.state.comms, "send_file", send_file)
    monkeypatch.setattr(api, "_log", logs.append)
    response = h.post()
    assert response.status_code == 200, response.text
    data = response.json()
    messages, total = h.d.app.state.comms.get_all_messages()
    assert total == 1
    message = messages[0]
    destination = Path(data["transferred_path"])
    assert destination.is_absolute()
    assert destination.parent == Path(h.d.app.state.comms._transfers_root).resolve() / "dreamer"
    assert destination.read_bytes() == h.source.read_bytes()
    assert data == {
        "sent": True, "to": "dreamer", "from": "normal", "file_name": h.source.name,
        "transferred_path": str(destination), "file_size": h.source.stat().st_size,
        "message_id": message.id, "delivered": True, "confirmed": True,
    }
    assert message.metadata["type"] == "file_transfer"
    assert message.metadata["file_path"] == str(destination)
    assert message.metadata["original_path"] == str(h.source.resolve())
    assert message.from_session == "normal" and message.to_session == "dreamer"
    assert "fixture note" in message.content
    h.delivery.assert_awaited_once_with("normal", "dreamer", message.content)
    h.ensure.assert_not_awaited()
    assert off_loop == [True]
    assert api.MAX_FILE_TRANSFER_BYTES == 50 * 1024 * 1024
    transfer_logs = [line for line in logs if "file transfer" in line]
    assert len(transfer_logs) == 1
    assert all(value in transfer_logs[0] for value in ["normal", "dreamer", h.source.name,
                                                     str(h.source.stat().st_size)])
    assert "synthetic transfer payload" not in transfer_logs[0]


def test_unknown_recipient_precedes_sender_and_source_checks(transfer_api):
    h = transfer_api
    response = h.post("missing", sender="invalid sender", file_path="relative.bin")
    assert response.status_code == 404
    h.delivery.assert_not_awaited()
    assert h.d.app.state.comms.get_all_messages()[1] == 0


def test_storage_hold_matches_message_and_precedes_source_validation(transfer_api):
    h = transfer_api
    h.d.app.state.storage_holds = {"dreamer": [{"reason": "synthetic layout finding"}]}
    path = "/agents/dreamer/message"
    expected = h.client.post(path, headers=signed(h.d, "POST", path, "normal"),
                             json={"from_agent": "normal", "message": "fixture"})
    response = h.post(sender="invalid sender", file_path="relative.bin")
    assert response.status_code == expected.status_code == 409
    assert response.json() == expected.json()
    assert response.json()["detail"]["code"] == "storage_hold"
    h.delivery.assert_not_awaited()


@pytest.mark.parametrize("field", ["recipient", "sender"])
def test_agent_names_are_validated_before_copy(transfer_api, field):
    h = transfer_api
    response = h.post("invalid name", caller=None) if field == "recipient" else h.post(
        sender="invalid name", file_path="relative.bin")
    assert response.status_code == 400, response.text
    assert response.json() == {"detail": {"code": "invalid_agent_name"}}
    assert h.d.app.state.comms.get_all_messages()[1] == 0


@pytest.mark.parametrize("kind,status", [
    ("relative", 400), ("missing", 404), ("directory", 400), ("fifo", 400), ("oversize", 413),
])
def test_source_file_validation(transfer_api, monkeypatch, kind, status):
    h = transfer_api
    path = h.source
    if kind == "relative":
        path = "relative.bin"
    elif kind == "missing":
        path = h.d.root / "missing.bin"
    elif kind == "directory":
        path = h.d.root
    elif kind == "fifo":
        path = h.d.root / "pipe"
        os.mkfifo(path)
    elif kind == "oversize":
        monkeypatch.setattr(api, "MAX_FILE_TRANSFER_BYTES", 2, raising=False)
    response = h.post(file_path=path)
    assert response.status_code == status, response.text
    assert h.d.app.state.comms.get_all_messages()[1] == 0
    h.delivery.assert_not_awaited()
    h.ensure.assert_not_awaited()


def test_symlink_source_is_resolved_once_and_the_target_path_is_copied(transfer_api, monkeypatch):
    h = transfer_api
    link = h.d.root / "alias.bin"
    link.symlink_to(h.source)
    resolved = str(h.source.resolve())
    raw_reads = []
    realpath = os.path.realpath
    copy_paths = []
    send_file = h.d.app.state.comms.send_file

    def resolve(path, *args, **kwargs):
        if os.fspath(path) == str(link):
            raw_reads.append(str(link))
        return realpath(path, *args, **kwargs)

    def capture(sender, recipient, path, **kwargs):
        copy_paths.append(path)
        return send_file(sender, recipient, path, **kwargs)

    monkeypatch.setattr(api.os.path, "realpath", resolve)
    monkeypatch.setattr(h.d.app.state.comms, "send_file", capture)
    response = h.post(file_path=link)
    assert response.status_code == 200, response.text
    assert raw_reads == [str(link)]
    assert copy_paths == [resolved]
    assert response.json()["file_name"] == h.source.name
    assert Path(response.json()["transferred_path"]).read_bytes() == h.source.read_bytes()


@pytest.mark.parametrize("target", ["tenant", "peer"])
def test_isolated_caller_is_refused_without_copy(transfer_api, monkeypatch, target):
    h = transfer_api
    monkeypatch.setenv("PINKY_ISOLATED_POLICY_MODE", "off")
    response = h.post(target, sender="tenant", caller="tenant", file_path="relative.bin")
    assert response.status_code == 403, response.text
    if target == "tenant":
        assert response.json()["detail"] == "file transfer is not available to isolated agents"
    else:
        assert "only access its own resources" in response.text
    assert h.d.app.state.comms.get_all_messages()[1] == 0
    h.delivery.assert_not_awaited()


def test_isolated_body_actor_guard_runs_before_blanket_refusal(transfer_api, monkeypatch):
    h = transfer_api
    monkeypatch.setenv("PINKY_ISOLATED_POLICY_MODE", "off")
    response = h.post("tenant", sender="normal", caller="tenant")
    assert response.status_code == 403, response.text
    assert "isolated agent may only act as itself" in response.text
    assert "file transfer is not available" not in response.text
    assert h.d.app.state.comms.get_all_messages()[1] == 0


@pytest.mark.parametrize("flag", [None, "false"])
def test_uncertain_verified_caller_is_refused(transfer_api, monkeypatch, flag):
    h = transfer_api
    monkeypatch.setenv("PINKY_ISOLATED_POLICY_MODE", "off")
    get = h.d.agents.get
    row = copy(get("normal"))
    row.isolated = flag
    monkeypatch.setattr(h.d.agents, "get", lambda name: row if name == "normal" else get(name))
    response = h.post("normal", file_path="relative.bin")
    assert response.status_code == 403, response.text
    assert response.json()["detail"] == "file transfer is not available to isolated agents"
    assert h.d.app.state.comms.get_all_messages()[1] == 0


def test_full_trust_caller_can_name_a_different_sender(transfer_api):
    h = transfer_api
    response = h.post(sender="sender")
    assert response.status_code == 200, response.text
    assert response.json()["from"] == "sender"
    assert h.delivery.await_args.args[:2] == ("sender", "dreamer")


def test_operator_can_transfer_without_a_verified_internal_caller(transfer_api):
    response = transfer_api.post(sender="sender", caller=None)
    assert response.status_code == 200, response.text
    assert response.json()["sent"] is True


@pytest.mark.parametrize("mode", ["unix_user", "container"])
def test_recipient_without_a_shared_transfer_directory_is_refused(transfer_api, mode):
    h = transfer_api
    h.d.agents.update("dreamer", isolated=True, isolation_mode=mode)
    response = h.post(file_path="relative.bin")
    assert response.status_code == 409, response.text
    assert response.json()["detail"] == (
        f"file transfer is unavailable for {mode} recipients: "
        "daemon transfers are not shared with this runtime"
    )
    assert h.d.app.state.comms.get_all_messages()[1] == 0
    h.delivery.assert_not_awaited()


def test_local_isolated_recipient_shares_the_transfer_directory(transfer_api):
    h = transfer_api
    h.d.agents.update("dreamer", isolated=True, isolation_mode="local")
    response = h.post()
    assert response.status_code == 200, response.text
    assert Path(response.json()["transferred_path"]).read_bytes() == h.source.read_bytes()


@pytest.mark.parametrize("wake", ["connected", "unavailable", "error", "retry_failed"])
def test_live_delivery_uses_the_file_message_and_one_auto_wake_retry(transfer_api, wake):
    h = transfer_api
    h.delivery.side_effect = [(False, False), (wake != "retry_failed", wake != "retry_failed")]
    if wake in {"connected", "retry_failed"}:
        h.ensure.return_value = SimpleNamespace(state=TransportSessionState.CONNECTED)
    elif wake == "error":
        h.ensure.side_effect = RuntimeError("synthetic unavailable session")
    response = h.post()
    assert response.status_code == 200, response.text
    data = response.json()
    message = h.d.app.state.comms.get_all_messages()[0][0]
    assert data["delivered"] is (wake == "connected")
    assert data["confirmed"] is (wake == "connected")
    h.ensure.assert_awaited_once_with("dreamer", label="main")
    assert h.delivery.await_count == (2 if wake in {"connected", "retry_failed"} else 1)
    assert all(call.args == ("normal", "dreamer", message.content)
               for call in h.delivery.await_args_list)
    assert Path(data["transferred_path"]).read_bytes() == h.source.read_bytes()


def self_tool(h, monkeypatch):
    server = create_server(agent_name="normal", api_url="http://testserver",
                           signing_key_resolver=h.d.agents.get_signing_key)
    tool = next(t.fn for t in server._tool_manager.list_tools() if t.name == "send_file_to_agent")
    calls = []

    def forward(method, path, body):
        calls.append((method, path, body))
        response = h.client.request(method, path, json=body,
                                    headers=signed(h.d, method, path, "normal"))
        return response.json() if response.is_success else {
            "error": response.text, "status": response.status_code,
        }

    pending, seen = [tool], set()
    while pending:
        fn = pending.pop()
        if not inspect.isfunction(fn) or id(fn) in seen:
            continue
        seen.add(id(fn))
        cells = dict(zip(fn.__code__.co_freevars, fn.__closure__ or ()))
        if "_api" in cells:
            monkeypatch.setattr(cells["_api"], "cell_contents", forward)
            return tool, calls
        pending.extend(inspect.getclosurevars(fn).nonlocals.values())
    raise AssertionError("The tool must use its daemon request seam")


def test_self_tool_request_is_accepted_end_to_end(transfer_api, monkeypatch):
    h = transfer_api
    tool, calls = self_tool(h, monkeypatch)
    result = json.loads(tool(to_agent="dreamer", file_path=str(h.source), description="fixture"))
    assert result.get("sent") is True, result
    assert calls == [("POST", "/agents/dreamer/file", {
        "from_agent": "normal", "file_path": str(h.source), "description": "fixture",
    })]
    assert result["to"] == "dreamer" and result["file_name"] == h.source.name
    assert Path(result["transferred_path"]).read_bytes() == h.source.read_bytes()


def test_self_tool_surfaces_the_daemon_refusal_detail(transfer_api, monkeypatch):
    h = transfer_api
    h.d.agents.update("dreamer", isolated=True, isolation_mode="container")
    tool, calls = self_tool(h, monkeypatch)
    result = json.loads(tool(to_agent="dreamer", file_path=str(h.source)))
    assert result.get("sent") is not True
    assert "container" in result["error"] and "transfers" in result["error"]
    assert len(calls) == 1
