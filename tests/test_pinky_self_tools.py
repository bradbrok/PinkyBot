"""Tests for pinky_self MCP tool functions (mocked API).

Each tool's fn() is called directly with urllib.request.urlopen patched
to return preset JSON responses — no live daemon required.
"""
from __future__ import annotations

import inspect
import json
from unittest.mock import MagicMock, patch

import pytest

from pinky_self.server import create_server

# ── Fixture & helpers ──────────────────────────────────────────────────────────

@pytest.fixture
def srv():
    all_gates = [
        "extras", "kb", "research", "presentations", "triggers",
        "schedule", "skill-admin", "admin", "tasks-admin",
    ]
    return create_server(
        agent_name="barsik",
        api_url="http://localhost:9999",
        tool_gates=all_gates,
    )


def _tools(srv):
    return {t.name: inspect.unwrap(t.fn) for t in srv._tool_manager.list_tools()}


def _mock_api(responses: dict):
    """Patch urlopen so each path suffix maps to a JSON response.

    responses: {"/path": {...}} or {"/path": [list]}
    Last key "*" is used as fallback.
    """
    def _urlopen(req, timeout=30):
        url = req.full_url if hasattr(req, "full_url") else str(req)
        for path, data in responses.items():
            if path == "*" or url.endswith(path) or path in url:
                body = json.dumps(data).encode()
                resp = MagicMock()
                resp.read.return_value = body
                resp.__enter__ = lambda s: s
                resp.__exit__ = MagicMock(return_value=False)
                return resp
        # Default empty dict
        body = json.dumps({}).encode()
        resp = MagicMock()
        resp.read.return_value = body
        resp.__enter__ = lambda s: s
        resp.__exit__ = MagicMock(return_value=False)
        return resp
    return patch("urllib.request.urlopen", side_effect=_urlopen)


def _ok(data: dict):
    """Single-response mock (any path → data)."""
    return _mock_api({"*": data})


# ── who_am_i ──────────────────────────────────────────────────────────────────

class TestWhoAmI:
    def test_basic(self, srv):
        agent_resp = {
            "name": "barsik",
            "display_name": "Barsik",
            "model": "claude-opus-4-6",
            "permission_mode": "bypassPermissions",
            "working_dir": "data/agents/barsik",
            "groups": [],
        }
        settings_resp = {"agent": "barsik"}
        sessions_resp = [{"id": "sess-1", "context_used_pct": 42, "message_count": 10}]

        def _urlopen(req, timeout=30):
            url = req.full_url if hasattr(req, "full_url") else str(req)
            if "/settings/main-agent" in url:
                data = settings_resp
            elif "/sessions" in url:
                data = sessions_resp
            else:
                data = agent_resp
            body = json.dumps(data).encode()
            resp = MagicMock()
            resp.read.return_value = body
            resp.__enter__ = lambda s: s
            resp.__exit__ = MagicMock(return_value=False)
            return resp

        with patch("urllib.request.urlopen", side_effect=_urlopen):
            result = _tools(srv)["who_am_i"]()

        assert "barsik" in result.lower() or "Barsik" in result
        assert "opus" in result

    def test_error_fallback(self, srv):
        with _ok({"error": "not found"}):
            result = _tools(srv)["who_am_i"]()
        assert "barsik" in result.lower()


# ── get_attribution ───────────────────────────────────────────────────────────

class TestGetAttribution:
    def test_uses_display_name(self, srv):
        with _ok({"name": "barsik", "display_name": "Barsik"}):
            result = _tools(srv)["get_attribution"]()
        assert result == "🤖 Opened by Barsik"

    def test_fallback_on_error(self, srv):
        with _ok({"error": "oops"}):
            result = _tools(srv)["get_attribution"]()
        assert "Barsik" in result or "barsik" in result.lower()

    def test_uses_name_if_no_display_name(self, srv):
        with _ok({"name": "barsik", "display_name": ""}):
            result = _tools(srv)["get_attribution"]()
        assert "🤖 Opened by" in result


# ── get_owner_profile ─────────────────────────────────────────────────────────

class TestGetOwnerProfile:
    def test_returns_profile(self, srv):
        profile = {
            "name": "Brad",
            "pronouns": "he/him",
            "timezone": "America/Los_Angeles",
            "communication_style": "casual",
        }
        with _ok(profile):
            result = _tools(srv)["get_owner_profile"]()
        assert "Brad" in result

    def test_empty_profile(self, srv):
        with _ok({}):
            result = _tools(srv)["get_owner_profile"]()
        assert isinstance(result, str)


# ── check_my_health ───────────────────────────────────────────────────────────

class TestCheckMyHealth:
    def test_healthy(self, srv):
        health = {
            "agent": "barsik",
            "recommendation": "healthy",
            "session": {
                "state": "idle",
                "context_used_pct": 20,
                "message_count": 5,
                "needs_restart": False,
            },
            "heartbeat": {"status": "alive", "age_seconds": 30, "notes": ""},
            "tasks": {"pending": 0, "in_progress": 0, "blocked": 0},
            "costs": {"total_cost_usd": 0.0042, "query_count": 3},
            "recent_errors": [],
        }
        with _ok(health):
            result = _tools(srv)["check_my_health"]()
        assert "healthy" in result
        assert "barsik" in result

    def test_with_errors(self, srv):
        health = {
            "agent": "barsik",
            "recommendation": "restart needed",
            "session": {
                "state": "idle",
                "context_used_pct": 85,
                "message_count": 50,
                "needs_restart": True,
            },
            "tasks": {"pending": 2, "in_progress": 1, "blocked": 0},
            "costs": {},
            "recent_errors": ["timeout", "rate limit"],
        }
        with _ok(health):
            result = _tools(srv)["check_my_health"]()
        assert "restart" in result.lower()
        assert "Recent errors" in result

    def test_error_response(self, srv):
        with _ok({"error": "agent not found"}):
            result = _tools(srv)["check_my_health"]()
        assert "failed" in result.lower() or "error" in result.lower()


# ── context_status ────────────────────────────────────────────────────────────

class TestContextStatus:
    def test_active_session(self, srv):
        streaming = {
            "session_id": "barsik-main",
            "connected": True,
            "context": {
                "percentage": 45.0,
                "total_tokens": 90000,
                "max_tokens": 200000,
                "model": "claude-opus-4-6",
                "categories": [{"name": "messages", "tokens": 80000}],
                "mcp_tools": [{"name": "pinky-self", "tokens": 5000}],
            },
            "stats": {"turns": 15, "messages_sent": 15, "cost_usd": 0.02},
            "saved_context": {"restart_safe": True, "message": ""},
        }
        saved = {"task": "build feature", "context": "halfway done", "notes": "", "blockers": []}

        def _urlopen(req, timeout=30):
            url = req.full_url if hasattr(req, "full_url") else str(req)
            if "streaming/status" in url:
                data = streaming
            else:
                data = saved
            body = json.dumps(data).encode()
            resp = MagicMock()
            resp.read.return_value = body
            resp.__enter__ = lambda s: s
            resp.__exit__ = MagicMock(return_value=False)
            return resp

        with patch("urllib.request.urlopen", side_effect=_urlopen):
            result = _tools(srv)["context_status"]()

        assert "45.0%" in result
        assert "barsik-main" in result

    def test_no_session(self, srv):
        def _urlopen(req, timeout=30):
            url = req.full_url if hasattr(req, "full_url") else str(req)
            data = {"error": "no session"} if "streaming" in url else {}
            body = json.dumps(data).encode()
            resp = MagicMock()
            resp.read.return_value = body
            resp.__enter__ = lambda s: s
            resp.__exit__ = MagicMock(return_value=False)
            return resp

        with patch("urllib.request.urlopen", side_effect=_urlopen):
            result = _tools(srv)["context_status"]()
        assert "No streaming session" in result

    def test_high_context_warning(self, srv):
        streaming = {
            "session_id": "s1",
            "connected": True,
            "context": {"percentage": 80.0, "total_tokens": 160000, "max_tokens": 200000, "model": ""},
            "stats": {"turns": 50, "messages_sent": 50, "cost_usd": 0.1},
            "saved_context": {},
        }
        def _urlopen(req, timeout=30):
            url = req.full_url if hasattr(req, "full_url") else str(req)
            data = streaming if "streaming" in url else {}
            body = json.dumps(data).encode()
            resp = MagicMock()
            resp.read.return_value = body
            resp.__enter__ = lambda s: s
            resp.__exit__ = MagicMock(return_value=False)
            return resp

        with patch("urllib.request.urlopen", side_effect=_urlopen):
            result = _tools(srv)["context_status"]()
        assert "70%" in result or "restart" in result.lower()


# ── send_heartbeat ────────────────────────────────────────────────────────────

class TestSendHeartbeat:
    def test_ok_status(self, srv):
        with _ok({"status": "ok", "agent": "barsik"}):
            result = _tools(srv)["send_heartbeat"](status="ok", notes="idle")
        assert "ok" in result.lower() or "Heartbeat" in result

    def test_busy_status(self, srv):
        with _ok({"status": "busy"}):
            result = _tools(srv)["send_heartbeat"](status="busy", context_pct=55.0)
        assert isinstance(result, str)

    def test_error(self, srv):
        with _ok({"error": "agent not found"}):
            result = _tools(srv)["send_heartbeat"]()
        assert isinstance(result, str)


# ── spawn_clone ───────────────────────────────────────────────────────────────

class TestSpawnClone:
    def test_spawn_success(self, srv):
        clone_resp = {
            "worker_session_id": "barsik-clone-abc123",
            "forked_sdk_session_id": "uuid-fork-456",
            "agent": "barsik",
            "task": "do the thing",
        }
        with _ok(clone_resp):
            result = _tools(srv)["spawn_clone"](task="do the thing")
        assert "barsik-clone-abc123" in result
        assert "uuid-fork-456" in result

    def test_spawn_failure(self, srv):
        with _ok({"error": "no main session"}):
            result = _tools(srv)["spawn_clone"](task="oops")
        assert "Failed" in result or "failed" in result

    def test_long_task_truncated(self, srv):
        clone_resp = {"worker_session_id": "w1", "forked_sdk_session_id": "f1"}
        with _ok(clone_resp):
            result = _tools(srv)["spawn_clone"](task="x" * 200)
        assert "..." in result or len(result) > 0


# ── list_agents ───────────────────────────────────────────────────────────────

class TestListAgents:
    def test_lists_agents(self, srv):
        agents_resp = {"agents": [
            {"name": "barsik", "display_name": "Barsik", "model": "opus", "enabled": True, "role": "sidekick"},
            {"name": "pushok", "display_name": "Pushok", "model": "sonnet", "enabled": True, "role": "coder"},
        ]}
        presence_resp = {"agents": [
            {"agent": "barsik", "status": "online"},
            {"agent": "pushok", "status": "offline"},
        ]}

        def _urlopen(req, timeout=30):
            url = req.full_url if hasattr(req, "full_url") else str(req)
            data = presence_resp if "presence" in url else agents_resp
            body = json.dumps(data).encode()
            resp = MagicMock()
            resp.read.return_value = body
            resp.__enter__ = lambda s: s
            resp.__exit__ = MagicMock(return_value=False)
            return resp

        with patch("urllib.request.urlopen", side_effect=_urlopen):
            result = _tools(srv)["list_agents"]()
        # barsik is self (skipped), so only pushok should appear
        assert "pushok" in result.lower() or "Pushok" in result

    def test_empty_list(self, srv):
        with _ok({"agents": []}):
            result = _tools(srv)["list_agents"]()
        assert isinstance(result, str)

    def test_error(self, srv):
        with _ok({"error": "oops"}):
            result = _tools(srv)["list_agents"]()
        assert isinstance(result, str)


# ── agent_status ──────────────────────────────────────────────────────────────

