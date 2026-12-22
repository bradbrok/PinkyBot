"""Per-agent fallback model: selection rules, storage, launch flags, and persistence."""

from __future__ import annotations

import shlex
import sqlite3
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import claude_agent_sdk
import pytest
from fastapi.testclient import TestClient

from pinky_daemon import claude_session_env, runtime_model_catalog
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
ENDPOINT_SELECTORS = ("ANTHROPIC_BASE_URL", *claude_session_env.PROVIDER_SWITCHES)


@pytest.fixture(autouse=True)
def clear_inherited_provider(monkeypatch):
    for name in (*ENDPOINT_SELECTORS, "ANTHROPIC_DEFAULT_OPUS_MODEL"):
        monkeypatch.delenv(name, raising=False)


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
    (OLDER, ""),  # every older one is dearer
    ("claude-opus-5", "claude-opus-4-7"),  # the inactive 4.8 is skipped
    ("claude-opus-4-8", "claude-opus-4-7"),  # a retired main model still has one
    ("claude-opus-4-6", ""),  # the only older one has a smaller window
    ("claude-fable-5-2", ""),  # 5.1 is dearer, and mythos is another family
    ("claude-sonnet-5-5", ""),  # dearer on cache reads alone still counts as dearer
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


@pytest.mark.parametrize("alias", ["opus", "sonnet", "haiku"])
@pytest.mark.parametrize("tier", ["", "[1m]"])
def test_alias_needs_explicit_fallback_with_stock_catalog(tmp_path, alias, tier):
    registry = AgentRegistry(db_path=str(tmp_path / "agents.db"))
    runtime_model_catalog.bind_registry(registry)
    try:
        assert resolve_fallback_model("auto", alias + tier) == ""
        assert resolve_fallback_model(OLDER, alias + tier) == OLDER
    finally:
        runtime_model_catalog.reset_for_tests()
        registry.close()


@pytest.mark.parametrize("case", ["deactivated", "override"])
def test_alias_cannot_be_inferred_from_active_rows(monkeypatch, case):
    rows = [_row("claude-opus-6", active=int(case != "deactivated")), _row(MAIN), _row(OLDER)]
    monkeypatch.setattr("pinky_daemon.fallback_model.list_provider_models", lambda _: rows)
    if case == "override":
        monkeypatch.setenv("ANTHROPIC_DEFAULT_OPUS_MODEL", OLDER)
    assert resolve_fallback_model("auto", "opus") == ""
    # The explicit ID might coincide with the catalog's guess for this alias.
    assert resolve_fallback_model(MAIN, "opus") == MAIN


@pytest.mark.parametrize("invalid", [
    {"input_price": None}, {"cached_input_price": -1}, {"context_window": 0},
    {"context_window": None}, {"context_window": True},
])
def test_auto_rejects_invalid_main_row(monkeypatch, invalid):
    rows = [{**_row(MAIN), **invalid}, _row(OLDER)]
    monkeypatch.setattr("pinky_daemon.fallback_model.list_provider_models", lambda _: rows)
    assert resolve_fallback_model("auto", MAIN) == ""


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
    (MAIN, MAIN), (f"{MAIN}[1m]", MAIN), ("opus", "opus[1m]"),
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
    ({"model": "opus[1m]"}, ("opus[1m]", None)),
    ({"model": f"{MAIN}[1m]"}, (f"{MAIN}[1m]", f"{OLDER}[1m]")),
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


async def _streaming_models(tmp_path, monkeypatch, setting):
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
    return options.model, options.fallback_model


@pytest.mark.parametrize("setting,expected", [("auto", OLDER), ("off", None)])
async def test_streaming_session_options(tmp_path, monkeypatch, catalog, setting, expected):
    assert await _streaming_models(tmp_path, monkeypatch, setting) == (MAIN, expected)


async def _one_shot_models(monkeypatch, config):
    captured = []

    async def fake_query(*, prompt, options):
        captured.append(options)
        if False:
            yield

    monkeypatch.setattr(claude_agent_sdk, "query", fake_query)
    await SDKRunner(SDKRunnerConfig(model=MAIN, **config)).run("test")
    return captured[0].model, captured[0].fallback_model


