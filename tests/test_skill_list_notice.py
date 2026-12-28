"""A stale equipped list is reported once in the delivered wake, without editing the file."""

from __future__ import annotations

import os
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from pinky_daemon import api
from pinky_daemon.api_readiness import defer_wake, render_prompt
from pinky_daemon.codex_home import PER_AGENT_CODEX_HOME_ENV
from pinky_daemon.routes import skills as skill_routes
from pinky_daemon.wake_prompt import WakeReason
from tests.isolated_policy_support import closure

SUBJECT = "fixture"
PREFIX = "Skill list in CLAUDE.md is out of date."


@pytest.fixture
def wake(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "shared"))
    monkeypatch.setenv(PER_AGENT_CODEX_HOME_ENV, "1")
    work = tmp_path / "work"
    work.mkdir()
    app = api.create_api(db_path=str(tmp_path / "test.db"), default_working_dir=str(work))
    app.state.agents.register(SUBJECT, working_dir=str(work), runtime="claude_sdk")
    monkeypatch.setattr(app.state.broker, "build_channel_context", lambda name: "Channels")
    try:
        yield SimpleNamespace(
            app=app,
            registry=app.state.agents,
            store=skill_routes._skills,
            path=work / "CLAUDE.md",
            build=app.state._build_streaming_wake_context,
        )
    finally:
        app.state.store_catalog.close()


def _catalog(wake, monkeypatch, names):
    materialize = Mock(return_value={"catalog": [{"name": n} for n in names]})
    monkeypatch.setattr(wake.store, "materialize_for_agent", materialize)
    return materialize


@pytest.mark.parametrize(
    "listed,current,change",
    [
        ("alpha, beta", ["beta", "alpha"], ""),
        ("alpha, alpha", ["alpha"], ""),
        ("alpha", ["gamma", "alpha", "beta"], " Also equipped now: beta, gamma."),
        ("alpha, beta", ["beta"], " No longer equipped: alpha."),
        ("alpha", [], " No longer equipped: alpha."),
        ("z", ["y", "x"], " Also equipped now: x, y. No longer equipped: z."),
    ],
)
def test_equipped_difference(wake, monkeypatch, listed, current, change):
    _catalog(wake, monkeypatch, current)
    wake.path.write_text(f"## Skills\n\nEquipped: {listed}\n")
    assert wake.build(SUBJECT) == "Channels" + ("\n\n" + PREFIX + change if change else "")


@pytest.mark.parametrize("runtime", ["claude_sdk", "codex_cli"])
@pytest.mark.parametrize("transport", ["sdk", "tmux"])
def test_compiled_prompt_matches_on_every_transport(wake, monkeypatch, runtime, transport):
    wake.registry.update(SUBJECT, runtime=runtime, transport=transport)
    # Keep the existing bind directive deterministic for byte comparisons.
    monkeypatch.setattr(api, "uuid", SimpleNamespace(uuid4=lambda: SimpleNamespace(hex="a" * 32)))
    path = wake.path
    if runtime == "codex_cli":
        path = path.parent / ".codex" / "AGENTS.md"
        path.parent.mkdir()
        wake.path.write_text("Equipped: unrelated\n")

    wake.store.register("shared-skill", shared=True)
    wake.store.register("opt-out", shared=True)
    wake.store.assign_to_agent(SUBJECT, "opt-out")
    wake.store.set_agent_skill_enabled(SUBJECT, "opt-out", False)
    original = {reason: wake.build(SUBJECT, reason) for reason in WakeReason}
    prompt = wake.registry.build_system_prompt(SUBJECT, skill_store=wake.store)
    assert "shared-skill" in prompt and "opt-out" not in prompt
    path.write_text(prompt)
    before = path.stat()
    for reason in WakeReason:
        assert wake.build(SUBJECT, reason).encode() == original[reason].encode()

    wake.store.register("extra")
    wake.store.assign_to_agent(SUBJECT, "extra")
    wake.store.assign_to_agent(SUBJECT, "shared-skill")
    assert wake.store.set_agent_skill_enabled(SUBJECT, "shared-skill", False)
    expected = (
        f"Skill list in {path.name} is out of date. "
        "Also equipped now: extra. No longer equipped: shared-skill."
    )
    for reason in WakeReason:
        assert wake.build(SUBJECT, reason) == original[reason] + "\n\n" + expected
    assert path.read_text() == prompt
    assert path.stat().st_ino == before.st_ino
    assert path.stat().st_mtime_ns == before.st_mtime_ns


@pytest.mark.parametrize("enabled", [True, False])
def test_codex_uses_only_its_private_home(wake, monkeypatch, tmp_path, enabled):
    home = tmp_path / "custom"
    wake.registry.update(SUBJECT, runtime="codex_cli", codex_home=str(home))
    monkeypatch.setenv(PER_AGENT_CODEX_HOME_ENV, "1" if enabled else "0")
    for folder in (home, tmp_path / "shared", wake.path.parent / ".codex"):
        folder.mkdir()
        (folder / "AGENTS.md").write_text(f"Equipped: {folder.name}-skill\n")
    _catalog(wake, monkeypatch, [])
    text = wake.build(SUBJECT)
    if enabled:
        assert text.endswith(
            "Skill list in AGENTS.md is out of date. No longer equipped: custom-skill."
        )
    else:
        assert "out of date" not in text


