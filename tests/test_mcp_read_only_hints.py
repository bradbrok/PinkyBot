"""Read-only MCP annotations and concurrency at the tool and store boundaries."""

import asyncio
import inspect
import io
import json
import threading
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import Mock

import pytest
from mcp.shared.memory import create_connected_server_and_client_session

from pinky_calendar import server as calendar
from pinky_daemon import shared_mcp
from pinky_daemon.isolated_policy import ALL_TOOL_GATES
from pinky_memory import server as memory
from pinky_memory.store import ReflectionStore
from pinky_memory.types import Reflection
from pinky_messaging import server as messaging
from pinky_outreach import server as outreach
from pinky_self import server as self_server

SELF_READS = {
    "agent_status",
    "app_url",
    "check_inbox",
    "get_agent_card",
    "get_app_source",
    "get_attribution",
    "get_my_research_assignments",
    "get_next_task",
    "get_owner_profile",
    "get_presentation_template",
    "get_research_detail",
    "get_schedule",
    "get_task",
    "kb_get_wiki",
    "kb_search",
    "kb_stats",
    "list_agents",
    "list_apps",
    "list_available_skills",
    "list_call_requests",
    "list_my_schedules",
    "list_my_skills",
    "list_presentations",
    "list_research_topics",
    "list_triggers",
    "list_voice_calls",
    "load_my_context",
    "load_skill",
    "search_history",
    "who_am_i",
}
MEMORY_READS = {
    "introspect": {},
    "memory_links": {"reflection_id": "first"},
    "memory_query": {},
    "kg_query": {"entity": "project"},
    "kg_timeline": {"entity": "project"},
    "kg_connections": {"entity": "project"},
    "kg_what_changed": {"since": "2000-01-01"},
    "kg_find_contradictions": {},
    "kg_stats": {},
}


def _hinted(tools):
    return {t.name for t in tools if t.annotations and t.annotations.readOnlyHint is True}


@pytest.fixture
async def advertised(monkeypatch):
    monkeypatch.setattr(outreach, "TelegramAdapter", Mock())
    servers = {
        "self": self_server.create_server(agent_name="fixture", tool_gates=ALL_TOOL_GATES),
        "memory": memory.create_server(store=Mock(spec=ReflectionStore)),
        "shared_memory": memory.create_server(
            store_factory=Mock(),
            cross_agent_authorizer=lambda _: True,
        ),
        "messaging": messaging.create_server(agent_name="fixture"),
        "outreach": outreach.create_server(telegram_token="fixture"),
        "calendar": calendar.create_server(),
    }
    return {name: await server.list_tools() for name, server in servers.items()}


def test_exact_read_only_hints(advertised):
    assert {name: _hinted(tools) for name, tools in advertised.items()} == {
        "self": SELF_READS,
        "memory": set(MEMORY_READS),
        "shared_memory": set(MEMORY_READS),
        "messaging": set(),
        "outreach": {"list_platforms", "get_chat_info"},
        "calendar": set(),
    }


def test_no_mutating_verbs_hinted(advertised):
    verbs = set(
        "add apply block broadcast claim complete create delete deploy discard download ingest "
        "install invalidate mark post publish put react recall record reflect register remove "
        "reset restart save send set submit sweep update upload write".split()
    )
    for tools in advertised.values():
        for name in _hinted(tools):
            verb = name.removeprefix("kg_").removeprefix("kb_").split("_", 1)[0]
            assert verb not in verbs, name


async def test_five_hinted_calls_overlap(monkeypatch):
    # No request can return until all five GETs have reached the stub.
    barrier = threading.Barrier(5, timeout=10)

    def get(request, timeout):
        assert request.get_method() == "GET"
        assert request.selector == "/agents/fixture/triggers"
        barrier.wait()
        return io.BytesIO(b'{"triggers": []}')

    monkeypatch.setattr(self_server.urllib.request, "urlopen", get)
    server = self_server.create_server(agent_name="fixture", tool_gates=["triggers"])
    async with create_connected_server_and_client_session(server) as client:
        hints = _hinted((await client.list_tools()).tools)
        results = await asyncio.gather(*(client.call_tool("list_triggers", {}) for _ in range(5)))

    assert "list_triggers" in hints
    for result in results:
        assert not result.isError
        assert result.content[0].text == "No triggers configured."


def _row_counts(conn):
    tables = conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'").fetchall()
    return {
        name: conn.execute(f'SELECT COUNT(*) FROM "{name}"').fetchone()[0] for (name,) in tables
    }


def test_concurrent_memory_reads_share_one_cold_store(tmp_path, monkeypatch):
    path = str(tmp_path / "memory.db")
    seed = ReflectionStore(db_path=path)
    try:
        seed.insert(Reflection(id="first", content="First note"))
        seed.insert(Reflection(id="second", content="Second note"))
        seed.create_link("first", "second", 0.9)
        seed.kg_add("project", "uses", "library")
    finally:
        seed.close()

    opened = Mock(wraps=ReflectionStore)
    monkeypatch.setattr("pinky_memory.store.ReflectionStore", opened)
    pool = shared_mcp.MemoryStorePool(lambda _: path)
    barrier = threading.Barrier(len(MEMORY_READS), timeout=10)

    def factory(agent):
        assert agent == "fixture"
        barrier.wait()
        return pool.get_store(agent)

    server = memory.create_server(store_factory=factory)
    callbacks = {t.name: inspect.unwrap(t.fn) for t in server._tool_manager.list_tools()}

    def read(name):
        token = shared_mcp._current_agent.set("fixture")
        try:
            text = callbacks[name](**MEMORY_READS[name])
            if name == "introspect":
                text = text.split("\n\n", 1)[1].split("\n</memory-context>")[0]
            return name, json.loads(text)
        finally:
            shared_mcp._current_agent.reset(token)

    # Race all nine bodies at the factory independently of the server concurrency limit.
    try:
        with ThreadPoolExecutor(max_workers=len(MEMORY_READS)) as workers:
            first = dict(workers.map(read, MEMORY_READS))
            opened.assert_called_once_with(db_path=path)
            assert first["introspect"]["total_reflections"] == 2
            assert first["memory_links"]["links"][0]["id"] == "second"
            assert {r["id"] for r in first["memory_query"]["reflections"]} == {"first", "second"}
            assert first["kg_query"]["triples"][0]["object"] == "library"
            assert first["kg_timeline"]["timeline"][0]["predicate"] == "uses"
            assert first["kg_connections"]["outgoing"][0]["target"] == "library"
            assert first["kg_what_changed"]["counts"]["added"] == 1
            assert first["kg_find_contradictions"]["count"] == 0
            assert first["kg_stats"]["triples_active"] == 1

            conn = pool.get_store("fixture")._conn
            before = _row_counts(conn), conn.total_changes
            assert dict(workers.map(read, MEMORY_READS)) == first
            assert (_row_counts(conn), conn.total_changes) == before
            opened.assert_called_once()
    finally:
        pool.close_all()
