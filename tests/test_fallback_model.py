"""Per-agent fallback model: selection rules, storage, launch flags, and persistence."""

from __future__ import annotations

import asyncio
import shlex
import sqlite3
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import claude_agent_sdk
import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient

from pinky_daemon import runtime_model_catalog
from pinky_daemon.agent_registry import AgentRegistry
from pinky_daemon.api_models import CloneWorkerRequest, SetModelRequest, SpawnSessionRequest
from pinky_daemon.fallback_model import resolve_fallback_model, validate_fallback_model
from pinky_daemon.model_roster import load_bundled
from pinky_daemon.sdk_runner import SDKRunner, SDKRunnerConfig
from pinky_daemon.session_store import SessionStore
from pinky_daemon.sessions import SessionManager
from pinky_daemon.streaming_session import StreamingSession, StreamingSessionConfig
from pinky_daemon.tmux_session import TmuxSession
from pinky_daemon.transport_state import SessionState
from pinky_daemon.turn_response import TurnResponse
from tests.isolated_policy_support import closure
from tests.isolated_policy_support import daemon as daemon
from tests.test_tmux_session import _make_mock_tmux, _seed_inflight

AGENT = "sample"
MAIN = "claude-opus-5-6"
OLDER = "claude-opus-5-5"


def _row(model_id, price=(4, 20, 0.2, 5, 8), *, window=1_000_000, active=1):
    fields = ("input_price", "output_price", "cached_input_price",
              "cache_write_5m_price", "cache_write_1h_price")
    return {"id": f"anthropic/{model_id}", "provider": "anthropic", "model_id": model_id,
            "context_window": window, "active": active, **dict(zip(fields, price))}


# Fixed rows: the shipped catalog changes often and must not decide these tests.
ROWS = [
    _row("claude-fable-5-2", (8, 40, 0.2, 10, 16)),
    _row("claude-mythos-5-1", (8, 40, 0.2, 10, 16)),
    _row("claude-fable-5-1", (10, 50, 0.25, 12.5, 20)),
    _row(MAIN),
    _row(OLDER),
    _row("claude-opus-5", (5, 25, 0.5, 6.25, 10)),
    _row("claude-opus-4-8", (5, 25, 0.5, 6.25, 10), active=0),
    _row("claude-opus-4-7", (5, 25, 0.5, 6.25, 10)),
    _row("claude-opus-4-6", (5, 25, 0.5, 6.25, 10)),
    _row("claude-opus-4-5", (5, 25, 0.5, 6.25, 10), window=200_000),
    _row("claude-sonnet-5-5", (2, 10, 0.1, 2.5, 4)),
    _row("claude-sonnet-5", (2, 10, 0.2, 2.5, 4)),
    _row("claude-haiku-5-5", (0.1, 0.5, 0.01, 0.125, 0.2)),
    _row("claude-haiku-4-5", (1, 5, 0.1, 1.25, 2), window=200_000),
]


@pytest.fixture
def catalog():
    def list_models(*, provider="", active_only=True):
        return [dict(r) for r in ROWS
                if r["provider"] == provider and (r["active"] or not active_only)]

    runtime_model_catalog.bind_registry(SimpleNamespace(
        list_models=list_models,
        get_1m_models=lambda: {r["model_id"] for r in ROWS if r["context_window"] >= 1_000_000},
        get_model=lambda model_id: next((r for r in ROWS if r["model_id"] == model_id), None),
    ))
    yield
    runtime_model_catalog.reset_for_tests()


# ── Selection ──────────────────────────────────────────────────────────────


@pytest.mark.parametrize("main,expected", [
    (MAIN, OLDER),
    (f" {MAIN}[1m] ", f"{OLDER}[1m]"),  # the context tier carries over
    ("claude-opus-5-6-20261221", OLDER),
    ("opus", OLDER),  # an alias means the newest active model of its family
    ("opus[1m]", f"{OLDER}[1m]"),
    (OLDER, ""),  # every older one is dearer
    ("claude-opus-5", "claude-opus-4-7"),  # the inactive 4.8 is skipped
    ("claude-opus-4-8", "claude-opus-4-7"),  # a retired main model still has one
    ("claude-opus-4-6", ""),  # the only older one has a smaller window
    ("claude-fable-5-2", ""),  # 5.1 is dearer, and mythos is another family
    ("claude-sonnet-5-5", ""),  # dearer on cache reads alone still counts as dearer
    ("haiku", ""),
    ("claude-opus-9", ""),  # unknown price
    ("llama3.2", ""),
    ("default", ""),
    ("", ""),
])
def test_auto_picks_next_older_same_family_never_dearer(catalog, main, expected):
    assert resolve_fallback_model("auto", main) == expected