class TestAgentStatus:
    def test_active(self, srv):
        agent = {
            "name": "pushok",
            "display_name": "Pushok",
            "model": "sonnet",
            "working_status": "working",
            "enabled": True,
        }
        sessions = [{"state": "running", "context_used_pct": 30, "message_count": 5}]

        def _urlopen(req, timeout=30):
            url = req.full_url if hasattr(req, "full_url") else str(req)
            data = sessions if "/sessions" in url else agent
            body = json.dumps(data).encode()
            resp = MagicMock()
            resp.read.return_value = body
            resp.__enter__ = lambda s: s
            resp.__exit__ = MagicMock(return_value=False)
            return resp

        with patch("urllib.request.urlopen", side_effect=_urlopen):
            result = _tools(srv)["agent_status"](name="pushok")

        assert "pushok" in result.lower() or "Pushok" in result

    def test_not_found(self, srv):
        with _ok({"error": "not found"}):
            result = _tools(srv)["agent_status"](name="ghost")
        assert isinstance(result, str)


# ── check_inbox ───────────────────────────────────────────────────────────────

class TestCheckInbox:
    def test_messages(self, srv):
        inbox = {
            "messages": [
                {"id": "1", "from_agent": "pushok", "subject": "test", "content": "hello", "read": False, "created_at": 0},
            ],
            "unread_count": 1,
        }
        with _ok(inbox):
            result = _tools(srv)["check_inbox"]()
        assert "deprecated" in result.lower()
        assert "nothing queued" in result.lower()

    def test_empty_inbox(self, srv):
        with _ok({"messages": [], "unread_count": 0}):
            result = _tools(srv)["check_inbox"]()
        assert "deprecated" in result.lower()

    def test_error(self, srv):
        with _ok({"error": "no inbox"}):
            result = _tools(srv)["check_inbox"]()
        assert "deprecated" in result.lower()


# ── check_for_updates ─────────────────────────────────────────────────────────

class TestCheckForUpdates:
    def test_up_to_date(self, srv):
        with _ok({"up_to_date": True, "current_version": "1.2.3", "branch": "main"}):
            result = _tools(srv)["check_for_updates"]()
        assert isinstance(result, str)

    def test_update_available(self, srv):
        with _ok({"up_to_date": False, "current_version": "1.0.0", "latest_version": "1.2.0", "branch": "beta"}):
            result = _tools(srv)["check_for_updates"]()
        assert isinstance(result, str)

    def test_error(self, srv):
        with _ok({"error": "git error"}):
            result = _tools(srv)["check_for_updates"]()
        assert isinstance(result, str)


# ── context_restart ───────────────────────────────────────────────────────────

class TestContextRestart:
    def test_restart_success(self, srv):
        with _ok({
            "accepted": True,
            "restart_scheduled": True,
            "old_session_id": "barsik-main",
            "old_turns": 42,
        }):
            result = _tools(srv)["context_restart"]()
        assert "accepted" in result.lower()
        assert "after this response" in result.lower()

    def test_restart_error(self, srv):
        with _ok({"error": "no session to restart"}):
            result = _tools(srv)["context_restart"]()
        assert result.startswith("Restart failed:")

    @pytest.mark.parametrize(
        "response",
        [
            {},
            {"accepted": False, "restart_scheduled": True},
            {"accepted": True, "restart_scheduled": False},
            {"accepted": True},
            {"restart_scheduled": True},
            {"accepted": 1, "restart_scheduled": True},
            {"accepted": True, "restart_scheduled": "true"},
        ],
    )
    def test_restart_requires_complete_positive_contract(self, srv, response):
        with _ok(response):
            result = _tools(srv)["context_restart"]()
        assert result.startswith("Restart failed:")


# ── get_agent_card ────────────────────────────────────────────────────────────

class TestGetAgentCard:
    def test_returns_card(self, srv):
        card = {
            "name": "pushok",
            "display_name": "Pushok",
            "model": "sonnet",
            "role": "frontend",
            "soul": "I build UIs.",
        }
        with _ok(card):
            result = _tools(srv)["get_agent_card"](name="pushok")
        assert "Pushok" in result or "pushok" in result

    def test_error(self, srv):
        with _ok({"error": "not found"}):
            result = _tools(srv)["get_agent_card"](name="ghost")
        assert isinstance(result, str)


# ── set_wake_schedule ─────────────────────────────────────────────────────────

class TestSetWakeSchedule:
    def test_contract_documents_distinct_concurrent_names(self, srv):
        descriptions = {
            tool.name: tool.description
            for tool in srv._tool_manager.list_tools()
        }

        assert "Distinct concurrent schedules need distinct names" in (
            descriptions["set_wake_schedule"]
        )
        assert "Distinct concurrent schedules need distinct names" in (
            descriptions["update_wake_schedule"]
        )

    def test_basic_wake_mode(self, srv):
        resp = {"id": 42, "name": "morning_check", "cron": "0 8 * * *"}
        with _ok(resp):
            result = _tools(srv)["set_wake_schedule"](
                cron="0 8 * * *",
                name="morning_check",
                prompt="Check inbox",
            )
        assert "morning_check" in result
        assert "0 8 * * *" in result
        assert "wake" in result

    def test_direct_send_mode(self, srv):
        resp = {"id": 7, "name": "standup", "cron": "0 9 * * 1-5"}
        with _ok(resp):
            result = _tools(srv)["set_wake_schedule"](
                cron="0 9 * * 1-5",
                name="standup",
                prompt="Good morning!",
                direct_send=True,
                target_channel="6770805286",
            )
        assert "direct-send" in result

    def test_error(self, srv):
        with _ok({"error": "invalid cron"}):
            result = _tools(srv)["set_wake_schedule"](cron="bad")
        assert "Failed" in result


# update_wake_schedule

class TestUpdateWakeSchedule:
    def test_partial_update(self, srv):
        response = {
            "id": 42,
            "name": "morning_check",
            "cron": "30 8 * * *",
            "timezone": "America/Los_Angeles",
        }
        captured = {}

        def _urlopen(req, timeout=30):
            captured["method"] = req.method
            captured["url"] = req.full_url
            captured["body"] = json.loads(req.data)
            body = json.dumps(response).encode()
            result = MagicMock()
            result.read.return_value = body
            result.__enter__ = lambda value: value
            result.__exit__ = MagicMock(return_value=False)
            return result

        with patch("urllib.request.urlopen", side_effect=_urlopen):
            message = _tools(srv)["update_wake_schedule"](
                schedule_id=42,
                cron="30 8 * * *",
                direct_send=False,
            )

        assert captured == {
            "method": "PATCH",
            "url": "http://localhost:9999/agents/barsik/schedules/42",
            "body": {"cron": "30 8 * * *", "direct_send": False},
        }
        assert "Schedule #42 updated" in message

    def test_empty_update_refused_without_request(self, srv):
        with patch("urllib.request.urlopen") as urlopen:
            message = _tools(srv)["update_wake_schedule"](schedule_id=42)

        urlopen.assert_not_called()
        assert "provide at least one field" in message

    def test_api_error(self, srv):
        with _ok({"error": "not found", "status": 404}):
            message = _tools(srv)["update_wake_schedule"](
                schedule_id=99,
                prompt="new",
            )

        assert "Failed to update schedule #99" in message


# ── list_my_schedules ─────────────────────────────────────────────────────────

class TestListMySchedules:
    NOW = 1_800_000_000
    RECENT = NOW - (23 * 60 + 59) * 60
    OLD = NOW - (24 * 60 + 1) * 60
    ACTIVE = {
        "id": 1, "name": "morning", "cron": "0 8 * * *", "enabled": True, "prompt": "Wake up!",
    }
    DISABLED = {
        "id": 2, "name": "evening", "cron": "0 20 * * *", "enabled": False, "prompt": "Review",
    }
    ACTIVE_LINE = "#1 [active] morning: 0 8 * * * — Wake up! (never run, never delivered)"

    def _list(self, srv, rows, **options):
        with _ok({"schedules": rows}), patch("pinky_self.server.time.time", return_value=self.NOW):
            return _tools(srv)["list_my_schedules"](**options)

    def test_active_only_has_no_footer(self, srv):
        assert self._list(srv, [self.ACTIVE]) == self.ACTIVE_LINE

    @pytest.mark.parametrize("last_run,accepted", [
        (RECENT, OLD), (OLD, RECENT), (NOW - 86_400, None),
    ])
    def test_latest_fire_keeps_one_shot_without_changing_row(self, srv, last_run, accepted):
        row = dict(self.DISABLED, one_shot=True, last_run=last_run, last_accepted_fired_at=accepted)
        assert self._list(srv, [row]) == (
            "#2 [disabled] evening: 0 20 * * * — Review "
            f"(last ran at {last_run}, never delivered)"
        )

    def test_hides_old_one_shot_and_recent_disabled_recurring(self, srv):
        old = dict(self.DISABLED, one_shot=True, last_run=self.OLD, last_delivered=self.NOW)
        recurring = dict(self.DISABLED, id=3, one_shot=False, last_run=self.RECENT)
        assert self._list(srv, [old, self.ACTIVE, recurring]) == (
            f"{self.ACTIVE_LINE}\n"
            "2 disabled schedules hidden. Use include_disabled=true to show all."
        )

    @pytest.mark.parametrize("times", [
        {}, {"last_run": None}, {"last_run": "unknown", "last_accepted_fired_at": []},
        {"last_run": {}, "last_accepted_fired_at": "invalid"}, {"last_run": float("inf")},
        {"last_accepted_fired_at": OLD}, {"last_run": NOW + 60},
    ])
    def test_no_valid_fire_leaves_all_hidden(self, srv, times):
        row = dict(self.DISABLED, one_shot=True, **times)
        assert self._list(srv, [row]) == (
            "No active schedules.\n"
            "1 disabled schedule hidden. Use include_disabled=true to show all."
        )

    def test_bad_time_does_not_hide_valid_fire(self, srv):
        row = dict(self.DISABLED, one_shot=True, last_run=None, last_accepted_fired_at=self.RECENT)
        assert self._list(srv, [row]) == (
            "#2 [disabled] evening: 0 20 * * * — Review (never run, never delivered)"
        )

    def test_include_disabled_preserves_full_output(self, srv):
        old = dict(self.DISABLED, one_shot=True, last_run=120.0, last_delivered=125.5)
        rows = [old, self.ACTIVE, dict(self.DISABLED, id=3, prompt="x" * 90)]
        assert self._list(srv, rows, include_disabled=True) == (
            "#2 [disabled] evening: 0 20 * * * — Review "
            "(last ran at 120.0, last delivered at 125.5)\n"
            f"{self.ACTIVE_LINE}\n"
            f"#3 [disabled] evening: 0 20 * * * — {'x' * 80} (never run, never delivered)"
        )

    def test_no_schedules(self, srv):
        with _ok({"schedules": []}):
            result = _tools(srv)["list_my_schedules"]()
        assert result == "No schedules set."

    def test_api_error_not_reported_as_empty(self, srv):
        with _ok({"error": "connection refused"}):
            result = _tools(srv)["list_my_schedules"]()
        assert "Failed to list schedules" in result
        assert "No schedules" not in result


# ── get_schedule ──────────────────────────────────────────────────────────────

LONG_PROMPT = (
    "Review the overnight queue, summarise every ticket that changed state, "
    "check the durable outbox for stranded wakes, reconcile the calendar against "
    "the schedule table, and post one consolidated report to the owner channel "
    "before the morning check fires. " * 3
)


