"""load_skill declares a result-size limit in its tools/list _meta.

Claude Code saves an MCP tool result longer than the tool's limit (50,000 characters by default)
to a file and shows the model only a short preview. The limit is read from the tool's
definition, so load_skill must carry it there for a long skill body to stay inline.
"""

from __future__ import annotations

import asyncio

from pinky_self.server import LOAD_SKILL_RESULT_META, create_server

KEY = "anthropic/maxResultSizeChars"
CLIENT_DEFAULT_LIMIT = 50_000
CLIENT_MAX_LIMIT = 500_000


def _listed_tools():
    srv = create_server(agent_name="meta-tester", api_url="http://localhost:9999", tool_gates=[])
    return {tool.name: tool for tool in asyncio.run(srv.list_tools())}


def test_load_skill_definition_carries_the_result_size_meta():
    wire = _listed_tools()["load_skill"].model_dump(by_alias=True, exclude_none=True)
    assert wire["_meta"] == {KEY: LOAD_SKILL_RESULT_META[KEY]}


def test_result_size_limit_is_above_the_client_default_and_within_its_cap():
    assert CLIENT_DEFAULT_LIMIT < LOAD_SKILL_RESULT_META[KEY] <= CLIENT_MAX_LIMIT