def test_auto_prefers_exact_date_and_rejects_ambiguous_dates(monkeypatch):
    dated = f"{MAIN}-20261221"
    rows = [_row(MAIN), _row(dated, (1, 1, 0.1, 1, 1)), _row(OLDER)]
    monkeypatch.setattr("pinky_daemon.fallback_model.list_provider_models", lambda _: rows)
    assert resolve_fallback_model("auto", dated) == ""
    assert resolve_fallback_model("auto", MAIN) == OLDER
    assert resolve_fallback_model("auto", f"{MAIN}-20261220") == ""
    rows.pop(0)
    rows[0] = _row(dated)
    assert resolve_fallback_model("auto", MAIN) == OLDER
    rows.append(_row(f"{MAIN}-20261220"))
    assert resolve_fallback_model("auto", MAIN) == ""
    assert resolve_fallback_model("auto", "opus") == ""


@pytest.mark.parametrize("invalid", [
    {"input_price": None}, {"cached_input_price": -1}, {"context_window": 0},
    {"context_window": None}, {"context_window": True},
])
def test_auto_does_not_skip_invalid_newest_row(monkeypatch, invalid):
    newest = {**_row("claude-opus-6"), **invalid}
    rows = [newest, _row(MAIN), _row(OLDER)]
    monkeypatch.setattr("pinky_daemon.fallback_model.list_provider_models", lambda _: rows)
    assert resolve_fallback_model("auto", "opus") == ""
    assert resolve_fallback_model("auto", "claude-opus-6") == ""
    newest["active"] = 0
    assert resolve_fallback_model("auto", "opus") == OLDER


def test_explicit_smaller_window_is_used_and_logged(catalog, capsys):
    small = "claude-haiku-4-5"
    assert resolve_fallback_model(small, MAIN) == small
    assert "smaller context window" in capsys.readouterr().err


def test_auto_rules_hold_for_every_model_in_the_shipped_catalog(tmp_path):
    registry = AgentRegistry(db_path=str(tmp_path / "agents.db"))
    runtime_model_catalog.bind_registry(registry)
    rows = {r.model_id: r for r in load_bundled().models if r.provider == "anthropic"}
    try:
        for model_id, row in rows.items():
            chosen = resolve_fallback_model("auto", model_id)
            if not chosen:
                continue
            fallback = rows[chosen]
            assert chosen != model_id and fallback.active
            assert chosen.split("-")[:2] == model_id.split("-")[:2]
            assert fallback.context_window >= row.context_window
            for rate in ("input", "output", "cached_input", "cache_write_5m", "cache_write_1h"):
                assert getattr(fallback.pricing, rate) <= getattr(row.pricing, rate)
        assert any(resolve_fallback_model("auto", model_id) for model_id in rows)
    finally:
        runtime_model_catalog.reset_for_tests()
        registry.close()


def test_auto_without_a_readable_catalog_means_no_fallback():
    runtime_model_catalog.reset_for_tests()
    assert resolve_fallback_model("auto", MAIN) == ""
    runtime_model_catalog.bind_registry(
        SimpleNamespace(list_models=MagicMock(side_effect=sqlite3.OperationalError("locked")))
    )
    try:
        assert resolve_fallback_model("auto", MAIN) == ""
        assert resolve_fallback_model(OLDER, MAIN) == OLDER
    finally:
        runtime_model_catalog.reset_for_tests()


@pytest.mark.parametrize("setting", ["off", "", None])
def test_off_and_unset_mean_no_fallback(catalog, setting):
    assert resolve_fallback_model(setting, MAIN) == ""