@pytest.mark.parametrize("config,expected", [
    ({"fallback_model": "auto"}, OLDER),
    ({"fallback_model": "auto", "provider_url": "https://proxy.example/v1"}, None),
    ({}, None),
])
async def test_sdk_runner_options(monkeypatch, catalog, config, expected):
    assert await _one_shot_models(monkeypatch, config) == (MAIN, expected)


@pytest.mark.parametrize("selector", ENDPOINT_SELECTORS)
@pytest.mark.parametrize("transport", ["tmux", "streaming", "one-shot"])
@pytest.mark.parametrize("setting,expected", [("auto", None), ("vendor/other", "vendor/other")])
async def test_inherited_endpoint_needs_explicit_fallback(
    tmp_path, monkeypatch, catalog, selector, transport, setting, expected,
):
    endpoint = "https://proxy.example" if selector == "ANTHROPIC_BASE_URL" else "1"
    monkeypatch.setenv(selector, endpoint)
    if transport == "tmux":
        models = _models(_tmux(tmp_path, monkeypatch, fallback_model=setting))
    elif transport == "streaming":
        models = await _streaming_models(tmp_path, monkeypatch, setting)
    else:
        models = await _one_shot_models(monkeypatch, {"fallback_model": setting})
    assert models == (MAIN, expected)


@pytest.mark.parametrize("disabled", ["0", "false", "no", "off", ""])
def test_disabled_provider_switches_keep_auto(monkeypatch, catalog, disabled):
    monkeypatch.setenv("ANTHROPIC_BASE_URL", " ")
    for selector in claude_session_env.PROVIDER_SWITCHES:
        monkeypatch.setenv(selector, disabled)
    assert resolve_fallback_model("auto", MAIN) == OLDER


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
async def test_live_switch_keeps_launch_fallback_without_restart(daemon, monkeypatch, transport):
    d = daemon("off")
    monkeypatch.setenv("HOME", str(d.root))
    monkeypatch.setattr("pinky_daemon.fallback_model.list_provider_models", lambda _: ROWS)
    target = "claude-sonnet-5-5"
    # Both models have the same window, but a new launch would drop the Opus fallback.
    assert resolve_fallback_model("auto", target) == ""
    d.agents.update("normal", runtime="claude_sdk", transport=transport,
                    model=MAIN, fallback_model="auto")
    config = StreamingSessionConfig(
        agent_name="normal", working_dir=str(d.root / "normal"), resume_handle="transcript",
        model=MAIN, fallback_model="auto",
    )
    launches = []
    live = AsyncMock(return_value=True)
    if transport == "tmux":
        session = TmuxSession(config, tmux_control=_make_mock_tmux())
        monkeypatch.setattr(session, "_type_repl_command", live)

        async def connect():
            launches.append(_models(session))
            session._state_machine._state = SessionState.CONNECTED

        monkeypatch.setattr(session, "connect", connect)
    else:
        session = StreamingSession(config)
        monkeypatch.setattr(session, "_reader_loop", AsyncMock())
        monkeypatch.setattr(session, "_query_unrouted", AsyncMock())

        def client(options):
            launches.append((options.model, options.fallback_model))
            return SimpleNamespace(
                connect=AsyncMock(), disconnect=AsyncMock(), set_model=live,
                get_context_usage=AsyncMock(return_value={"maxTokens": 1_000_000}),
            )

        monkeypatch.setattr(claude_agent_sdk, "ClaudeSDKClient", client)

    await session.connect()
    assert launches == [(MAIN, OLDER)]
    d.app.state.broker.register_streaming("normal", session, label="main")
    switch = closure(d.app, "set_streaming_model")
    result = await switch("normal", SetModelRequest(model=target))

    live.assert_awaited_once()
    assert live.await_args.args[0] == (target if transport == "sdk" else f"/model {target}")
    assert d.agents.get("normal").model == target
    assert result == {"updated": True, "agent": "normal", "model": target,
                      "restarted": False, "applied": "live"}
    assert launches == [(MAIN, OLDER)]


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
