"""Transfers reject invalid paths and preserve cleanup and naming limits."""

from __future__ import annotations

import errno
import os
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from pinky_daemon import agent_comms, api
from tests.isolated_policy_support import daemon as daemon
from tests.isolated_policy_support import signed
from tests.test_agent_file_transfer_api import transfer_api as transfer_api
from tests.test_agent_file_transfer_fd import caught_call, transferred_files, wrap_source_reads
from tests.test_agent_file_transfer_fd import transfer_store as transfer_store

pytestmark = pytest.mark.real_auth


def post_without_server_exceptions(h, file_path=None):
    client = TestClient(h.d.app, raise_server_exceptions=False)
    path = "/agents/dreamer/file"
    try:
        return client.post(path, headers=signed(h.d, "POST", path, "normal"), json={
            "from_agent": "normal",
            "file_path": str(h.source) if file_path is None else str(file_path),
            "description": "fixture note",
        })
    finally:
        client.close()


def assert_no_transfer(h):
    assert transferred_files(h.d.app.state.comms) == []
    assert h.d.app.state.comms.get_all_messages()[1] == 0
    h.delivery.assert_not_awaited()


def test_source_close_failure_removes_created_destination(transfer_store, monkeypatch):
    comms, source = transfer_store
    real_open, real_close = os.open, os.close
    source_fds = []
    closed = []

    def track_open(path, flags, *args, **kwargs):
        descriptor = real_open(path, flags, *args, **kwargs)
        if os.fspath(path) == str(source):
            source_fds.append(descriptor)
        return descriptor

    def fail_source_close(descriptor):
        if descriptor in source_fds:
            closed.append(descriptor)
            real_close(descriptor)
            raise OSError(errno.EIO, "synthetic source close failure")
        return real_close(descriptor)

    monkeypatch.setattr(agent_comms.os, "open", track_open)
    monkeypatch.setattr(agent_comms.os, "close", fail_source_close)
    _, error = caught_call(comms.send_file, "sender", "recipient", str(source))
    assert isinstance(error, OSError) and error.errno == errno.EIO
    assert transferred_files(comms) == []
    assert comms.get_all_messages()[1] == 0
    assert len(source_fds) == 1
    assert closed == source_fds


@pytest.mark.parametrize("kind", ["external", "sibling", "file", "fifo"])
def test_recipient_directory_entries_are_conflicts(transfer_api, monkeypatch, kind):
    h = transfer_api
    root = Path(h.d.app.state.comms._transfers_root)
    root.mkdir()
    recipient = root / "dreamer"
    target = h.d.root / "outside" if kind == "external" else root / "other"
    target.mkdir()
    marker = target / "existing.bin"
    marker.write_bytes(b"protected bytes")
    if kind in {"external", "sibling"}:
        recipient.symlink_to(target, target_is_directory=True)
    elif kind == "file":
        recipient.write_bytes(b"not a directory")
    else:
        os.mkfifo(recipient)
    realpath = os.path.realpath
    recipient_resolves = []

    def track_resolve(path, *args, **kwargs):
        if os.fspath(path) == str(recipient):
            recipient_resolves.append(str(path))
        return realpath(path, *args, **kwargs)

    monkeypatch.setattr(agent_comms.os.path, "realpath", track_resolve)
    response = post_without_server_exceptions(h)
    assert response.status_code == 409, response.text
    assert response.json()["detail"] == "File transfer recipient must be a plain directory"
    assert recipient_resolves == []
    assert sorted(path.name for path in target.iterdir()) == [marker.name]
    assert marker.read_bytes() == b"protected bytes"
    if kind in {"external", "sibling"}:
        assert recipient.is_symlink()
        assert recipient.readlink() == target
    elif kind == "file":
        assert recipient.read_bytes() == b"not a directory"
    assert h.d.app.state.comms.get_all_messages()[1] == 0
    h.delivery.assert_not_awaited()


SOURCE_ERRORS = [
    ("EACCES", 403), ("EPERM", 403), ("ENOENT", 404), ("ENOTDIR", 404),
    ("ELOOP", 400), ("ENAMETOOLONG", 400),
]
SOURCE_ERROR_CASES = [(stage, name, status) for stage in ("normalize", "stat", "open")
                      for name, status in SOURCE_ERRORS]


@pytest.mark.parametrize("stage,name,status", SOURCE_ERROR_CASES,
                         ids=[f"{stage}-{name}" for stage, name, _ in SOURCE_ERROR_CASES])
def test_source_path_errors_are_client_refusals(transfer_api, monkeypatch, stage, name, status):
    h = transfer_api
    owner, attribute = {
        "normalize": (api.os.path, "realpath"),
        "stat": (api.os, "stat"),
        "open": (agent_comms.os, "open"),
    }[stage]
    original = getattr(owner, attribute)
    injected = []

    def fail_source(path, *args, **kwargs):
        if os.fspath(path) == str(h.source):
            injected.append(name)
            raise OSError(getattr(errno, name), "synthetic source path error", str(path))
        return original(path, *args, **kwargs)

    monkeypatch.setattr(owner, attribute, fail_source)
    response = post_without_server_exceptions(h)
    assert injected, "the requested source path must reach the selected operation"
    assert response.status_code == status, response.text
    detail = response.json()["detail"]
    assert isinstance(detail, str) and 0 < len(detail) < 100
    assert str(h.source) not in detail
    assert_no_transfer(h)