@pytest.mark.parametrize("setting,main", [
    (MAIN, MAIN), (f"{MAIN}[1m]", MAIN), ("opus", MAIN), (MAIN, "opus"),
])
def test_same_model_as_main_is_omitted(catalog, setting, main):
    assert resolve_fallback_model(setting, main) == ""


def test_explicit_dearer_model_is_used_and_logged(catalog, capsys):
    assert resolve_fallback_model("claude-sonnet-5-5", MAIN) == "claude-sonnet-5-5"
    assert "costs more" not in capsys.readouterr().err
    assert resolve_fallback_model("claude-opus-5", MAIN) == "claude-opus-5"
    assert "fallback model claude-opus-5 costs more than claude-opus-5-6" in capsys.readouterr().err


@pytest.mark.parametrize("provider", [
    {"provider_url": "https://proxy.example/v1"}, {"provider_key": "k"},
])
def test_custom_provider_needs_an_explicit_id(catalog, provider):
    assert resolve_fallback_model("auto", MAIN, **provider) == ""
    assert resolve_fallback_model("vendor/other", MAIN, **provider) == "vendor/other"
    assert resolve_fallback_model("vendor/other", "vendor/other", **provider) == ""


def test_codex_never_gets_a_claude_fallback(catalog):
    assert resolve_fallback_model(OLDER, "gpt-6-sol", provider_url="codex_cli") == ""


@pytest.mark.parametrize("runtime", ["codex_cli", "opencode", "unknown", ""])
def test_only_claude_runtime_can_have_a_fallback(catalog, runtime):
    assert resolve_fallback_model("auto", MAIN, runtime=runtime) == ""
    assert resolve_fallback_model(OLDER, MAIN, runtime=runtime, provider_url="custom") == ""


def test_no_configured_main_model_means_no_fallback(catalog, capsys):
    """Without --model a resumed session keeps its saved model, so nothing pins the main one."""
    assert resolve_fallback_model(OLDER, "") == ""
    assert "no main model" in capsys.readouterr().err


@pytest.mark.parametrize("value,stored", [
    ("auto", "auto"), (" AUTO ", "auto"), ("Off", "off"), (OLDER, OLDER),
    (f"{OLDER}[1m]", f"{OLDER}[1m]"), ("vendor/model:tag", "vendor/model:tag"),
])
def test_validation_accepts_and_normalizes(value, stored):
    assert validate_fallback_model(value) == stored


@pytest.mark.parametrize("value", ["", "  ", "--model", "a b", "a,b", "a\nb", "x" * 201, 5, None])
def test_validation_refuses(value):
    with pytest.raises(ValueError, match="fallback_model"):
        validate_fallback_model(value)


# ── Storage and API ────────────────────────────────────────────────────────


def test_existing_db_migrates_to_auto(tmp_path):
    db_path = tmp_path / "agents.db"
    legacy = AgentRegistry(db_path=str(db_path))
    legacy.register(AGENT, working_dir=str(tmp_path / "agent"))
    legacy.close()
    with sqlite3.connect(db_path) as db:
        db.execute("ALTER TABLE agents DROP COLUMN fallback_model")
    upgraded = AgentRegistry(db_path=str(db_path))
    try:
        assert upgraded.get(AGENT).fallback_model == "auto"
    finally:
        upgraded.close()


def test_registry_roundtrip(tmp_path):
    registry = AgentRegistry(db_path=str(tmp_path / "agents.db"))
    try:
        assert registry.register(AGENT, working_dir=str(tmp_path / "a")).fallback_model == "auto"
        registry.update(AGENT, fallback_model="OFF")
        assert registry.get(AGENT).to_dict()["fallback_model"] == "off"
        registry.register(AGENT, display_name="Other change")
        assert registry.get(AGENT).fallback_model == "off"
        for write in (registry.update, registry.register):
            with pytest.raises(ValueError, match="fallback_model"):
                write(AGENT, fallback_model="--bad", display_name="Must not persist")
        assert registry.get(AGENT).display_name == "Other change"
        created = registry.register("two", working_dir=str(tmp_path / "b"), fallback_model=OLDER)
        assert created.fallback_model == OLDER
    finally:
        registry.close()


