"""Transfers validate one descriptor and clean up every failed copy."""

from __future__ import annotations

import builtins
import os
from pathlib import Path

import pytest

from pinky_daemon import agent_comms, api
from pinky_daemon.agent_comms import AgentComms
from tests.isolated_policy_support import daemon as daemon
from tests.test_agent_file_transfer_api import transfer_api as transfer_api

pytestmark = pytest.mark.real_auth


@pytest.fixture
def transfer_store(tmp_path):
    comms = AgentComms(str(tmp_path / "messages.db"))
    source = tmp_path / "payload.bin"
    source.write_bytes(b"original payload")
    yield comms, source
    comms.close()


def transferred_files(comms):
    return [path for path in Path(comms._transfers_root).rglob("*")
            if path.is_file() or path.is_symlink()]


def caught_call(function, *args, **kwargs):
    try:
        return function(*args, **kwargs), None
    except Exception as error:
        return None, error


def wrap_source_reads(monkeypatch, source, before_read, first_limit=None):
    """Inject the same read fault into a path stream or a descriptor stream."""
    identity = (source.stat().st_dev, source.stat().st_ino)
    real_open, real_fdopen = builtins.open, os.fdopen
    trace = {"reads": [], "bytes": 0, "buffering": None}

    class Reader:
        def __init__(self, stream):
            self.stream = stream

        def __enter__(self):
            self.stream.__enter__()
            return self

        def __exit__(self, *args):
            return self.stream.__exit__(*args)

        def read(self, size):
            before_read(len(trace["reads"]))
            requested = min(size, first_limit) if first_limit and not trace["reads"] else size
            block = self.stream.read(requested)
            trace["reads"].append((size, len(block)))
            trace["bytes"] += len(block)
            return block

    def path_open(path, mode="r", *args, **kwargs):
        stream = real_open(path, mode, *args, **kwargs)
        return Reader(stream) if os.fspath(path) == str(source) and mode == "rb" else stream

    def descriptor_open(descriptor, mode="r", *args, **kwargs):
        info = os.fstat(descriptor)
        stream = real_fdopen(descriptor, mode, *args, **kwargs)
        if mode == "rb" and (info.st_dev, info.st_ino) == identity:
            trace["buffering"] = kwargs.get("buffering", args[0] if args else -1)
            return Reader(stream)
        return stream

    monkeypatch.setattr(builtins, "open", path_open)
    monkeypatch.setattr(agent_comms.os, "fdopen", descriptor_open)
    return trace


def test_source_descriptor_is_opened_once_and_used_after_path_swap(transfer_store, monkeypatch):
    comms, source = transfer_store
    original_bytes = source.read_bytes()
    real_open, real_fstat = os.open, os.fstat
    opened = []
    swapped = []

    def open_source(path, flags, *args, **kwargs):
        descriptor = real_open(path, flags, *args, **kwargs)
        if os.fspath(path) == str(source):
            opened.append((descriptor, flags))
        return descriptor

    def stat_source(descriptor):
        info = real_fstat(descriptor)
        if opened and descriptor == opened[0][0] and not swapped:
            source.rename(source.with_name("held.bin"))
            source.write_bytes(b"replacement payload")
            swapped.append(True)
        return info

    monkeypatch.setattr(agent_comms.os, "open", open_source)
    monkeypatch.setattr(agent_comms.os, "fstat", stat_source)
    message = comms.send_file("sender", "recipient", str(source))
    assert len(opened) == 1
    flags = opened[0][1]
    assert flags & os.O_ACCMODE == os.O_RDONLY
    assert flags & os.O_NOFOLLOW and flags & os.O_NONBLOCK and flags & os.O_CLOEXEC
    assert swapped == [True]
    assert Path(message.metadata["file_path"]).read_bytes() == original_bytes
    assert message.metadata["file_size"] == len(original_bytes)
    assert source.read_bytes() == b"replacement payload"
    with pytest.raises(OSError):
        os.fstat(opened[0][0])


def test_symlink_source_is_refused_without_a_destination(transfer_store):
    comms, source = transfer_store
    link = source.with_name("alias.bin")
    link.symlink_to(source)
    _, error = caught_call(comms.send_file, "sender", "recipient", str(link))
    assert type(error) is getattr(agent_comms, "FileTransferSourceError", None)
    assert transferred_files(comms) == []
    assert comms.get_all_messages()[1] == 0


@pytest.mark.timeout(3, method="signal")
def test_fifo_source_is_refused_promptly(transfer_store):
    comms, source = transfer_store
    pipe = source.with_name("source.pipe")
    os.mkfifo(pipe)
    _, error = caught_call(comms.send_file, "sender", "recipient", str(pipe))
    assert type(error) is getattr(agent_comms, "FileTransferSourceError", None)
    assert transferred_files(comms) == []
    assert comms.get_all_messages()[1] == 0