class TestGetSchedule:
    def _rows(self):
        return {
            "schedules": [
                {
                    "id": 1, "agent_name": "barsik", "name": "morning",
                    "cron": "0 8 * * *", "prompt": LONG_PROMPT,
                    "timezone": "America/Los_Angeles", "enabled": True,
                    "last_run": 1234567890.0, "last_delivered": 1234567891.0,
                    "last_accepted_fired_at": 0.0, "next_run": 1234654290.0,
                    "created_at": 1234000000.0, "direct_send": False,
                    "target_channel": "", "one_shot": False,
                },
                {
                    "id": 2, "agent_name": "barsik", "name": "standup",
                    "cron": "0 9 * * 1-5", "prompt": "Post standup",
                    "timezone": "UTC", "enabled": False, "last_run": 0,
                    "last_delivered": 0, "last_accepted_fired_at": 0,
                    "next_run": None, "created_at": 1234000001.0,
                    "direct_send": True, "target_channel": "6770805286",
                    "one_shot": True,
                },
            ]
        }

    def test_own_schedule_returns_full_prompt(self, srv):
        assert len(LONG_PROMPT) > 200
        with _ok(self._rows()):
            result = _tools(srv)["get_schedule"](schedule_id=1)
        record = json.loads(result)
        assert record["prompt"] == LONG_PROMPT
        assert record["id"] == 1
        assert record["name"] == "morning"
        assert record["cron"] == "0 8 * * *"
        assert record["timezone"] == "America/Los_Angeles"
        assert record["enabled"] is True
        assert record["one_shot"] is False
        assert record["direct_send"] is False
        assert record["target_channel"] == ""
        assert record["last_run"] == 1234567890.0
        assert record["next_run"] == 1234654290.0

    def test_direct_send_fields_preserved(self, srv):
        with _ok(self._rows()):
            record = json.loads(_tools(srv)["get_schedule"](schedule_id=2))
        assert record["direct_send"] is True
        assert record["target_channel"] == "6770805286"
        assert record["one_shot"] is True
        assert record["enabled"] is False
        assert record["next_run"] is None

    def test_other_agents_schedule_refused(self, srv):
        # The API only ever returns the caller's own rows, so an ID that is
        # not among them (another agent's, or nonexistent) is refused.
        with _ok(self._rows()):
            result = _tools(srv)["get_schedule"](schedule_id=99)
        assert "not found among your schedules" in result
        assert "#99" in result
        assert LONG_PROMPT not in result

    def test_queries_only_own_agent_rows(self, srv):
        seen: list[str] = []

        def _urlopen(req, timeout=30):
            seen.append(req.full_url)
            body = json.dumps({"schedules": []}).encode()
            resp = MagicMock()
            resp.read.return_value = body
            resp.__enter__ = lambda s: s
            resp.__exit__ = MagicMock(return_value=False)
            return resp

        with patch("urllib.request.urlopen", side_effect=_urlopen):
            _tools(srv)["get_schedule"](schedule_id=5)
        assert seen == ["http://localhost:9999/agents/barsik/schedules?enabled_only=false"]

    def test_api_error(self, srv):
        with _ok({"error": "connection refused"}):
            result = _tools(srv)["get_schedule"](schedule_id=1)
        assert "Failed to get schedule #1" in result

    def test_non_dict_body_is_an_error_not_a_raise(self, srv):
        with _ok([{"id": 1, "name": "morning"}]):
            result = _tools(srv)["get_schedule"](schedule_id=1)
        assert isinstance(result, str)
        assert "Failed to get schedule #1" in result


# ── remove_wake_schedule ──────────────────────────────────────────────────────

class TestRemoveWakeSchedule:
    def test_success(self, srv):
        with _ok({"deleted": True}):
            result = _tools(srv)["remove_wake_schedule"](schedule_id=5)
        assert "5" in result
        assert "removed" in result

    def test_not_found(self, srv):
        with _ok({"deleted": False, "error": "not found"}):
            result = _tools(srv)["remove_wake_schedule"](schedule_id=99)
        assert "Failed" in result or "not found" in result


class TestDiscardPendingScheduleWake:
    def test_success_uses_agent_scoped_delete(self, srv):
        captured = {}

        def _urlopen(req, timeout=30):
            del timeout
            captured["method"] = req.method
            captured["url"] = req.full_url
            body = json.dumps({"discarded": True}).encode()
            response = MagicMock()
            response.read.return_value = body
            response.__enter__ = lambda value: value
            response.__exit__ = MagicMock(return_value=False)
            return response

        with patch("urllib.request.urlopen", side_effect=_urlopen):
            result = _tools(srv)["discard_pending_schedule_wake"](
                pending_id=94
            )

        assert captured == {
            "method": "DELETE",
            "url": (
                "http://localhost:9999/agents/barsik/"
                "pending-schedule-wakes/94"
            ),
        }
        assert "#94 discarded" in result

    def test_failure_is_loud(self, srv):
        with _ok({"error": "not found", "status": 404}):
            result = _tools(srv)["discard_pending_schedule_wake"](
                pending_id=999
            )
        assert "Failed to discard" in result
        assert "#999" in result


# ── save_my_context ───────────────────────────────────────────────────────────

class TestSaveMyContext:
    def test_success(self, srv):
        with _ok({"saved": True}):
            result = _tools(srv)["save_my_context"](
                task="Build the feature",
                context="halfway done",
                notes="remember to test",
                blockers=["waiting on pushok"],
                priority_items=["run tests first"],
            )
        assert "saved" in result.lower() or "Context saved" in result

    def test_error(self, srv):
        with _ok({"error": "db error"}):
            result = _tools(srv)["save_my_context"](task="oops")
        assert "Failed" in result

    def test_minimal(self, srv):
        with _ok({}):
            result = _tools(srv)["save_my_context"]()
        assert isinstance(result, str)


# ── load_my_context ───────────────────────────────────────────────────────────

class TestLoadMyContext:
    def test_with_saved_context(self, srv):
        ctx = {
            "context": "working on feature X",
            "task": "implement login",
            "notes": "check auth flow",
            "blockers": ["need API key"],
            "priority_items": ["test first"],
            "updated_at": 1700000000,
            "freshness": {"age_seconds": 600, "age_human": "10m", "stale_warning": False},
        }
        with _ok(ctx):
            result = _tools(srv)["load_my_context"]()
        assert "implement login" in result
        assert "check auth flow" in result
        assert "need API key" in result

    def test_no_saved_context(self, srv):
        with _ok({"context": None}):
            result = _tools(srv)["load_my_context"]()
        assert "fresh start" in result.lower() or "No saved" in result

    def test_stale_warning(self, srv):
        ctx = {
            "context": "old stuff",
            "task": "old task",
            "updated_at": 1600000000,
            "freshness": {"age_seconds": 90000, "age_human": "25h", "stale_warning": True},
        }
        with _ok(ctx):
            result = _tools(srv)["load_my_context"]()
        assert "WARNING" in result or "stale" in result.lower()

    def test_empty_context(self, srv):
        with _ok({"context": ""}):
            result = _tools(srv)["load_my_context"]()
        assert isinstance(result, str)

    def test_api_error_not_reported_as_fresh_start(self, srv):
        """A transient API failure must not masquerade as 'no saved context',
        or the agent abandons its task and overwrites the saved state."""
        with _ok({"error": "connection refused"}):
            result = _tools(srv)["load_my_context"]()
        assert "Failed to load context" in result
        assert "No saved context" not in result


# ── get_next_task ─────────────────────────────────────────────────────────────

class TestGetNextTask:
    def test_returns_task(self, srv):
        tasks_resp = [
            {
                "id": 101,
                "title": "Fix the bug",
                "priority": "high",
                "status": "pending",
                "description": "It's broken",
                "tags": ["backend"],
                "blocked_by": [],
                "project_id": 5,
            }
        ]
        with _mock_api({"/tasks": tasks_resp, "*": {}}):
            result = _tools(srv)["get_next_task"]()
        assert "101" in result
        assert "Fix the bug" in result
        assert "high" in result

    def test_no_tasks(self, srv):
        with _ok([]):
            result = _tools(srv)["get_next_task"]()
        assert "No unblocked" in result

    def test_api_error_not_reported_as_no_tasks(self, srv):
        with _ok({"error": "connection refused"}):
            result = _tools(srv)["get_next_task"]()
        assert "Failed to get tasks" in result
        assert "No unblocked" not in result

    def test_blocked_tasks_skipped(self, srv):
        tasks_resp = [
            {
                "id": 200,
                "title": "Blocked task",
                "priority": "urgent",
                "status": "pending",
                "description": "",
                "tags": [],
                "blocked_by": [201],
                "project_id": 0,
            }
        ]
        # blocked_by task 201 is not completed
        blocker_resp = {"id": 201, "status": "pending"}

        def _urlopen(req, timeout=30):
            url = req.full_url if hasattr(req, "full_url") else str(req)
            if "/tasks/201" in url:
                data = blocker_resp
            else:
                data = tasks_resp
            body = json.dumps(data).encode()
            resp = MagicMock()
            resp.read.return_value = body
            resp.__enter__ = lambda s: s
            resp.__exit__ = MagicMock(return_value=False)
            return resp

        with patch("urllib.request.urlopen", side_effect=_urlopen):
            result = _tools(srv)["get_next_task"]()
        assert "No unblocked" in result

    def test_completed_blocker_allows_task(self, srv):
        tasks_resp = [
            {
                "id": 300,
                "title": "Unblocked by completed",
                "priority": "normal",
                "status": "pending",
                "description": "Ready",
                "tags": [],
                "blocked_by": [301],
                "project_id": 0,
            }
        ]
        blocker_resp = {"id": 301, "status": "completed"}

        def _urlopen(req, timeout=30):
            url = req.full_url if hasattr(req, "full_url") else str(req)
            if "/tasks/301" in url:
                data = blocker_resp
            else:
                data = tasks_resp
            body = json.dumps(data).encode()
            resp = MagicMock()
            resp.read.return_value = body
            resp.__enter__ = lambda s: s
            resp.__exit__ = MagicMock(return_value=False)
            return resp

        with patch("urllib.request.urlopen", side_effect=_urlopen):
            result = _tools(srv)["get_next_task"]()
        assert "300" in result
        assert "Unblocked by completed" in result


# ── claim_task ────────────────────────────────────────────────────────────────

class TestClaimTask:
    def test_success(self, srv):
        with _ok({"id": 42, "title": "Do the thing", "status": "in_progress"}):
            result = _tools(srv)["claim_task"](task_id=42)
        assert "42" in result
        assert "Do the thing" in result
        assert "in_progress" in result

    def test_error(self, srv):
        with _ok({"error": "task not found"}):
            result = _tools(srv)["claim_task"](task_id=999)
        assert "Failed" in result


# ── complete_task ─────────────────────────────────────────────────────────────

class TestCompleteTask:
    def test_success(self, srv):
        with _ok({"id": 55, "status": "completed"}):
            result = _tools(srv)["complete_task"](task_id=55, summary="Done it all")
        assert "55" in result
        assert "completed" in result

    def test_error(self, srv):
        with _ok({"error": "not your task"}):
            result = _tools(srv)["complete_task"](task_id=55)
        assert "Failed" in result


# ── get_task ──────────────────────────────────────────────────────────────────

LONG_DESCRIPTION = (
    "Rebuild the arrival lane so that each tracked shipment is matched to its "
    "ticket, flipped to the right status, and annotated with a readable note. "
    "Cover the edge cases: partial deliveries, duplicate tracking numbers, and "
    "shipments whose ticket was closed before arrival. " * 4
)