def test_api_read_create_and_update(tmp_path):
    from pinky_daemon.api import create_api

    app = create_api(max_sessions=10, default_working_dir=str(tmp_path),
                     db_path=str(tmp_path / "test.db"))
    try:
        with TestClient(app) as client:
            for name, extra, expected in ((AGENT, {}, "auto"),
                                          ("two", {"fallback_model": "off"}, "off")):
                created = client.post("/agents", json={
                    "name": name, "working_dir": str(tmp_path / name), **extra})
                assert created.status_code == 200, created.text
                assert client.get(f"/agents/{name}").json()["fallback_model"] == expected
            assert client.put(f"/agents/{AGENT}", json={"fallback_model": OLDER}).status_code == 200
            assert client.put(f"/agents/{AGENT}", json={"display_name": "x"}).status_code == 200
            assert client.get(f"/agents/{AGENT}").json()["fallback_model"] == OLDER
            refused = client.put(f"/agents/{AGENT}", json={"fallback_model": "--bad"})
            assert refused.status_code == 422 and "fallback_model must be" in refused.text
            assert client.get(f"/agents/{AGENT}").json()["fallback_model"] == OLDER
    finally:
        app.state.store_catalog.close()


@pytest.mark.real_auth
async def test_launch_config_follows_the_stored_setting(daemon):
    d = daemon("off")
    d.agents.update("tenant", runtime="claude_sdk", transport="tmux", model=MAIN)
    session = await closure(d.app, "_prepare_streaming_session")("tenant")
    assert session._config.fallback_model == "auto"
    d.agents.update("tenant", fallback_model="off")
    d.app.state._refresh_streaming_launch_config("tenant", session)
    assert session._config.fallback_model == "off"


# ── Launch ─────────────────────────────────────────────────────────────────


def _tmux(tmp_path, monkeypatch, registry=None, **config):
    monkeypatch.setenv("HOME", str(tmp_path))
    config = {"model": MAIN, "fallback_model": "auto", **config}
    work = tmp_path / "work"
    work.mkdir(exist_ok=True)
    return TmuxSession(
        StreamingSessionConfig(agent_name=AGENT, working_dir=str(work), **config),
        tmux_control=_make_mock_tmux(), registry=registry,
    )


def _models(session):
    argv = shlex.split(session._build_claude_cmd())
    return tuple(argv[argv.index(flag) + 1] if flag in argv else None
                 for flag in ("--model", "--fallback-model"))


@pytest.mark.parametrize("config,expected", [
    ({}, (MAIN, OLDER)),
    ({"model": "opus[1m]"}, ("opus[1m]", f"{OLDER}[1m]")),
    ({"fallback_model": "off"}, (MAIN, None)),
    ({"fallback_model": MAIN}, (MAIN, None)),
    ({"fallback_model": "claude-sonnet-5-5"}, (MAIN, "claude-sonnet-5-5")),
    ({"provider_url": "https://proxy.example/v1"}, (MAIN, None)),
    ({"provider_key": "k", "fallback_model": "vendor/other"}, (MAIN, "vendor/other")),
])
def test_tmux_command(tmp_path, monkeypatch, catalog, config, expected):
    assert _models(_tmux(tmp_path, monkeypatch, **config)) == expected


def test_tmux_command_is_unchanged_for_an_unset_config(tmp_path, monkeypatch, catalog):
    session = _tmux(tmp_path, monkeypatch, fallback_model=StreamingSessionConfig().fallback_model)
    assert "--fallback-model" not in session._build_claude_cmd()


@pytest.mark.parametrize("setting,expected", [("auto", OLDER), ("off", None)])
async def test_streaming_session_options(tmp_path, monkeypatch, catalog, setting, expected):
    client = SimpleNamespace(connect=AsyncMock(side_effect=RuntimeError("captured")),
                             disconnect=AsyncMock())
    factory = MagicMock(return_value=client)
    monkeypatch.setattr("claude_agent_sdk.ClaudeSDKClient", factory)
    session = StreamingSession(StreamingSessionConfig(
        agent_name=AGENT, working_dir=str(tmp_path), model=MAIN, fallback_model=setting,
    ))
    with pytest.raises(RuntimeError):
        await session.connect()
    options = factory.call_args.args[0]
    assert (options.model, options.fallback_model) == (MAIN, expected)