def test_refresh_and_preview_do_not_read_or_duplicate_the_line(wake, monkeypatch):
    wake.path.write_text("Equipped: old\n")
    materialize = _catalog(wake, monkeypatch, ["new"])
    opened = []
    real_open = os.open

    def track(path, flags, *args, **kwargs):
        if str(path).endswith("CLAUDE.md"):
            opened.append(flags)
        return real_open(path, flags, *args, **kwargs)

    monkeypatch.setattr(os, "open", track)
    refresh = closure(wake.app, "_refresh_streaming_wake_context")
    config = SimpleNamespace(api_readiness=SimpleNamespace(attached=True))
    for _ in range(2):
        assert refresh(SUBJECT, config) == "Channels"
    prompt = defer_wake(config, lambda: wake.build(SUBJECT))
    assert not opened
    materialize.assert_not_called()
    expected = "Channels\n\n" + PREFIX + " Also equipped now: new. No longer equipped: old."
    assert render_prompt(prompt) == render_prompt(prompt) == expected
    assert config.wake_context == "Channels"
    materialize.assert_called_once_with(SUBJECT)
    assert len(opened) == 1
    assert not opened[0] & (os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_TRUNC)


def test_unsafe_names_never_reach_the_wake(wake, monkeypatch):
    unsafe = ["bad name", "a--b", "-b", "c-", "BAD", "x_y", "a/b", "`run`", "a" * 65, "λ"]
    wake.path.write_text("Equipped: first-1, " + ", ".join(unsafe) + "\r\n")
    _catalog(wake, monkeypatch, ["second-2", "unsafe text"])
    assert wake.build(SUBJECT) == (
        "Channels\n\n" + PREFIX + " Also equipped now: second-2. No longer equipped: first-1."
    )


@pytest.mark.parametrize("name", ["one, two", "one\ntwo", " one "])
def test_ambiguous_catalog_name_does_not_make_a_fresh_file_stale(wake, monkeypatch, name):
    _catalog(wake, monkeypatch, [name])
    wake.path.write_text(wake.registry.build_system_prompt(SUBJECT, skill_store=wake.store))
    assert wake.build(SUBJECT) == "Channels"


def test_long_lists_count_omitted_names_in_each_direction(wake, monkeypatch):
    old = [f"old-{n:060}" for n in range(400)]
    new = [f"new-{n:060}" for n in range(500)]
    wake.path.write_text("Equipped: " + ", ".join(old))
    _catalog(wake, monkeypatch, new)
    line = wake.build(SUBJECT).removeprefix("Channels\n\n")
    assert len(line) <= 512
    assert line == (
        f"{PREFIX} Also equipped now: {', '.join(new[:3])} and 497 more. "
        f"No longer equipped: {', '.join(old[:3])} and 397 more."
    )


@pytest.mark.parametrize(
    "case",
    [
        "missing",
        "absent",
        "duplicate",
        "invalid-utf8",
        "too-large",
        "unreadable",
        "link",
        "directory",
        "pipe",
    ],
)
def test_unavailable_or_ambiguous_list_is_silent(wake, monkeypatch, case):
    path = wake.path
    if case == "absent":
        path.write_text("No list here. Equipped: old\n")
    elif case == "duplicate":
        path.write_text("Equipped: old\nEquipped: other\n")
    elif case == "invalid-utf8":
        path.write_bytes(b"Equipped: old\n\xff")
    elif case == "too-large":
        path.write_text("Equipped: old\n" + "x" * (256 * 1024))
    elif case == "unreadable":
        path.write_text("Equipped: old\n")
        real_open = os.open

        def denied(name, *args, **kwargs):
            if str(name).endswith("CLAUDE.md"):
                raise PermissionError
            return real_open(name, *args, **kwargs)

        monkeypatch.setattr(os, "open", denied)
    elif case == "link":
        other = path.parent.parent / "outside"
        other.write_text("Equipped: old\n")
        path.symlink_to(other)
    elif case == "directory":
        path.mkdir()
    elif case == "pipe":
        os.mkfifo(path)
    materialize = _catalog(wake, monkeypatch, ["new"])
    assert wake.build(SUBJECT) == "Channels"
    materialize.assert_not_called()


def test_store_error_preserves_the_wake(wake, monkeypatch):
    wake.path.write_text("Equipped: old\n")
    materialize = _catalog(wake, monkeypatch, [])
    materialize.side_effect = RuntimeError("store unavailable")
    assert wake.build(SUBJECT) == "Channels"
    materialize.assert_called_once_with(SUBJECT)