@pytest.mark.parametrize("kind", ["nul", "not-directory", "too-long", "loop"])
def test_invalid_source_path_is_a_client_refusal(transfer_api, kind):
    h = transfer_api
    status = 400
    if kind == "nul":
        source = str(h.source) + "\x00suffix"
    elif kind == "not-directory":
        source = str(h.source / "child.bin")
        status = 404
    elif kind == "too-long":
        source = str(h.d.root / ("a" * 300))
    else:
        source = h.d.root / "loop"
        source.symlink_to(source)
    response = post_without_server_exceptions(h, source)
    assert response.status_code == status, response.text
    detail = response.json()["detail"]
    assert isinstance(detail, str) and 0 < len(detail) < 100
    assert_no_transfer(h)


@pytest.mark.parametrize("stage", ["read", "chmod", "store"])
def test_server_faults_remain_server_errors(transfer_api, monkeypatch, stage):
    h = transfer_api
    comms = h.d.app.state.comms

    def fail(*args, **kwargs):
        raise PermissionError(errno.EACCES, "synthetic operational permission failure")

    if stage == "read":
        wrap_source_reads(monkeypatch, h.source, fail)
    elif stage == "store":
        monkeypatch.setattr(comms, "send", fail)
    else:
        chmod = os.chmod

        def fail_directory(path, *args, **kwargs):
            if os.fspath(path) == str(comms._transfers_root):
                fail()
            return chmod(path, *args, **kwargs)

        monkeypatch.setattr(agent_comms.os, "chmod", fail_directory)
    response = post_without_server_exceptions(h)
    assert response.status_code == 500, response.text
    assert_no_transfer(h)


def collision_candidates(name):
    return [name, "1700000000_" + name] + [
        f"1700000000_{index}_{name}" for index in range(1, 99)
    ]


def fill_candidates(h, monkeypatch, occupied):
    directory = Path(h.d.app.state.comms._transfers_root) / "dreamer"
    directory.mkdir(parents=True)
    candidates = collision_candidates(h.source.name)
    previous = {name: f"protected transfer {index}".encode()
                for index, name in enumerate(candidates[:occupied])}
    for name, data in previous.items():
        (directory / name).write_bytes(data)
    monkeypatch.setattr(agent_comms.time, "time", lambda: 1700000000)
    real_open = os.open
    attempted = []

    def track_destination(path, flags, *args, **kwargs):
        if flags & os.O_CREAT and Path(path).parent == directory:
            attempted.append(Path(path).name)
        return real_open(path, flags, *args, **kwargs)

    monkeypatch.setattr(agent_comms.os, "open", track_destination)
    return directory, candidates, previous, attempted


def test_one_hundred_candidates_exhaust_the_name_space(transfer_api, monkeypatch):
    h = transfer_api
    directory, candidates, previous, attempted = fill_candidates(h, monkeypatch, 100)
    response = post_without_server_exceptions(h)
    assert response.status_code == 409, response.text
    assert attempted == candidates
    assert {path.name: path.read_bytes() for path in directory.iterdir()} == previous
    assert h.d.app.state.comms.get_all_messages()[1] == 0
    h.delivery.assert_not_awaited()


def test_ninety_nine_candidates_allow_the_final_suffix(transfer_api, monkeypatch):
    h = transfer_api
    directory, candidates, previous, attempted = fill_candidates(h, monkeypatch, 99)
    response = post_without_server_exceptions(h)
    assert response.status_code == 200, response.text
    destination = Path(response.json()["transferred_path"])
    assert destination == directory / ("1700000000_98_" + h.source.name)
    assert destination.read_bytes() == h.source.read_bytes()
    assert attempted == candidates
    assert {name: (directory / name).read_bytes() for name in previous} == previous
    assert {path.name for path in directory.iterdir()} == set(candidates)
    assert h.d.app.state.comms.get_all_messages()[1] == 1


@pytest.mark.parametrize("stage,code", [("chmod", errno.ENOENT), ("store", errno.EEXIST)],
                         ids=["missing-destination", "store-conflict"])
def test_operational_path_errors_remain_server_errors(transfer_api, monkeypatch, stage, code):
    h = transfer_api
    comms = h.d.app.state.comms

    def fail(*args, **kwargs):
        raise OSError(code, "synthetic operational path error")

    if stage == "store":
        monkeypatch.setattr(comms, "send", fail)
    else:
        chmod = os.chmod

        def fail_directory(path, *args, **kwargs):
            if os.fspath(path) == str(comms._transfers_root):
                fail()
            return chmod(path, *args, **kwargs)

        monkeypatch.setattr(agent_comms.os, "chmod", fail_directory)
    response = post_without_server_exceptions(h)
    assert response.status_code == 500, response.text
    assert_no_transfer(h)