@pytest.mark.parametrize("config,expected", [
    ({"fallback_model": "auto"}, OLDER),
    ({"fallback_model": "auto", "provider_url": "https://proxy.example/v1"}, None),
    ({}, None),
])
async def test_sdk_runner_options(monkeypatch, catalog, config, expected):
    captured = []

    async def fake_query(*, prompt, options):
        captured.append(options)
        if False:
            yield

    monkeypatch.setattr(claude_agent_sdk, "query", fake_query)
    await SDKRunner(SDKRunnerConfig(model=MAIN, **config)).run("test")
    assert (captured[0].model, captured[0].fallback_model) == (MAIN, expected)


def test_worker_sessions_keep_the_setting_across_a_daemon_restart(tmp_path):
    registry = AgentRegistry(db_path=str(tmp_path / "agents.db"))
    registry.register(AGENT, working_dir=str(tmp_path / "a"), fallback_model=OLDER)
    store = SessionStore(db_path=str(tmp_path / "sessions.db"))
    try:
        created = SessionManager(store=store, agent_registry=registry).create(
            session_id="w1", model=MAIN, working_dir=str(tmp_path), agent_name=AGENT,
            fallback_model=OLDER,
        )
        assert created._runner._config.fallback_model == OLDER
        restored = SessionManager(store=store, agent_registry=registry).get("w1")
        assert restored._runner._config.fallback_model == OLDER
        assert restored.model == MAIN
    finally:
        store.close()
        registry.close()


@pytest.mark.parametrize("route", ["spawn", "clone", "restore"])
@pytest.mark.parametrize("setting", ["auto", OLDER])
async def test_codex_worker_never_passes_fallback(daemon, monkeypatch, route, setting):
    d = daemon("off")
    monkeypatch.setattr("pinky_daemon.fallback_model.list_provider_models", lambda _: ROWS)
    d.agents.update("normal", runtime="codex_cli", provider_url="",
                    model=MAIN, fallback_model=setting)
    manager = d.app.state.manager
    spawn = closure(d.app, "spawn_agent_session")
    result = await spawn("normal", SpawnSessionRequest(session_type="main"))
    session = manager.get(result["session"]["id"])
    if route == "clone":
        session._sdk_session_id = "transcript"
        monkeypatch.setattr(claude_agent_sdk, "fork_session", lambda *a, **kw:
                            SimpleNamespace(session_id="fork"))
        monkeypatch.setattr(type(session), "send", AsyncMock())
        clone = await closure(d.app, "clone_worker")("normal", CloneWorkerRequest(task="test"))
        session = manager.get(clone["worker_session_id"])
    elif route == "restore":
        session = SessionManager(store=manager._store, agent_registry=d.agents).get(session.id)

    options_seen = []

    async def query(*, prompt, options):
        options_seen.append(options)
        if False:
            yield

    monkeypatch.setattr(claude_agent_sdk, "query", query)
    await session._runner.run("test")
    assert options_seen[0].fallback_model is None