@pytest.mark.parametrize("kind,status", [("symlink", 400), ("directory", 400), ("missing", 404)])
def test_route_rechecks_source_after_preflight(transfer_api, monkeypatch, kind, status):
    h = transfer_api
    send_file = h.d.app.state.comms.send_file

    def replace_source(*args, **kwargs):
        h.source.unlink()
        if kind == "symlink":
            target = h.source.with_name("replacement.bin")
            target.write_bytes(b"finite replacement")
            h.source.symlink_to(target)
        elif kind == "directory":
            h.source.mkdir()
        return send_file(*args, **kwargs)

    monkeypatch.setattr(h.d.app.state.comms, "send_file", replace_source)
    response, error = caught_call(h.post)
    assert error is None
    assert response.status_code == status, response.text
    assert transferred_files(h.d.app.state.comms) == []
    assert h.d.app.state.comms.get_all_messages()[1] == 0
    h.delivery.assert_not_awaited()


def test_copy_time_size_is_checked_after_route_stat(transfer_api, monkeypatch):
    h = transfer_api
    h.source.write_bytes(b"ok")
    monkeypatch.setattr(api, "MAX_FILE_TRANSFER_BYTES", 4)
    send_file = h.d.app.state.comms.send_file
    errors = []

    def grow_source(*args, **kwargs):
        h.source.write_bytes(b"larger than the cap")
        try:
            return send_file(*args, **kwargs)
        except Exception as error:
            errors.append(type(error))
            raise

    monkeypatch.setattr(h.d.app.state.comms, "send_file", grow_source)
    response = h.post()
    assert response.status_code == 413, response.text
    assert errors == [getattr(agent_comms, "FileTransferSizeError", None)]
    assert transferred_files(h.d.app.state.comms) == []
    assert h.d.app.state.comms.get_all_messages()[1] == 0
    h.delivery.assert_not_awaited()


def test_growth_during_copy_is_bounded_and_partial_is_removed(transfer_api, monkeypatch):
    h = transfer_api
    h.source.write_bytes(b"ok")
    cap = 4
    monkeypatch.setattr(api, "MAX_FILE_TRANSFER_BYTES", cap)

    def grow_after_first_read(index):
        if index == 1:
            with h.source.open("ab") as stream:
                stream.write(b"more bytes")

    trace = wrap_source_reads(monkeypatch, h.source, grow_after_first_read)
    response = h.post()
    assert response.status_code == 413, response.text
    assert trace["buffering"] == 0
    assert trace["bytes"] == cap + 1
    assert transferred_files(h.d.app.state.comms) == []
    assert h.d.app.state.comms.get_all_messages()[1] == 0
    h.delivery.assert_not_awaited()


def test_copy_error_removes_partial_destination(transfer_store, monkeypatch):
    comms, source = transfer_store

    def fail_after_first_read(index):
        if index == 1:
            raise OSError("synthetic read failure")

    trace = wrap_source_reads(monkeypatch, source, fail_after_first_read, first_limit=3)
    with pytest.raises(OSError, match="synthetic read failure"):
        comms.send_file("sender", "recipient", str(source))
    assert trace["bytes"] == 3
    assert transferred_files(comms) == []
    assert comms.get_all_messages()[1] == 0


def test_message_record_error_removes_completed_destination(transfer_store, monkeypatch):
    comms, source = transfer_store

    def fail_record(*args, **kwargs):
        raise OSError("synthetic record failure")

    monkeypatch.setattr(comms, "send", fail_record)
    with pytest.raises(OSError, match="synthetic record failure"):
        comms.send_file("sender", "recipient", str(source))
    assert transferred_files(comms) == []


def test_double_collision_creates_a_private_third_file(transfer_api, monkeypatch):
    h = transfer_api
    recipient = Path(h.d.app.state.comms._transfers_root) / "dreamer"
    recipient.mkdir(parents=True)
    original = recipient / h.source.name
    prefixed = recipient / ("1700000000_" + h.source.name)
    original.write_bytes(b"first transfer")
    prefixed.write_bytes(b"second transfer")
    monkeypatch.setattr(agent_comms.time, "time", lambda: 1700000000)
    response, error = caught_call(h.post)
    assert error is None
    assert response.status_code == 200, response.text
    destination = Path(response.json()["transferred_path"])
    assert destination.name == "1700000000_1_" + h.source.name
    assert destination.read_bytes() == h.source.read_bytes()
    assert destination.stat().st_mode & 0o777 == 0o600
    assert original.read_bytes() == b"first transfer"
    assert prefixed.read_bytes() == b"second transfer"
    assert h.d.app.state.comms.get_all_messages()[1] == 1