class TestGetTask:
    def _task(self, **overrides):
        task = {
            "id": 101,
            "project_id": 5,
            "milestone_id": 7,
            "sprint_id": 3,
            "title": "Rebuild the arrival lane",
            "description": LONG_DESCRIPTION,
            "status": "completed",
            "priority": "high",
            "assigned_agent": "barsik",
            "created_by": "user",
            "tags": ["backend", "lane"],
            "due_date": "2026-10-01",
            "parent_id": 0,
            "blocked_by": [88, 89],
            "created_at": 1700000000.0,
            "updated_at": 1700003600.0,
        }
        task.update(overrides)
        return task

    def _response(self, task, comments=None, subtasks=None):
        return {
            "task": task,
            "subtasks": subtasks if subtasks is not None else [
                {"id": 102, "title": "Write the matcher", "status": "pending",
                 "assigned_agent": "barsik", "created_by": "user"},
            ],
            "comments": comments if comments is not None else [
                {"id": 9, "task_id": 101, "author": "barsik",
                 "content": "Lane rebuilt and verified on three live shipments",
                 "created_at": 1700003600.0},
                {"id": 8, "task_id": 101, "author": "barsik",
                 "content": "Claimed and started work", "created_at": 1700000100.0},
            ],
        }

    def test_visible_task_returns_every_field_in_full(self, srv):
        assert len(LONG_DESCRIPTION) > 200
        with _ok(self._response(self._task())):
            result = _tools(srv)["get_task"](task_id=101)
        record = json.loads(result)
        assert record["id"] == 101
        assert record["title"] == "Rebuild the arrival lane"
        assert record["description"] == LONG_DESCRIPTION
        assert record["status"] == "completed"
        assert record["priority"] == "high"
        assert record["tags"] == ["backend", "lane"]
        assert record["assigned_agent"] == "barsik"
        assert record["created_by"] == "user"
        assert record["project_id"] == 5
        assert record["milestone_id"] == 7
        assert record["sprint_id"] == 3
        assert record["blocked_by"] == [88, 89]
        assert record["created_at"] == 1700000000.0
        assert record["updated_at"] == 1700003600.0
        assert "completed_summary" not in record
        assert len(record["comments"]) == 2
        assert record["comments"][0]["content"] == (
            "Lane rebuilt and verified on three live shipments"
        )
        assert record["comments"][0]["author"] == "barsik"
        assert record["comments"][0]["created_at"] == 1700003600.0
        assert record["subtasks"][0]["id"] == 102
        assert record["hidden_subtasks"] == 0

    def test_created_by_me_is_visible_even_when_assigned_elsewhere(self, srv):
        task = self._task(assigned_agent="ryzhik", created_by="barsik", status="pending")
        with _ok(self._response(task, comments=[])):
            record = json.loads(_tools(srv)["get_task"](task_id=101))
        assert record["assigned_agent"] == "ryzhik"
        assert record["comments"] == []

    def test_unassigned_task_is_visible(self, srv):
        task = self._task(assigned_agent="", created_by="user", status="pending")
        with _ok(self._response(task, comments=[])):
            record = json.loads(_tools(srv)["get_task"](task_id=101))
        assert record["id"] == 101

    def test_null_assigned_agent_created_elsewhere_is_visible(self, srv):
        # The daemon may serialise an unassigned task as JSON null; it is
        # still unassigned, so it is visible even when another agent made it.
        task = self._task(assigned_agent=None, created_by="ryzhik", status="pending")
        with _ok(self._response(task, comments=[])):
            record = json.loads(_tools(srv)["get_task"](task_id=101))
        assert record["id"] == 101
        assert record["assigned_agent"] is None
        assert record["title"] == "Rebuild the arrival lane"

    def test_subtasks_filtered_by_the_same_visibility_rule(self, srv):
        task = self._task(assigned_agent="", created_by="user", status="pending")
        subtasks = [
            {"id": 201, "title": "Mine by assignment", "status": "pending",
             "assigned_agent": "barsik", "created_by": "user",
             "description": "assigned to the caller"},
            {"id": 202, "title": "Mine by creation", "status": "pending",
             "assigned_agent": "ryzhik", "created_by": "barsik",
             "description": "created by the caller"},
            {"id": 203, "title": "Unassigned", "status": "pending",
             "assigned_agent": "", "created_by": "ryzhik",
             "description": "nobody owns this yet"},
            {"id": 204, "title": "Null assignee", "status": "pending",
             "assigned_agent": None, "created_by": "ryzhik",
             "description": "null is unassigned too"},
            {"id": 205, "title": "Somebody else's private step", "status": "pending",
             "assigned_agent": "ryzhik", "created_by": "ryzhik",
             "description": "hidden detail that must not leak"},
            {"id": 206, "title": "Another hidden step", "status": "done",
             "assigned_agent": "ryzhik", "created_by": "user",
             "description": "also hidden"},
        ]
        with _ok(self._response(task, comments=[], subtasks=subtasks)):
            result = _tools(srv)["get_task"](task_id=101)
        record = json.loads(result)
        assert [s["id"] for s in record["subtasks"]] == [201, 202, 203, 204]
        assert record["hidden_subtasks"] == 2
        assert "Somebody else's private step" not in result
        assert "hidden detail that must not leak" not in result
        assert "Another hidden step" not in result
        assert "also hidden" not in result

    def test_non_dict_body_is_an_error_not_a_raise(self, srv):
        with _ok([{"id": 101, "title": "Rebuild the arrival lane"}]):
            result = _tools(srv)["get_task"](task_id=101)
        assert isinstance(result, str)
        assert "Failed to get task #101" in result
        assert "Rebuild the arrival lane" not in result

    def test_other_agents_task_refused(self, srv):
        task = self._task(assigned_agent="ryzhik", created_by="ryzhik")
        with _ok(self._response(task)):
            result = _tools(srv)["get_task"](task_id=101)
        assert "not visible to you" in result
        assert "#101" in result
        assert LONG_DESCRIPTION not in result
        assert "Rebuild the arrival lane" not in result

    def test_unknown_task(self, srv):
        with _ok({"error": "Task not found", "status": 404}):
            result = _tools(srv)["get_task"](task_id=404)
        assert "Failed to get task #404" in result

    def test_malformed_response(self, srv):
        with _ok({"task": None}):
            result = _tools(srv)["get_task"](task_id=3)
        assert "Task #3 not found" in result


# ── block_task ────────────────────────────────────────────────────────────────

class TestBlockTask:
    def test_success(self, srv):
        with _ok({"id": 77, "status": "blocked"}):
            result = _tools(srv)["block_task"](task_id=77, reason="waiting on API key")
        assert "77" in result
        assert "blocked" in result.lower()

    def test_error(self, srv):
        with _ok({"error": "task not found"}):
            result = _tools(srv)["block_task"](task_id=0)
        assert "Failed" in result


# ── create_task ───────────────────────────────────────────────────────────────

class TestCreateTask:
    def test_self_assigned(self, srv):
        with _ok({"id": 88, "title": "New task", "assigned_agent": "barsik"}):
            result = _tools(srv)["create_task"](title="New task", description="do it", priority="high")
        assert "88" in result
        assert "New task" in result
        assert "barsik" in result

    def test_delegate_to_other(self, srv):
        with _ok({"id": 89, "title": "Delegated", "assigned_agent": "pushok"}):
            result = _tools(srv)["create_task"](
                title="Delegated",
                assigned_agent="pushok",
                tags=["frontend"],
            )
        assert "pushok" in result

    def test_error(self, srv):
        with _ok({"error": "validation error"}):
            result = _tools(srv)["create_task"](title="")
        assert "Failed" in result


# ── decompose_project ─────────────────────────────────────────────────────────

class TestDecomposeProject:
    def test_success(self, srv):
        tasks_input = [
            {"title": "Task A", "priority": "high"},
            {"title": "Task B", "description": "Details", "assigned_agent": "pushok"},
        ]
        call_count = [0]

        def _urlopen(req, timeout=30):
            call_count[0] += 1
            if call_count[0] == 1:
                data = {}  # project update
            elif call_count[0] == 2:
                data = {"id": 10, "title": "Task A"}
            else:
                data = {"id": 11, "title": "Task B"}
            body = json.dumps(data).encode()
            resp = MagicMock()
            resp.read.return_value = body
            resp.__enter__ = lambda s: s
            resp.__exit__ = MagicMock(return_value=False)
            return resp

        with patch("urllib.request.urlopen", side_effect=_urlopen):
            result = _tools(srv)["decompose_project"](
                project_id=1, tasks=tasks_input, description="New project"
            )
        assert "Decomposed project #1" in result
        assert "2 tasks" in result

    def test_partial_failure(self, srv):
        tasks_input = [
            {"title": "OK task"},
            {"title": "Bad task"},
        ]
        call_count = [0]

        def _urlopen(req, timeout=30):
            call_count[0] += 1
            if call_count[0] == 1:
                data = {"id": 20, "title": "OK task"}
            else:
                data = {"error": "permission denied"}
            body = json.dumps(data).encode()
            resp = MagicMock()
            resp.read.return_value = body
            resp.__enter__ = lambda s: s
            resp.__exit__ = MagicMock(return_value=False)
            return resp

        with patch("urllib.request.urlopen", side_effect=_urlopen):
            result = _tools(srv)["decompose_project"](project_id=2, tasks=tasks_input)
        assert "Failed" in result or "1" in result


# ── bulk_create_tasks ─────────────────────────────────────────────────────────

class TestBulkCreateTasks:
    def test_all_success(self, srv):
        tasks_input = [{"title": "Alpha"}, {"title": "Beta"}]
        call_count = [0]

        def _urlopen(req, timeout=30):
            call_count[0] += 1
            data = {"id": call_count[0] + 100, "title": tasks_input[call_count[0] - 1]["title"]}
            body = json.dumps(data).encode()
            resp = MagicMock()
            resp.read.return_value = body
            resp.__enter__ = lambda s: s
            resp.__exit__ = MagicMock(return_value=False)
            return resp

        with patch("urllib.request.urlopen", side_effect=_urlopen):
            result = _tools(srv)["bulk_create_tasks"](project_id=3, tasks=tasks_input)
        assert "Created 2 tasks" in result
        assert "Alpha" in result

    def test_empty_tasks(self, srv):
        with _ok({}):
            result = _tools(srv)["bulk_create_tasks"](project_id=3, tasks=[])
        assert "Created 0 tasks" in result


# ── list_presentations ────────────────────────────────────────────────────────

class TestListPresentations:
    def test_with_items(self, srv):
        resp = {
            "count": 2,
            "presentations": [
                {"id": 1, "title": "Q1 Review", "created_by": "barsik", "current_version": 1, "share_token": "abc123"},
                {"id": 2, "title": "Roadmap", "created_by": "barsik", "current_version": 2, "share_token": "def456"},
            ],
        }
        with _ok(resp):
            result = _tools(srv)["list_presentations"]()
        assert "Q1 Review" in result
        assert "Roadmap" in result
        assert "abc123" in result

    def test_empty(self, srv):
        with _ok({"presentations": []}):
            result = _tools(srv)["list_presentations"]()
        assert "No presentations" in result

    def test_error(self, srv):
        with _ok({"error": "db down"}):
            result = _tools(srv)["list_presentations"]()
        assert "Failed" in result


# ── create_presentation ───────────────────────────────────────────────────────

class TestCreatePresentation:
    def test_success(self, srv):
        resp = {
            "id": 10,
            "title": "My Deck",
            "slug": "my-deck",
            "share_token": "tok123",
            "current_version": 1,
        }
        with _ok(resp):
            result = _tools(srv)["create_presentation"](
                title="My Deck",
                html_content="<html></html>",
                description="Great deck",
                tags="finance,charts",
            )
        assert "#10" in result
        assert "tok123" in result
        assert "/p/tok123" in result

    def test_with_research_topic(self, srv):
        resp = {"id": 11, "title": "Research Deck", "slug": "rd", "share_token": "tok999", "current_version": 1}
        with _ok(resp):
            result = _tools(srv)["create_presentation"](
                title="Research Deck",
                html_content="<html></html>",
                research_topic_id=42,
            )
        assert "tok999" in result

    def test_error(self, srv):
        with _ok({"error": "invalid html"}):
            result = _tools(srv)["create_presentation"](title="Oops", html_content="")
        assert "Failed" in result


# ── update_presentation ───────────────────────────────────────────────────────

class TestUpdatePresentation:
    def test_success(self, srv):
        resp = {"id": 5, "current_version": 3, "share_token": "tok555"}
        with _ok(resp):
            result = _tools(srv)["update_presentation"](
                presentation_id=5,
                html_content="<html>v2</html>",
                description="added charts",
            )
        assert "#5" in result
        assert "version 3" in result
        assert "tok555" in result

    def test_error(self, srv):
        with _ok({"error": "not found"}):
            result = _tools(srv)["update_presentation"](presentation_id=999, html_content="")
        assert "Failed" in result


# ── get_presentation_template ─────────────────────────────────────────────────