@pytest.mark.parametrize("transport", ["sdk", "tmux"])
@pytest.mark.parametrize("case", [
    "changed", "unchanged", "busy", "unsaved", "refreshed", "provider", "blank",
    "rejected", "arrival", "injection", "control", "failed", "stale", "slipped", "busy_same",
])
async def test_live_model_switch_keeps_launch_flag_in_sync(daemon, monkeypatch, transport, case):
    d = daemon("off")
    monkeypatch.setenv("HOME", str(d.root))
    monkeypatch.setenv("PINKY_SESSION_CLASS_REBUILD", "1" if case == "refreshed" else "0")
    monkeypatch.setattr("pinky_daemon.fallback_model.list_provider_models", lambda _: ROWS)
    monkeypatch.setenv("PINKY_MODEL_RUNTIME_GUARD", "0")
    target = "claude-sonnet-5-5"
    setting = OLDER if case in {"unchanged", "provider", "busy_same"} else "auto"
    d.agents.update("normal", runtime="claude_sdk", transport=transport,
                    model=MAIN, fallback_model=setting)
    config = StreamingSessionConfig(
        agent_name="normal", working_dir=str(d.root / "normal"), resume_handle="transcript",
        model=MAIN, fallback_model=setting,
    )
    if case == "provider":
        # Switching to the explicit fallback must remove that flag, even with
        # a provider default that would otherwise restore the previous main.
        target = OLDER
        config.provider_url = "https://proxy.example/v1"
        d.agents.update("normal", provider_url=config.provider_url, provider_model=MAIN)
    launches = []
    live = AsyncMock(return_value=True)
    delivered = []
    if transport == "tmux":
        session = TmuxSession(config, tmux_control=_make_mock_tmux())
        monkeypatch.setattr(session, "_has_prior_transcript", lambda: True)
        monkeypatch.setattr(session, "_type_repl_command", live)

        async def connect():
            launches.append((*_models(session), session._last_launch_used_continue))
            session._state_machine._state = SessionState.CONNECTED

        monkeypatch.setattr(session, "connect", connect)
    else:
        session = StreamingSession(config)
        session._reported_context_max_tokens = 967_000
        monkeypatch.setattr(session, "_reader_loop", AsyncMock())
        monkeypatch.setattr(session, "_query_unrouted", AsyncMock())

        def client(options):
            launches.append((options.model, options.fallback_model, options.resume == "transcript"))
            generation = len(launches)
            return SimpleNamespace(
                connect=AsyncMock(), disconnect=AsyncMock(), set_model=live,
                query=AsyncMock(side_effect=lambda text: delivered.append((generation, text))),
                get_context_usage=AsyncMock(return_value={"maxTokens": 1_000_000}),
            )

        monkeypatch.setattr(claude_agent_sdk, "ClaudeSDKClient", client)

    await session.connect()
    assert launches == [(MAIN, OLDER, True)]
    d.app.state.broker.register_streaming("normal", session, label="main")
    d.agents.set_streaming_session_id("normal", session.resume_handle, label="main")
    if case != "unsaved":
        d.agents.set_context("normal", task="saved", metadata={"source": "save_my_context"},
                             updated_by=session.resume_handle)
    if case == "refreshed":
        # A config refresh cannot change the flag of an already running process.
        d.agents.update("normal", fallback_model="off")
        d.app.state._refresh_streaming_launch_config("normal", session)
    switch = closure(d.app, "set_streaming_model")
    handle = session.resume_handle

    async def change():
        return await switch("normal", SetModelRequest(model=target))

    def assert_handle_kept():
        assert session.resume_handle == handle
        assert d.agents.get_streaming_session_id("normal", label="main") == handle

    def start_turn(*args, **kwargs):
        if transport == "tmux":
            _seed_inflight(session, meta={"platform": "telegram", "chat_id": "1"})
        else:
            session._pending_chats.append(("telegram", "1", ""))
        return True

    if case in {"blank", "rejected"}:
        target = " " if case == "blank" else "unknown-model"
        if transport == "tmux":
            session._tmux.capture_pane.return_value = SimpleNamespace(
                ok=True, stdout="Invalid model name",
            )
        else:
            live.side_effect = RuntimeError("unknown model")
        with pytest.raises(HTTPException) as exc:
            await change()
        assert exc.value.status_code == (500 if transport == "sdk" and case == "rejected" else 400)
        if case == "rejected":
            live.assert_awaited_once()
        assert d.agents.get("normal").model == session._config.model == MAIN
        assert len(launches) == 1
        assert_handle_kept()
        return

    if case == "stale":
        session.last_active += 86400
    if case in {"busy", "busy_same", "slipped"}:
        if case == "slipped":
            live.side_effect = start_turn
        else:
            start_turn()
        result = await change()
        assert not result["restarted"] and result["applied"] == "pending_restart"
        assert live.await_count == int(case == "slipped")
        assert d.agents.get("normal").model == session._config.model == target
        assert session._inflight_metas if transport == "tmux" else session._pending_chats
        assert len(launches) == 1
        assert_handle_kept()
        return

    if case == "failed":
        monkeypatch.setattr(session, "connect", AsyncMock(side_effect=RuntimeError("no launch")))
        with pytest.raises(HTTPException) as exc:
            await change()
        assert exc.value.status_code == 500 and "Failed to restart" in exc.value.detail
        live.assert_awaited_once()
        assert d.agents.get("normal").model == target
        assert_handle_kept()
        return

    if case in {"arrival", "injection", "control"}:
        paused, release = asyncio.Event(), asyncio.Event()
        reconnect = session.connect

        async def hold(*args, **kwargs):
            paused.set()
            await release.wait()
            if case == "control":
                return True
            await reconnect()

        if case == "control":
            live.side_effect = hold
        else:
            monkeypatch.setattr(session, "connect", hold)
        switching = asyncio.create_task(change())
        await asyncio.wait_for(paused.wait(), 3)
        if case == "injection":
            send = d.app.state.broker.inject_agent_message("peer", "normal", "during change")
        else:
            send = session.send("during change")
        arriving = asyncio.create_task(send)
        await asyncio.sleep(0)
        held = not arriving.done()
        release.set()
        result, accepted = await asyncio.wait_for(asyncio.gather(switching, arriving), 3)
        assert held
        assert accepted.delivered if case == "injection" else accepted
        if transport == "tmux":
            await session._deliver_turn(session._message_queue.get_nowait())
            session._tmux.paste_text.assert_awaited_once()
            assert session._tmux.paste_text.await_args.args[0].endswith("during change")
            assert session._message_queue.empty()
        else:
            assert len(delivered) == 1 and delivered[0][0] == 2
            assert delivered[0][1].endswith("during change")
    else:
        result = await change()
    assert d.agents.get("normal").model == session._config.model == target
    live.assert_awaited_once()
    assert live.await_args.args[0] == (target if transport == "sdk" else f"/model {target}")
    if transport == "sdk":
        assert session._reported_context_max_tokens == 0
    if case == "unchanged":
        assert not result["restarted"] and result["applied"] == "live"
        assert len(launches) == 1
    else:
        assert result["restarted"] and result["applied"] == "restarted"
        assert result["restart_reason"] == "fallback_change"
        assert launches[1:] == [(target, None, True)]
        assert_handle_kept()
        if case == "changed":
            await switch("normal", SetModelRequest(model=MAIN))
            assert launches[2:] == [(MAIN, OLDER, True)]


