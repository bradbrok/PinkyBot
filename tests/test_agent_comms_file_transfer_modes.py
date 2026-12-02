"""Transferred bytes stay private and never overwrite an existing destination."""

from __future__ import annotations

import os
import stat
from pathlib import Path

import pytest

from pinky_daemon import agent_comms
from pinky_daemon.agent_comms import AgentComms


@pytest.fixture
def transfer_store(tmp_path):
    comms = AgentComms(str(tmp_path / "messages.db"))
    source = tmp_path / "payload.bin"
    source.write_bytes(b"synthetic file bytes")
    source.chmod(0o644)
    yield comms, source
    comms.close()


def mode(path):
    return stat.S_IMODE(Path(path).stat().st_mode)


def test_transferred_bytes_and_directories_are_private(transfer_store):
    comms, source = transfer_store
    message = comms.send_file("sender", "recipient", str(source))
    destination = Path(message.metadata["file_path"])
    assert destination.read_bytes() == source.read_bytes()
    assert mode(destination.parent.parent) == 0o700
    assert mode(destination.parent) == 0o700
    assert mode(destination) == 0o600
    assert mode(source) == 0o644


def test_existing_transfer_directories_are_tightened(transfer_store):
    comms, source = transfer_store
    root = Path(comms._transfers_root)
    recipient = root / "recipient"
    recipient.mkdir(parents=True)
    root.chmod(0o755)
    recipient.chmod(0o755)
    message = comms.send_file("sender", "recipient", str(source))
    assert mode(root) == 0o700
    assert mode(recipient) == 0o700
    assert mode(message.metadata["file_path"]) == 0o600
    assert mode(source) == 0o644


def test_timestamp_collision_uses_exclusive_creation(transfer_store, monkeypatch):
    comms, source = transfer_store
    original = comms.send_file("sender", "recipient", str(source))
    first = Path(original.metadata["file_path"])
    first_bytes = first.read_bytes()
    source.write_bytes(b"second synthetic file")
    monkeypatch.setattr(agent_comms.time, "time", lambda: 1700000000)
    real_open = os.open
    attempts = []

    def exclusive(path, flags, permissions=0o777, **kwargs):
        if Path(path).parent == first.parent:
            attempts.append((str(path), flags, permissions))
        return real_open(path, flags, permissions, **kwargs)

    monkeypatch.setattr(agent_comms.os, "open", exclusive)
    message = comms.send_file("sender", "recipient", str(source))
    destination = Path(message.metadata["file_path"])
    assert destination.name == "1700000000_" + source.name
    assert destination.read_bytes() == source.read_bytes()
    assert first.read_bytes() == first_bytes
    assert [entry[0] for entry in attempts] == [str(first), str(destination)]
    assert all(
        flags & os.O_EXCL and flags & os.O_CREAT and flags & os.O_WRONLY and permissions == 0o600
        for _, flags, permissions in attempts
    )
    assert mode(destination) == 0o600


def test_dangling_destination_link_is_not_followed(transfer_store, monkeypatch):
    comms, source = transfer_store
    recipient = Path(comms._transfers_root) / "recipient"
    recipient.mkdir(parents=True)
    outside = source.parent / "unwritten.bin"
    link = recipient / source.name
    link.symlink_to(outside)
    monkeypatch.setattr(agent_comms.time, "time", lambda: 1700000000)
    message = comms.send_file("sender", "recipient", str(source))
    destination = Path(message.metadata["file_path"])
    assert not outside.exists()
    assert link.is_symlink()
    assert destination.name == "1700000000_" + source.name
    assert destination.read_bytes() == source.read_bytes()


def test_existing_timestamp_destination_is_never_overwritten(transfer_store, monkeypatch):
    comms, source = transfer_store
    recipient = Path(comms._transfers_root) / "recipient"
    recipient.mkdir(parents=True)
    (recipient / source.name).write_bytes(b"original transfer")
    prefixed = recipient / ("1700000000_" + source.name)
    prefixed.write_bytes(b"protected transfer")
    monkeypatch.setattr(agent_comms.time, "time", lambda: 1700000000)
    error = None
    message = None
    try:
        message = comms.send_file("sender", "recipient", str(source))
    except FileExistsError as caught:
        error = caught
    assert error is None
    assert message is not None
    destination = Path(message.metadata["file_path"])
    assert destination.name == "1700000000_1_" + source.name
    assert destination.read_bytes() == source.read_bytes()
    assert (recipient / source.name).read_bytes() == b"original transfer"
    assert prefixed.read_bytes() == b"protected transfer"
    assert comms.get_all_messages()[1] == 1