class TestGetPresentationTemplate:
    def test_default_variant(self, srv):
        result = _tools(srv)["get_presentation_template"]()
        assert "Brand template" in result
        assert "```html" in result
        assert "PLACEHOLDER" in result or "{{" in result

    def test_stitch_variant(self, srv):
        result = _tools(srv)["get_presentation_template"](variant="stitch")
        assert "stitch" in result.lower()
        assert "```html" in result

    def test_minimal_variant(self, srv):
        result = _tools(srv)["get_presentation_template"](variant="minimal")
        assert "Brand template" in result

    def test_unknown_variant_falls_back(self, srv):
        result = _tools(srv)["get_presentation_template"](variant="nonexistent")
        assert "Brand template" in result


# Note: `TestRequestSleep` was removed in #552 along with the
# `request_sleep` MCP tool (Pulse v2 carry-over). Sleep is now
# watchdog-driven; see module docstring in pinky_self/server.py.


# ── send_to_agent ─────────────────────────────────────────────────────────────

class TestSendToAgent:
    def test_delivered(self, srv):
        with _ok({"delivered": True, "queued": False}):
            result = _tools(srv)["send_to_agent"](to="pushok", message="Hello!")
        assert "delivered" in result.lower() or "pushok" in result

    def test_not_delivered_is_not_queued(self, srv):
        with _ok({"queued": True}):
            result = _tools(srv)["send_to_agent"](to="pushok", message="Hey, async")
        assert "not delivered" in result.lower()
        assert "not queued" in result.lower()

    def test_with_reply_and_priority(self, srv):
        with _ok({"delivered": True}):
            result = _tools(srv)["send_to_agent"](
                to="pushok",
                message="Replying",
                content_type="task_response",
                reply_to=123,
                priority="urgent",
            )
        assert isinstance(result, str)

    def test_error(self, srv):
        with _ok({"error": "agent not found"}):
            result = _tools(srv)["send_to_agent"](to="ghost", message="oops")
        assert "Failed" in result or "failed" in result.lower()


# ── search_history ────────────────────────────────────────────────────────────

class TestSearchHistory:
    def test_with_results(self, srv):
        resp = {
            "messages": [
                {"role": "user", "content": "Build the login flow", "timestamp": 1700000000},
                {"role": "assistant", "content": "Sure, I'll start with auth", "timestamp": 1700000060},
            ]
        }
        with _ok(resp):
            result = _tools(srv)["search_history"](query="login")
        assert "login" in result or "Build the login" in result
        assert "Found 2" in result

    def test_no_results(self, srv):
        with _ok({"messages": []}):
            result = _tools(srv)["search_history"](query="nonexistent topic xyz")
        assert "No messages found" in result

    def test_api_error_not_reported_as_no_results(self, srv):
        with _ok({"error": "connection refused"}):
            result = _tools(srv)["search_history"](query="login")
        assert "Failed to search history" in result
        assert "No messages found" not in result

    def test_many_results_truncated(self, srv):
        msgs = [
            {"role": "user", "content": f"message {i}", "timestamp": 1700000000 + i}
            for i in range(20)
        ]
        with _ok({"messages": msgs}):
            result = _tools(srv)["search_history"](query="message")
        assert "Found 20" in result


# ── list_my_skills ────────────────────────────────────────────────────────────

class TestListMySkills:
    def test_with_skills(self, srv):
        resp = {
            "skills": [
                {"name": "pinky-memory", "description": "Long-term memory", "category": "core", "assigned_by": "system", "skill_type": "builtin"},
                {"name": "humanizer", "description": "Make text human", "category": "writing", "assigned_by": "self", "skill_type": "skill_md"},
            ]
        }
        with _ok(resp):
            result = _tools(srv)["list_my_skills"]()
        assert "pinky-memory" in result
        assert "humanizer" in result
        assert "core" in result

    def test_no_skills(self, srv):
        with _ok({"skills": []}):
            result = _tools(srv)["list_my_skills"]()
        assert "No skills" in result

    def test_error(self, srv):
        with _ok({"error": "db error"}):
            result = _tools(srv)["list_my_skills"]()
        assert "Failed" in result


# ── list_available_skills ─────────────────────────────────────────────────────

class TestListAvailableSkills:
    def test_with_results(self, srv):
        resp = {
            "skills": [
                {"name": "data-analysis", "description": "Analyze data", "category": "productivity", "requires": []},
                {"name": "web-scraper", "description": "Scrape pages", "category": "development", "requires": ["http-client"]},
            ]
        }
        with _ok(resp):
            result = _tools(srv)["list_available_skills"]()
        assert "data-analysis" in result
        assert "web-scraper" in result
        assert "http-client" in result

    def test_category_filter(self, srv):
        resp = {"skills": [{"name": "data-analysis", "description": "Analyze", "category": "productivity", "requires": []}]}
        with _ok(resp):
            result = _tools(srv)["list_available_skills"](category="productivity")
        assert "data-analysis" in result

    def test_none_available(self, srv):
        with _ok({"skills": []}):
            result = _tools(srv)["list_available_skills"]()
        assert "No additional" in result

    def test_error(self, srv):
        with _ok({"error": "server error"}):
            result = _tools(srv)["list_available_skills"]()
        assert "Failed" in result


# ── load_skill ────────────────────────────────────────────────────────────────

class TestLoadSkill:
    def test_success(self, srv):
        resp = {
            "name": "humanizer",
            "description": "Remove AI writing patterns",
            "directive": "# Humanizer\n\nRemove em dashes...",
        }
        with _ok(resp):
            result = _tools(srv)["load_skill"](skill_name="humanizer")
        assert "humanizer" in result
        assert "Humanizer" in result
        assert "Skill:" in result

    def test_not_found(self, srv):
        with _ok({"error": "not found", "status": 404}):
            result = _tools(srv)["load_skill"](skill_name="nonexistent")
        assert "not found" in result.lower()

    def test_no_directive(self, srv):
        with _ok({"name": "empty-skill", "directive": ""}):
            result = _tools(srv)["load_skill"](skill_name="empty-skill")
        assert "no instructions" in result.lower() or "has no" in result.lower()

    def test_server_error(self, srv):
        with _ok({"error": "internal error", "status": 500}):
            result = _tools(srv)["load_skill"](skill_name="broken")
        assert "Failed" in result


# ── add_skill ─────────────────────────────────────────────────────────────────

class TestAddSkill:
    def test_success_with_restart(self, srv):
        def _urlopen(req, timeout=30):
            url = req.full_url if hasattr(req, "full_url") else str(req)
            if "/skills/apply" in url:
                data = {"session_restarted": True, "tool_patterns": ["humanizer-*"]}
            else:
                data = {"name": "humanizer", "assigned_to": "barsik"}
            body = json.dumps(data).encode()
            resp = MagicMock()
            resp.read.return_value = body
            resp.__enter__ = lambda s: s
            resp.__exit__ = MagicMock(return_value=False)
            return resp

        with patch("urllib.request.urlopen", side_effect=_urlopen):
            result = _tools(srv)["add_skill"](skill_name="humanizer")
        assert "humanizer" in result
        assert "restarting" in result.lower() or "restart" in result.lower()

    def test_not_self_assignable(self, srv):
        with _ok({"error": "not self-assignable", "status": 403}):
            result = _tools(srv)["add_skill"](skill_name="restricted")
        assert "not self-assignable" in result

    def test_not_found(self, srv):
        with _ok({"error": "not found", "status": 404}):
            result = _tools(srv)["add_skill"](skill_name="ghost")
        assert "not found" in result.lower()

    def test_apply_fails(self, srv):
        def _urlopen(req, timeout=30):
            url = req.full_url if hasattr(req, "full_url") else str(req)
            if "/skills/apply" in url:
                data = {"error": "apply failed"}
            else:
                data = {"name": "humanizer"}
            body = json.dumps(data).encode()
            resp = MagicMock()
            resp.read.return_value = body
            resp.__enter__ = lambda s: s
            resp.__exit__ = MagicMock(return_value=False)
            return resp

        with patch("urllib.request.urlopen", side_effect=_urlopen):
            result = _tools(srv)["add_skill"](skill_name="humanizer")
        assert "assigned" in result or "failed to apply" in result


# ── remove_skill ──────────────────────────────────────────────────────────────

class TestRemoveSkill:
    def test_success(self, srv):
        def _urlopen(req, timeout=30):
            url = req.full_url if hasattr(req, "full_url") else str(req)
            if "/skills/apply" in url:
                data = {"session_restarted": True}
            else:
                data = {"deleted": True}
            body = json.dumps(data).encode()
            resp = MagicMock()
            resp.read.return_value = body
            resp.__enter__ = lambda s: s
            resp.__exit__ = MagicMock(return_value=False)
            return resp

        with patch("urllib.request.urlopen", side_effect=_urlopen):
            result = _tools(srv)["remove_skill"](skill_name="humanizer")
        assert "humanizer" in result
        assert "removed" in result.lower() or "restarting" in result.lower()

    def test_core_skill_rejected(self, srv):
        with _ok({"error": "core skill cannot be removed", "status": 400}):
            result = _tools(srv)["remove_skill"](skill_name="pinky-self")
        assert "Cannot remove" in result

    def test_not_assigned(self, srv):
        with _ok({"error": "not assigned", "status": 404}):
            result = _tools(srv)["remove_skill"](skill_name="unassigned")
        assert "not assigned" in result.lower()


# ── discover_skills ───────────────────────────────────────────────────────────

class TestDiscoverSkills:
    def test_with_new_skills(self, srv):
        skill_resp = {
            "discovered": 5,
            "registered": ["new-skill-a", "new-skill-b"],
            "updated": ["existing-skill"],
            "skipped": ["old-a", "old-b", "old-c"],
        }
        plugin_resp = {"discovered": ["mcp-calendar"]}

        def _urlopen(req, timeout=30):
            url = req.full_url if hasattr(req, "full_url") else str(req)
            if "/plugins/discover" in url:
                data = plugin_resp
            else:
                data = skill_resp
            body = json.dumps(data).encode()
            resp = MagicMock()
            resp.read.return_value = body
            resp.__enter__ = lambda s: s
            resp.__exit__ = MagicMock(return_value=False)
            return resp

        with patch("urllib.request.urlopen", side_effect=_urlopen):
            result = _tools(srv)["discover_skills"]()
        assert "new-skill-a" in result
        assert "existing-skill" in result
        assert "mcp-calendar" in result

    def test_no_new_skills(self, srv):
        skill_resp = {"discovered": 3, "registered": [], "updated": [], "skipped": ["a", "b", "c"]}
        plugin_resp = {"discovered": []}

        def _urlopen(req, timeout=30):
            url = req.full_url if hasattr(req, "full_url") else str(req)
            if "/plugins/discover" in url:
                data = plugin_resp
            else:
                data = skill_resp
            body = json.dumps(data).encode()
            resp = MagicMock()
            resp.read.return_value = body
            resp.__enter__ = lambda s: s
            resp.__exit__ = MagicMock(return_value=False)
            return resp

        with patch("urllib.request.urlopen", side_effect=_urlopen):
            result = _tools(srv)["discover_skills"]()
        assert "No new plugins" in result

    def test_error(self, srv):
        with _ok({"error": "fs error"}):
            result = _tools(srv)["discover_skills"]()
        assert "Failed" in result


# ── install_skill ─────────────────────────────────────────────────────────────

class TestInstallSkill:
    def test_success(self, srv):
        resp = {
            "repo": "github.com/example/skills",
            "registered": ["data-analysis"],
            "updated": [],
            "assigned_skills": ["data-analysis"],
        }
        with _ok(resp):
            result = _tools(srv)["install_skill"](url="https://github.com/example/skills")
        assert "data-analysis" in result
        assert "github.com/example/skills" in result

    def test_no_skills_found(self, srv):
        resp = {"repo": "github.com/example/empty", "registered": [], "updated": [], "assigned_skills": []}
        with _ok(resp):
            result = _tools(srv)["install_skill"](url="https://github.com/example/empty")
        assert "no new skills" in result.lower() or "no" in result.lower()

    def test_error(self, srv):
        with _ok({"error": "clone failed", "status": 400}):
            result = _tools(srv)["install_skill"](url="https://github.com/bad/url")
        assert "Failed" in result