async def test_sdk_window_change_still_requires_save(daemon):
    d = daemon("off")
    d.agents.update("normal", runtime="claude_sdk", transport="sdk", model=MAIN)
    ss = StreamingSession(StreamingSessionConfig(agent_name="normal", model=MAIN))
    ss._state_machine._state = SessionState.CONNECTED
    ss._launched_fallback_model = OLDER
    ss._client = SimpleNamespace(
        set_model=AsyncMock(), get_context_usage=AsyncMock(return_value={"maxTokens": 1_000_000}),
    )
    d.app.state.broker.register_streaming("normal", ss, label="main")
    with pytest.raises(HTTPException) as exc:
        await closure(d.app, "set_streaming_model")(
            "normal", SetModelRequest(model="claude-haiku-4-5"),
        )
    assert exc.value.status_code == 409
    assert d.agents.get("normal").model == MAIN
    ss._client.set_model.assert_not_awaited()


# ── A fallback turn never becomes the agent's model ────────────────────────


async def test_turn_answered_by_fallback_does_not_change_the_main_model(
    tmp_path, monkeypatch, catalog,
):
    registry = AgentRegistry(db_path=str(tmp_path / "agents.db"))
    try:
        registry.register(AGENT, working_dir=str(tmp_path / "a"), model=MAIN)
        analytics = MagicMock()
        session = _tmux(tmp_path, monkeypatch, registry=registry)
        session._analytics_store = analytics
        assert _models(session) == (MAIN, OLDER)

        # The transcript names the model that really answered.
        _seed_inflight(session, meta={"platform": "telegram", "chat_id": "1"})
        await session._handle_turn_complete(TurnResponse(
            text="ok", stop_reason="end_turn", model=OLDER,
            usage={"input_tokens": 10, "output_tokens": 5},
        ))

        assert analytics.log_turn_usage.call_args.kwargs["model"] == OLDER
        assert registry.get(AGENT).model == MAIN
        assert session._config.model == MAIN
        project = session._project_dir()
        project.mkdir(parents=True)
        (project / "saved.jsonl").write_text("")
        command = session._build_claude_cmd()
        assert "--continue" in command  # a resume, where --model decides
        assert _models(session) == (MAIN, OLDER)
    finally:
        registry.close()