# ── create_skill ──────────────────────────────────────────────────────────────

class TestCreateSkill:
    def test_success_assigned(self, srv):
        resp = {"name": "my-workflow", "assigned_to": "barsik"}
        with _ok(resp):
            result = _tools(srv)["create_skill"](
                name="my-workflow",
                description="Automates my workflow",
                instructions="# My Workflow\n\nDo these steps...",
            )
        assert "my-workflow" in result
        assert "created" in result.lower()
        assert "barsik" in result

    def test_success_not_assigned(self, srv):
        resp = {"name": "shared-skill", "assigned_to": ""}
        with _ok(resp):
            result = _tools(srv)["create_skill"](
                name="shared-skill",
                description="A shared skill",
                instructions="# Shared\n\nInstructions here.",
            )
        assert "shared-skill" in result
        assert "add_skill" in result

    def test_error(self, srv):
        with _ok({"error": "invalid name", "status": 400}):
            result = _tools(srv)["create_skill"](
                name="bad name!",
                description="desc",
                instructions="instructions",
            )
        assert "Invalid" in result or "Failed" in result


# ── propose_skill ─────────────────────────────────────────────────────────────

class TestProposeSkill:
    """Tests for propose_skill — auto-draft skill from completed task."""

    _task = "Analyzed a codebase for performance bottlenecks"
    _steps = "1. Read key files\n2. Profile hot paths\n3. Identify N+1 queries"
    _outcome = "Found 3 bottlenecks, proposed fixes, reduced latency by 40%"
    _name = "perf-analysis"

    def test_draft_mode_no_api_call(self, srv):
        """Draft mode (auto_install=False) returns SKILL.md without hitting API."""
        # No mock needed — draft mode should NOT call the API
        result = _tools(srv)["propose_skill"](
            task_description=self._task,
            steps_taken=self._steps,
            outcome=self._outcome,
            skill_name=self._name,
            auto_install=False,
        )
        assert "perf-analysis" in result
        assert "draft" in result.lower()
        assert "create_skill" in result
        # SKILL.md content should be embedded
        assert "Analyzed a codebase" in result
        assert "Found 3 bottlenecks" in result

    def test_auto_install_success_assigned(self, srv):
        """auto_install=True registers and assigns the skill."""
        resp = {"name": "perf-analysis", "assigned_to": "barsik"}
        with _ok(resp):
            result = _tools(srv)["propose_skill"](
                task_description=self._task,
                steps_taken=self._steps,
                outcome=self._outcome,
                skill_name=self._name,
                auto_install=True,
            )
        assert "perf-analysis" in result
        assert "created" in result.lower() or "registered" in result.lower()
        assert "barsik" in result

    def test_auto_install_success_not_assigned(self, srv):
        """auto_install=True with no assigned_to shows add_skill hint."""
        resp = {"name": "perf-analysis", "assigned_to": ""}
        with _ok(resp):
            result = _tools(srv)["propose_skill"](
                task_description=self._task,
                steps_taken=self._steps,
                outcome=self._outcome,
                skill_name=self._name,
                auto_install=True,
            )
        assert "perf-analysis" in result
        assert "add_skill" in result

    def test_auto_install_api_error(self, srv):
        """auto_install=True with API error returns error + draft content."""
        with _ok({"error": "name conflict", "status": 400}):
            result = _tools(srv)["propose_skill"](
                task_description=self._task,
                steps_taken=self._steps,
                outcome=self._outcome,
                skill_name=self._name,
                auto_install=True,
            )
        assert "Invalid" in result or "Failed" in result
        # Draft content still embedded for manual use
        assert "perf-analysis" in result

    def test_default_is_draft_mode(self, srv):
        """Default auto_install=False — no API call, draft returned."""
        result = _tools(srv)["propose_skill"](
            task_description=self._task,
            steps_taken=self._steps,
            outcome=self._outcome,
            skill_name=self._name,
        )
        assert "draft" in result.lower()
        assert "perf-analysis" in result

    def test_generated_skill_md_parses(self, srv, tmp_path):
        """The drafted SKILL.md must survive the daemon's frontmatter parser
        (indented frontmatter used to make /skills/from-md 400 every time)."""
        from pinky_daemon.skill_loader import parse_skill_md

        result = _tools(srv)["propose_skill"](
            task_description=self._task,
            steps_taken=self._steps,
            outcome=self._outcome,
            skill_name=self._name,
        )
        skill_md = result.split("```markdown\n", 1)[1].split("\n```", 1)[0]
        assert skill_md.startswith("---\nname: perf-analysis")
        path = tmp_path / "SKILL.md"
        path.write_text(skill_md, encoding="utf-8")
        parsed = parse_skill_md(path)
        assert parsed is not None
        assert parsed.name == "perf-analysis"


# ── update_and_restart ────────────────────────────────────────────────────────

class TestUpdateAndRestart:
    def test_success(self, srv):
        resp = {
            "updated": True,
            "before_hash": "abc123",
            "after_hash": "def456",
            "commits": ["feat: add triggers", "fix: memory leak"],
            "deps_rebuilt": False,
            "frontend_rebuilt": True,
            "restarting": True,
        }
        with _ok(resp):
            result = _tools(srv)["update_and_restart"](branch="beta")
        assert "abc123" in result
        assert "def456" in result
        assert "add triggers" in result
        assert "Frontend rebuilt" in result
        assert "restarting" in result.lower()

    def test_no_update_flag(self, srv):
        with _ok({"updated": False, "message": "already up to date"}):
            result = _tools(srv)["update_and_restart"]()
        assert "Unexpected" in result or isinstance(result, str)

    def test_error(self, srv):
        with _ok({"error": "merge conflict"}):
            result = _tools(srv)["update_and_restart"]()
        assert "failed" in result.lower()

    def test_force_reset_in_output(self, srv):
        """force=True → response shows discarded files in human output."""
        resp = {
            "updated": True,
            "before_hash": "abc123",
            "after_hash": "def456",
            "commits": [],
            "deps_rebuilt": False,
            "frontend_rebuilt": False,
            "forced_reset": True,
            "forced_files": ["frontend-dist/index.html", "frontend-dist/assets/app.js"],
            "restarting": True,
        }
        with _ok(resp):
            result = _tools(srv)["update_and_restart"](force=True)
        assert "Force reset" in result
        assert "2 tracked file" in result
        assert "frontend-dist/index.html" in result

    def test_force_url_includes_param(self, srv):
        """force=True → request URL includes force=true query param."""
        captured: dict = {}

        def _urlopen(req, timeout=30):
            captured["url"] = req.full_url if hasattr(req, "full_url") else str(req)
            body = json.dumps({"updated": True, "before_hash": "a", "after_hash": "b",
                               "commits": [], "deps_rebuilt": False, "frontend_rebuilt": False,
                               "restarting": False}).encode()
            resp = MagicMock()
            resp.read.return_value = body
            resp.__enter__ = MagicMock(return_value=resp)
            resp.__exit__ = MagicMock(return_value=False)
            return resp

        with patch("urllib.request.urlopen", side_effect=_urlopen):
            _tools(srv)["update_and_restart"](branch="beta", force=True)

        assert "force=true" in captured["url"]
        assert "branch=beta" in captured["url"]

    def test_force_deps_in_url(self, srv):
        """force_deps=True must reach /admin/update as a query param."""
        captured = {}

        def _urlopen(req, timeout=30):
            captured["url"] = req.full_url if hasattr(req, "full_url") else str(req)
            body = json.dumps({
                "updated": True,
                "before_hash": "a", "after_hash": "a",
                "deps_rebuilt": True, "restarting": True,
            }).encode()
            resp = MagicMock()
            resp.read.return_value = body
            resp.__enter__ = lambda s: s
            resp.__exit__ = MagicMock(return_value=False)
            return resp

        with patch("urllib.request.urlopen", side_effect=_urlopen):
            _tools(srv)["update_and_restart"](force_deps=True)
        assert "force_deps=true" in captured["url"]

    def test_force_deps_with_branch(self, srv):
        """force_deps and branch must combine cleanly in the URL."""
        captured = {}

        def _urlopen(req, timeout=30):
            captured["url"] = req.full_url if hasattr(req, "full_url") else str(req)
            body = json.dumps({
                "updated": True,
                "before_hash": "a", "after_hash": "a",
                "restarting": False,
            }).encode()
            resp = MagicMock()
            resp.read.return_value = body
            resp.__enter__ = lambda s: s
            resp.__exit__ = MagicMock(return_value=False)
            return resp

        with patch("urllib.request.urlopen", side_effect=_urlopen):
            _tools(srv)["update_and_restart"](branch="beta", force_deps=True)
        assert "branch=beta" in captured["url"]
        assert "force_deps=true" in captured["url"]

    def test_deps_error_surfaced(self, srv):
        """Backend deps_error string is surfaced to the caller."""
        with _ok({
            "updated": True,
            "before_hash": "a", "after_hash": "b",
            "deps_rebuilt": False,
            "deps_error": "pip install failed: boom",
            "restarting": True,
        }):
            result = _tools(srv)["update_and_restart"]()
        assert "deps rebuild error" in result.lower()
        assert "boom" in result


# ── restart_daemon ────────────────────────────────────────────────────────────

class TestRestartDaemon:
    def test_success(self, srv):
        with _ok({"restarting": True, "git_hash": "abc1234"}):
            result = _tools(srv)["restart_daemon"]()
        assert "abc1234" in result
        assert "restarting" in result.lower()

    def test_error(self, srv):
        with _ok({"error": "permission denied"}):
            result = _tools(srv)["restart_daemon"]()
        assert "failed" in result.lower()


# ── create_trigger ────────────────────────────────────────────────────────────

class TestCreateTrigger:
    def test_webhook_trigger(self, srv):
        resp = {
            "id": 15,
            "name": "github-prs",
            "trigger_type": "webhook",
            "token": "secret-webhook-token-xyz",
        }
        with _ok(resp):
            import asyncio
            result = asyncio.run(
                _tools(srv)["create_trigger"](
                    name="github-prs",
                    trigger_type="webhook",
                    prompt_template="New PR: {{body.title}}",
                )
            )
        assert "github-prs" in result
        assert "secret-webhook-token-xyz" in result
        assert "/hooks/secret-webhook-token-xyz" in result

    def test_url_trigger(self, srv):
        resp = {"id": 16, "name": "status-check", "trigger_type": "url"}
        with _ok(resp):
            import asyncio
            result = asyncio.run(
                _tools(srv)["create_trigger"](
                    name="status-check",
                    trigger_type="url",
                    url="https://status.example.com",
                    condition="status_changed",
                    interval_seconds=60,
                )
            )
        assert "status-check" in result
        assert "16" in result

    def test_error(self, srv):
        with _ok({"error": "invalid trigger type"}):
            import asyncio
            result = asyncio.run(
                _tools(srv)["create_trigger"](name="bad", trigger_type="invalid")
            )
        assert "Error" in result


# ── list_triggers ─────────────────────────────────────────────────────────────

class TestListTriggers:
    def test_with_triggers(self, srv):
        resp = {
            "triggers": [
                {"id": 1, "name": "github-prs", "trigger_type": "webhook", "enabled": True, "fire_count": 5},
                {"id": 2, "name": "status-check", "trigger_type": "url", "enabled": False, "fire_count": 0},
            ]
        }
        with _ok(resp):
            import asyncio
            result = asyncio.run(_tools(srv)["list_triggers"]())
        assert "github-prs" in result
        assert "status-check" in result
        assert "ON" in result
        assert "OFF" in result
        assert "fired 5x" in result

    def test_empty(self, srv):
        with _ok({"triggers": []}):
            import asyncio
            result = asyncio.run(_tools(srv)["list_triggers"]())
        assert "No triggers" in result

    def test_error(self, srv):
        with _ok({"error": "db error"}):
            import asyncio
            result = asyncio.run(_tools(srv)["list_triggers"]())
        assert "Error" in result


# ── delete_trigger ────────────────────────────────────────────────────────────

class TestDeleteTrigger:
    def test_success(self, srv):
        with _ok({"deleted": True}):
            import asyncio
            result = asyncio.run(_tools(srv)["delete_trigger"](trigger_id=5))
        assert "5" in result
        assert "deleted" in result.lower()

    def test_error(self, srv):
        with _ok({"error": "not found"}):
            import asyncio
            result = asyncio.run(_tools(srv)["delete_trigger"](trigger_id=999))
        assert "Error" in result


# ── test_trigger ──────────────────────────────────────────────────────────────

class TestTestTrigger:
    def test_success_agent_woken(self, srv):
        resp = {
            "agent_woken": True,
            "prompt": "New PR opened: Fix auth bug\nRepository: pinkybot",
        }
        with _ok(resp):
            import asyncio
            result = asyncio.run(_tools(srv)["test_trigger"](trigger_id=7))
        assert "7" in result
        assert "woken" in result.lower() or "successfully" in result.lower()
        assert "New PR" in result

    def test_wake_failed(self, srv):
        resp = {"agent_woken": False, "prompt": "test prompt"}
        with _ok(resp):
            import asyncio
            result = asyncio.run(_tools(srv)["test_trigger"](trigger_id=8))
        assert "failed" in result.lower() or "Wake attempt failed" in result

    def test_error(self, srv):
        with _ok({"error": "trigger not found"}):
            import asyncio
            result = asyncio.run(_tools(srv)["test_trigger"](trigger_id=0))
        assert "Error" in result


# -- async trigger tools must not block the event loop ------------------------

class TestTriggerToolsOffLoop:
    def test_create_trigger_api_call_runs_off_event_loop(self, srv):
        """The blocking urlopen must run in a worker thread: async tools run
        on the (shared) server event loop, so an inline 30s urlopen would
        stall every agent on that loop."""
        import asyncio
        import threading

        seen_threads: list[threading.Thread] = []

        def _urlopen(req, timeout=30):
            seen_threads.append(threading.current_thread())
            body = json.dumps({"id": 1, "name": "t", "trigger_type": "url"}).encode()
            resp = MagicMock()
            resp.read.return_value = body
            resp.__enter__ = lambda s: s
            resp.__exit__ = MagicMock(return_value=False)
            return resp

        async def _run():
            loop_thread = threading.current_thread()
            result = await _tools(srv)["create_trigger"](
                name="t", trigger_type="url", url="https://x.example"
            )
            return loop_thread, result

        with patch("urllib.request.urlopen", side_effect=_urlopen):
            loop_thread, result = asyncio.run(_run())

        assert "created" in result
        assert seen_threads
        assert all(t is not loop_thread for t in seen_threads)


# ── Research pipeline ─────────────────────────────────────────────────────────

class TestResearchPipeline:
    def test_create_research_topic_auto_assign(self, srv):
        def _urlopen(req, timeout=30):
            url = req.full_url if hasattr(req, "full_url") else str(req)
            if "/assign" in url:
                data = {"title": "AI trends", "status": "assigned"}
            else:
                data = {"id": 20, "title": "AI trends"}
            body = json.dumps(data).encode()
            resp = MagicMock()
            resp.read.return_value = body
            resp.__enter__ = lambda s: s
            resp.__exit__ = MagicMock(return_value=False)
            return resp

        with patch("urllib.request.urlopen", side_effect=_urlopen):
            result = _tools(srv)["create_research_topic"](
                title="AI trends",
                description="Research AI trends in 2026",
                priority="high",
                tags="AI,trends",
                auto_assign=True,
            )
        assert "AI trends" in result
        assert "20" in result
        assert "assigned" in result.lower()

    def test_create_research_topic_no_auto_assign(self, srv):
        with _ok({"id": 21, "title": "Blockchain"}):
            result = _tools(srv)["create_research_topic"](
                title="Blockchain",
                auto_assign=False,
            )
        assert "21" in result
        assert "Blockchain" in result
        # Should not have "assigned to you"
        assert "Start researching" not in result

    def test_create_research_error(self, srv):
        with _ok({"error": "duplicate topic"}):
            result = _tools(srv)["create_research_topic"](title="Duplicate")
        assert "Failed" in result

    def test_list_research_topics(self, srv):
        resp = {
            "topics": [
                {"id": 1, "title": "AI trends", "status": "assigned", "priority": "high", "brief_count": 2, "assigned_agent": "barsik"},
                {"id": 2, "title": "Blockchain", "status": "open", "priority": "normal", "brief_count": 0, "assigned_agent": None},
            ]
        }
        with _ok(resp):
            result = _tools(srv)["list_research_topics"]()
        assert "AI trends" in result
        assert "Blockchain" in result
        assert "barsik" in result

    def test_list_research_topics_empty(self, srv):
        with _ok({"topics": []}):
            result = _tools(srv)["list_research_topics"]()
        assert "No research topics" in result

    def test_list_research_topics_with_status_filter(self, srv):
        resp = {"topics": [{"id": 3, "title": "Open topic", "status": "open", "priority": "low", "brief_count": 0, "assigned_agent": None}]}
        with _ok(resp):
            result = _tools(srv)["list_research_topics"](status="open")
        assert "Open topic" in result

    def test_get_research_detail(self, srv):
        resp = {
            "topic": {"id": 5, "title": "ML Research", "status": "in_review", "priority": "high", "description": "About ML", "assigned_agent": "barsik"},
            "briefs": [
                {"id": 10, "version": 1, "status": "draft", "created_at": "2026-01-01", "summary": "ML is cool", "key_findings": "fast convergence"}
            ],
            "reviews": [
                {"reviewer": "pushok", "verdict": "approve", "confidence": 4, "comments": "Good work"}
            ],
        }
        with _ok(resp):
            result = _tools(srv)["get_research_detail"](topic_id=5)
        assert "ML Research" in result
        assert "ML is cool" in result
        assert "pushok" in result
        assert "approve" in result

    def test_get_research_detail_error(self, srv):
        with _ok({"error": "not found"}):
            result = _tools(srv)["get_research_detail"](topic_id=999)
        assert "Failed" in result

    def test_claim_research_topic(self, srv):
        with _ok({"title": "Open topic", "status": "assigned"}):
            result = _tools(srv)["claim_research_topic"](topic_id=10)
        assert "10" in result
        assert "assigned" in result.lower() or "Claimed" in result

    def test_claim_research_topic_error(self, srv):
        with _ok({"error": "already assigned"}):
            result = _tools(srv)["claim_research_topic"](topic_id=10)
        assert "Failed" in result

    def test_publish_research(self, srv):
        with _ok({"published": True, "topic_id": 5}):
            result = _tools(srv)["publish_research"](topic_id=5)
        assert "5" in result
        assert "Published" in result or "published" in result.lower()

    def test_publish_research_error(self, srv):
        with _ok({"error": "no brief"}):
            result = _tools(srv)["publish_research"](topic_id=99)
        assert "Failed" in result

    def test_submit_research_brief(self, srv):
        with _ok({"id": 50, "version": 1, "status": "draft"}):
            result = _tools(srv)["submit_research_brief"](
                topic_id=5,
                content="# Research\n\nDetailed findings...",
                summary="AI is growing fast",
                sources="arxiv.org, papers.ai",
                key_findings="rapid growth, new models",
            )
        assert "5" in result
        assert "50" in result
        assert "draft" in result

    def test_submit_research_brief_error(self, srv):
        with _ok({"error": "topic not found"}):
            result = _tools(srv)["submit_research_brief"](
                topic_id=999,
                content="content",
            )
        assert "Failed" in result

    def test_export_research_pdf_signs_request_and_writes_to_data_exports(
        self, srv, monkeypatch
    ):
        """The export request must carry internal-auth headers (/research is
        behind the auth gate) and write under <repo>/data/exports, not a path
        derived from string-mangling api_url."""
        monkeypatch.setenv("PINKY_AGENT_KEY", "test-signing-key")
        seen_reqs = []

        def _urlopen(req, timeout=30):
            seen_reqs.append(req)
            resp = MagicMock()
            resp.headers.get.return_value = 'attachment; filename="../sneaky.pdf"'
            resp.read.return_value = b"%PDF-1.4 fake"
            resp.__enter__ = lambda s: s
            resp.__exit__ = MagicMock(return_value=False)
            return resp

        with patch("urllib.request.urlopen", side_effect=_urlopen):
            result = _tools(srv)["export_research_pdf"](topic_id=7)

        data = json.loads(result)
        try:
            assert data.get("success") is True
            assert data["filename"] == "sneaky.pdf"
            from pathlib import Path
            out = Path(data["path"])
            assert out.parent.name == "exports"
            assert out.parent.parent.name == "data"
            assert out.read_bytes() == b"%PDF-1.4 fake"
            req = seen_reqs[0]
            assert req.get_header("X-pinky-agent") == "barsik"
            assert req.get_header("X-pinky-signature")
            assert req.get_header("X-pinky-timestamp")
        finally:
            if data.get("path"):
                import os
                try:
                    os.unlink(data["path"])
                except OSError:
                    pass

    def test_submit_research_review(self, srv):
        with _ok({"id": 30, "verdict": "approve"}):
            result = _tools(srv)["submit_research_review"](
                topic_id=5,
                brief_id=10,
                verdict="approve",
                comments="Looks great!",
                confidence=5,
            )
        assert "10" in result
        assert "approve" in result

    def test_submit_research_review_error(self, srv):
        with _ok({"error": "brief not found"}):
            result = _tools(srv)["submit_research_review"](
                topic_id=5,
                brief_id=999,
                verdict="reject",
            )
        assert "Failed" in result

    def test_get_my_research_assignments(self, srv):
        resp = {
            "topics": [
                {"id": 1, "title": "Assigned topic", "status": "assigned", "priority": "high",
                 "assigned_agent": "barsik", "reviewer_agents": []},
                {"id": 2, "title": "Open topic", "status": "open", "priority": "normal",
                 "assigned_agent": None, "reviewer_agents": [], "description": "Open for anyone"},
                {"id": 3, "title": "Review topic", "status": "in_review", "priority": "normal",
                 "assigned_agent": "pushok", "reviewer_agents": ["barsik"]},
            ]
        }
        with _ok(resp):
            result = _tools(srv)["get_my_research_assignments"]()
        assert "Assigned topic" in result
        assert "ASSIGNED TO YOU" in result
        assert "Open topic" in result
        assert "OPEN" in result

    def test_get_my_research_assignments_empty(self, srv):
        with _ok({"topics": []}):
            result = _tools(srv)["get_my_research_assignments"]()
        assert "No research" in result

    def test_get_my_research_assignments_error(self, srv):
        with _ok({"error": "db error"}):
            result = _tools(srv)["get_my_research_assignments"]()
        assert "Failed" in result


# ── render_pdf ────────────────────────────────────────────────────────────────

class TestRenderPdf:
    def test_success(self, srv):
        resp = {"path": "/data/exports/document.pdf", "filename": "document.pdf"}
        with _ok(resp):
            result = _tools(srv)["render_pdf"](
                content="# My Report\n\nSome content here.",
                filename="my-report.pdf",
                title="My Report",
            )
        result_data = json.loads(result)
        assert result_data.get("path") or result_data.get("filename")

    def test_error(self, srv):
        with _ok({"error": "weasyprint not installed"}):
            result = _tools(srv)["render_pdf"](content="# Test")
        result_data = json.loads(result)
        assert "error" in result_data


# ── send_file_to_agent ────────────────────────────────────────────────────────

class TestSendFileToAgent:
    def test_relative_path_rejected(self, srv):
        result = _tools(srv)["send_file_to_agent"](
            to_agent="pushok",
            file_path="relative/path/file.pdf",
        )
        data = json.loads(result)
        assert "error" in data
        assert "absolute" in data["error"].lower()

    def test_file_not_found(self, srv):
        result = _tools(srv)["send_file_to_agent"](
            to_agent="pushok",
            file_path="/nonexistent/path/file.pdf",
        )
        data = json.loads(result)
        assert "error" in data
        assert "not found" in data["error"].lower() or "File not found" in data["error"]

    def test_success_via_api(self, srv, tmp_path):
        test_file = tmp_path / "test.pdf"
        test_file.write_bytes(b"PDF content")
        resp = {"file_name": "test.pdf", "transferred_path": "/shared/test.pdf"}
        with _ok(resp):
            result = _tools(srv)["send_file_to_agent"](
                to_agent="pushok",
                file_path=str(test_file),
                description="Test PDF",
            )
        data = json.loads(result)
        assert data.get("sent") is True
        assert data.get("to") == "pushok"

    def test_api_error_is_reported_not_silently_retried_locally(self, srv, tmp_path):
        """An API failure must surface as an error, never as a fake local
        'sent' (the old AgentComms fallback wrote to a DB the daemon never
        reads, so the recipient never saw the file)."""
        test_file = tmp_path / "test.pdf"
        test_file.write_bytes(b"PDF content")
        with _ok({"error": "connection refused"}):
            result = _tools(srv)["send_file_to_agent"](
                to_agent="pushok",
                file_path=str(test_file),
            )
        data = json.loads(result)
        assert data.get("sent") is not True
        assert "connection refused" in data.get("error", "")


# ── agent_status (presence endpoint) ─────────────────────────────────────────

class TestAgentStatusPresence:
    def test_online_with_streaming(self, srv):
        resp = {
            "status": "online",
            "display_name": "Pushok",
            "streaming": True,
            "last_seen": 1700000000,
        }
        with _ok(resp):
            result = _tools(srv)["agent_status"](name="pushok")
        assert "Pushok" in result
        assert "online" in result
        assert "streaming" in result.lower()

    def test_offline_no_last_seen(self, srv):
        resp = {"status": "offline", "display_name": "Ryzhik", "streaming": False, "last_seen": 0}
        with _ok(resp):
            result = _tools(srv)["agent_status"](name="ryzhik")
        assert "offline" in result

    def test_error_returns_fallback(self, srv):
        with _ok({"error": "not found"}):
            result = _tools(srv)["agent_status"](name="ghost")
        assert "ghost" in result or "not found" in result.lower()


# ── Tool gate regression ─────────────────────────────────────────────────────

CORE_TOOLS = {
    "agent_status", "block_task", "check_inbox", "check_my_health",
    "claim_task", "complete_task", "context_restart", "context_status",
    "create_task", "get_next_task", "get_owner_profile", "get_task",
    "list_agents", "list_my_skills", "load_my_context",
    "load_skill", "mcp_probe", "mesh_remote_send", "save_my_context",
    "search_history", "send_file_to_agent", "send_heartbeat",
    "send_to_agent", "set_thinking_effort", "who_am_i",
}

# Tools moved to "extras" gate (rarely used, saves tool count)
EXTRAS_TOOLS = {
    "get_agent_card", "get_attribution", "render_pdf", "spawn_clone",
}


class TestKbUrlEncoding:
    def _capture_urls(self, response: dict):
        seen: list[str] = []

        def _urlopen(req, timeout=30):
            seen.append(req.full_url if hasattr(req, "full_url") else str(req))
            body = json.dumps(response).encode()
            resp = MagicMock()
            resp.read.return_value = body
            resp.__enter__ = lambda s: s
            resp.__exit__ = MagicMock(return_value=False)
            return resp

        return seen, patch("urllib.request.urlopen", side_effect=_urlopen)

    def test_kb_search_encodes_query_params(self, srv):
        seen, patched = self._capture_urls({"results": []})
        with patched:
            _tools(srv)["kb_search"](query="alpha & scope=raw", scope="wiki")

        assert "q=alpha+%26+scope%3Draw" in seen[0]
        assert "&scope=wiki" in seen[0]
        assert "alpha & scope=raw" not in seen[0]

    def test_kb_wiki_slug_encodes_path_specials(self, srv):
        seen, patched = self._capture_urls({"content": "ok"})
        with patched:
            result = _tools(srv)["kb_get_wiki"](topic="topics/foo bar?draft=1")

        assert result == "ok"
        assert "/kb/wiki/topics/foo%20bar%3Fdraft%3D1?include_content=true" in seen[0]

    def test_kb_raw_source_id_encodes_path_segment(self, srv):
        seen, patched = self._capture_urls({})
        with patched:
            result = _tools(srv)["kb_delete_raw"](source_id="raw/odd id")

        assert "deleted" in result.lower()
        assert "/kb/raw/raw%2Fodd%20id" in seen[0]


class TestToolGates:
    def test_core_only_has_25_tools(self):
        """No gates → only core tools registered.

        Was 23; +1 in #663 with the addition of ``mcp_probe`` (MCP bind probe);
        +1 with the read only ``get_task`` tool.
        """
        srv = create_server(agent_name="test", tool_gates=[])
        tools = {t.name for t in srv._tool_manager.list_tools()}
        assert tools == CORE_TOOLS

    def test_all_gates_has_74_tools(self):
        """All gates → full tool set.

        +1 in #145 with ``register_agent`` (admin gate) → 69, then +1 in #663
        with the core ``mcp_probe`` tool → 70. (Had dropped 69→68 in #552 with
        the removal of ``request_sleep``.) #924 adds ``update_wake_schedule``
        → 71; #984 adds sanctioned pending-wake discard → 72; the read only
        ``get_task`` (core) and ``get_schedule`` (schedule gate) tools → 74.
        """
        all_gates = [
            "extras", "kb", "research", "presentations", "triggers",
            "schedule", "skill-admin", "admin", "tasks-admin",
        ]
        srv = create_server(agent_name="test", tool_gates=all_gates)
        tools = srv._tool_manager.list_tools()
        assert len(tools) == 74

    def test_extras_gate_adds_extras_tools(self):
        """Enabling 'extras' gate adds get_attribution, render_pdf, etc."""
        srv = create_server(agent_name="test", tool_gates=["extras"])
        tools = {t.name for t in srv._tool_manager.list_tools()}
        assert tools == CORE_TOOLS | EXTRAS_TOOLS

    def test_single_gate_adds_only_its_tools(self):
        """Enabling only 'kb' adds KB tools, nothing else."""
        srv = create_server(agent_name="test", tool_gates=["kb"])
        tools = {t.name for t in srv._tool_manager.list_tools()}
        kb_tools = {"kb_ingest", "kb_search", "kb_get_wiki", "kb_stats",
                     "kb_run_librarian", "kb_save_wiki", "kb_delete_wiki",
                     "kb_delete_raw", "kb_update_raw"}
        assert tools == CORE_TOOLS | kb_tools


# ── register_agent (#145, admin gate) ───────────────────────────────────────────

class TestRegisterAgent:
    def test_creates_and_assigns_skills(self, srv):
        # Mock ordering (matched in insertion order, method-blind):
        #   /skills/      → skill-assign POSTs
        #   /agents       → the POST create
        with _mock_api({
            "/skills/": {"assigned": True},
            "/agents": {"name": "mora", "display_name": "Mora", "model": "opus"},
            "*": {},
        }):
            out = _tools(srv)["register_agent"](
                name="mora", display_name="Mora", model="opus", role="worker",
                skills=["pinky-memory", "file-access"],
            )
        assert "Registered agent 'mora'" in out
        assert "pinky-memory" in out and "file-access" in out
        assert "by barsik" in out  # audit: caller recorded

    def test_privileged_role_requires_confirm(self, srv):
        # Guard fires BEFORE any API call — no agent should be created.
        with _ok({"name": "mora"}):
            out = _tools(srv)["register_agent"](name="mora", role="dreamer")
        assert "Refusing" in out
        assert "confirm_privileged_role" in out

    def test_privileged_role_with_confirm_proceeds(self, srv):
        with _mock_api({
            "/skills/": {"assigned": True},
            "/agents": {"name": "mora", "display_name": "Mora", "model": "opus"},
            "*": {},
        }):
            out = _tools(srv)["register_agent"](
                name="mora", role="dreamer", confirm_privileged_role=True,
                skills=["pinky-memory"],
            )
        assert "Registered agent 'mora'" in out
        assert "privileged role" in out.lower()

    def test_create_error_surfaces(self, srv):
        # POST /agents genuinely fails on e.g. an invalid name
        # (_validate_agent_name → 400), and the error must surface.
        with _mock_api({
            "/agents": {
                "error": '{"detail":{"code":"invalid_agent_name"}}',
                "status": 400,
            },
            "*": {},
        }):
            out = _tools(srv)["register_agent"](
                name="../victim",
                role="worker",
            )
        assert "Failed to register" in out
        assert "HTTP 400" in out
        assert "invalid_agent_name" in out
        assert "victim" not in out

    def test_existing_name_refused(self, srv):
        # The API's DB-level collision is authoritative; MCP surfaces its 409.
        with _mock_api({
            "/agents": {"error": "already exists", "status": 409},
            "*": {},
        }):
            out = _tools(srv)["register_agent"](
                name="barsik", role="worker", soul="would-overwrite",
            )
        assert "Refusing to register 'barsik'" in out
        assert "HTTP 409" in out
        assert "already exists" in out
        assert "Registered agent" not in out

    def test_create_transport_error_aborts(self, srv):
        with _mock_api({
            "/agents": {"error": "internal server error", "status": 500},
            "*": {},
        }):
            out = _tools(srv)["register_agent"](name="mora", role="worker")
        assert "HTTP 500" in out
        assert "Registered agent" not in out

    def test_skill_failure_reported(self, srv):
        with _mock_api({
            "/skills/": {"error": "no such skill"},
            "/agents": {"name": "mora"},
            "*": {},
        }):
            out = _tools(srv)["register_agent"](name="mora", skills=["bogus-skill"])
        assert "FAILED" in out

    def test_gated_to_admin(self):
        from pinky_self.server import create_server
        with_admin = {t.name for t in create_server(
            agent_name="x", tool_gates=["admin"])._tool_manager.list_tools()}
        without = {t.name for t in create_server(
            agent_name="x", tool_gates=[])._tool_manager.list_tools()}
        assert "register_agent" in with_admin
        assert "register_agent" not in without

    def test_isolation_mode_flows_into_payload(self, srv):
        """#149 phase-3: the isolation_mode arg is forwarded in the POST body;
        default is 'local'."""
        bodies: list[dict] = []

        def _urlopen(req, timeout=30):
            url = req.full_url if hasattr(req, "full_url") else str(req)
            # Record the POST /agents create body (has a data payload).
            if url.endswith("/agents") and getattr(req, "data", None):
                bodies.append(json.loads(req.data.decode()))
            data = {"error": "not found", "status": 404} if url.endswith("/agents/mora") \
                else {"name": "mora", "model": "opus"}
            resp = MagicMock()
            resp.read.return_value = json.dumps(data).encode()
            resp.__enter__ = lambda s: s
            resp.__exit__ = MagicMock(return_value=False)
            return resp

        with patch("urllib.request.urlopen", side_effect=_urlopen):
            _tools(srv)["register_agent"](
                name="mora", isolated=True, isolation_mode="unix_user",
            )
        assert bodies and bodies[0]["isolation_mode"] == "unix_user"
        assert bodies[0]["isolated"] is True

        bodies.clear()
        with patch("urllib.request.urlopen", side_effect=_urlopen):
            _tools(srv)["register_agent"](name="mora")
        assert bodies and bodies[0]["isolation_mode"] == "local"


@pytest.mark.parametrize("last_run,last_delivered,detail", [
    (120.0, 125.5, "last ran at 120.0, last delivered at 125.5"),
    (0, 0, "never run, never delivered"),
])
def test_schedule_list_distinguishes_fire_and_delivery(srv, last_run, last_delivered, detail):
    response = {"schedules": [{
        "id": 7, "name": "hourly", "cron": "0 * * * *", "enabled": True,
        "prompt": "work", "last_run": last_run, "last_delivered": last_delivered,
    }]}
    with _ok(response):
        result = _tools(srv)["list_my_schedules"]()
    assert result == "#7 [active] hourly: 0 * * * * — work (" + detail + ")"
