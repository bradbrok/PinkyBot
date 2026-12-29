"""Pinky Self — MCP server for agent self-management.

Gives agents tools to manage their own lifecycle:
- Wake schedules (set/update/list/remove cron jobs)
- Context management (save/load continuation state)
- Task management (claim, complete, block, get next)
- Health monitoring (check own status)

This server runs alongside the agent and connects to the
PinkyBot API on localhost. Agents call these tools naturally
during their work loop.

Note: agent-initiated deep sleep (`request_sleep` tool +
`POST /agents/{name}/sleep` endpoint) was removed in PR #552.
It was a Pulse v2 carry-over: it fully closed the session
instead of idle-sleeping with a retained resume_handle, which
broke broker auto-wake from inbound platform messages
(Telegram in particular — web chat hid the bug by cold-
starting a fresh session via its own path). The watchdog
idle-sleep at the agent's idle threshold is now the single
sleep path; it preserves the resume handle so any platform's
inbound message can warm-wake the agent.
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable
from datetime import datetime, timezone

from mcp.server.fastmcp import FastMCP
from mcp.types import ToolAnnotations

from pinky_daemon.auth import build_internal_auth_headers, resolve_request_signing_secret
from pinky_daemon.isolated_policy import isolated_read_refusal
from pinky_daemon.mcp_reads import offload_read_tools
from pinky_daemon.shared_mcp import (
    LazyAgentName,
    record_mcp_success,
    record_probe_success,
    resolve_lazy,
)
from pinky_daemon.skill_sections import (
    effective_skill_load_cap,
    render_default,
    render_section,
)

# Claude Code saves an MCP tool result to a file (and shows the model only a short preview)
# once it is longer than the tool's result-size limit, which defaults to 50,000 characters.
# A tool can raise that limit (up to 500,000) by declaring this key in the _meta of its
# tools/list definition; the same key on a call result is ignored. A skill body is
# instructions the model must read in full, so load_skill declares a limit above the
# largest skill text, keeping the whole skill inline.
LOAD_SKILL_RESULT_META = {"anthropic/maxResultSizeChars": 200_000}


def _log(msg: str) -> None:
    print(msg, file=sys.stderr, flush=True)


def create_server(
    *,
    agent_name: str = "",
    api_url: str = "http://localhost:8888",
    host: str = "127.0.0.1",
    port: int = 8010,
    tool_gates: list[str] | None = None,
    signing_key_resolver: Callable[[str], str | None] | None = None,
) -> FastMCP:
    """Create the pinky-self MCP server.

    Args:
        agent_name: The agent's own name (injected at startup).
        api_url: PinkyBot API URL.
        tool_gates: List of gate names to activate (e.g. ["kb", "research"]).
                    Empty list = core tools only.
        signing_key_resolver: #623 shared-SSE per-request key binding —
            ``agent_name -> per-agent signing key | None``. In shared mode the
            server process has no PINKY_AGENT_KEY env (one process, many agents),
            so the daemon passes this resolver to look up the request's resolved
            agent's key. Stdio mode passes None and relies on PINKY_AGENT_KEY in
            the process env (increment 2). Either way falls back to the global
            secret so dual-accept keeps working.
    """
    if tool_gates is None:
        tool_gates = []

    # Wrap agent_name in LazyAgentName for shared SSE mode support.
    # In stdio mode, resolves to the original value. In shared mode,
    # resolves to the ContextVar set by the AgentNameMiddleware.
    agent_name = LazyAgentName(agent_name)

    mcp = FastMCP("pinky-self", host=host, port=port)

    def _read_refusal(status: int, error_body: str, caller: str) -> bool:
        if status != 403:
            return False
        try:
            return json.loads(error_body) == isolated_read_refusal(caller)
        except (ValueError, TypeError):
            return False

    def _api(
        method: str, path: str, body: dict | None = None, *, timeout: float = 30,
    ) -> dict:
        """Call the PinkyBot API."""
        url = f"{api_url}{path}"
        data = json.dumps(resolve_lazy(body)).encode() if body else None
        headers = {"Content-Type": "application/json"} if data else {}
        agent = str(agent_name)
        headers.update(build_internal_auth_headers(
            resolve_request_signing_secret(agent, signing_key_resolver),
            agent_name=agent,
            method=method,
            path=path,
        ))
        req = urllib.request.Request(
            url, data=data, method=method,
            headers=headers,
        )
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return json.loads(resp.read())
        except urllib.error.HTTPError as e:
            error_body = e.read().decode("utf-8", errors="replace")
            if method in {"GET", "HEAD"} and _read_refusal(e.code, error_body, agent):
                return {"error": "This read is not available to this caller.", "status": 403,
                        "_isolated_read_refused": True}
            return {"error": error_body, "status": e.code}
        except Exception as e:
            return {"error": str(e)}

    async def _api_async(method: str, path: str, body: dict | None = None) -> dict:
        """Call the PinkyBot API off the event loop.

        Async tools run directly on the server's event loop; the blocking
        urlopen in _api would otherwise stall every session sharing the loop
        for up to its 30s timeout.
        """
        return await asyncio.to_thread(_api, method, path, body)

    def _format_age(seconds: float | int | None) -> str:
        """Render compact age text for saved context metadata."""
        if seconds is None:
            return "unknown"
        total = max(int(seconds), 0)
        if total < 60:
            return f"{total}s"
        minutes, sec = divmod(total, 60)
        if minutes < 60:
            return f"{minutes}m" if sec == 0 else f"{minutes}m {sec}s"
        hours, minutes = divmod(minutes, 60)
        if hours < 24:
            return f"{hours}h" if minutes == 0 else f"{hours}h {minutes}m"
        days, hours = divmod(hours, 24)
        return f"{days}d" if hours == 0 else f"{days}d {hours}h"

    def _format_timestamp(ts: float | int | None) -> str:
        """Render a saved timestamp in UTC for clarity across restarts."""
        if not ts:
            return "unknown time"
        return datetime.fromtimestamp(float(ts), tz=timezone.utc).strftime("%Y-%m-%d %H:%M UTC")

    def _register_schedule_tools():
        # ── Wake Schedules ─────────────────────────────────────

        @mcp.tool()
        def set_wake_schedule(
            cron: str,
            name: str = "",
            prompt: str = "",
            timezone: str = "America/Los_Angeles",
            direct_send: bool = False,
            target_channel: str = "",
            one_shot: bool = False,
        ) -> str:
            """Set a cron schedule. Default: prompt sent TO YOU as input (wake mode).
            Distinct concurrent schedules need distinct names. To edit an existing
            schedule, use update_wake_schedule with its ID.
            direct_send=True: prompt sent as message to target_channel (no agent processing).
            one_shot=True: auto-disables after one fire.
            In wake mode, the prompt is an instruction — to send a message, tell yourself to call send().
            Use chat IDs not display names.
            """
            result = _api("POST", f"/agents/{agent_name}/schedules", {
                "name": name or "self_scheduled",
                "cron": cron,
                "prompt": prompt or f"Self-scheduled wake: {name}",
                "timezone": timezone,
                "direct_send": direct_send,
                "target_channel": target_channel,
                "one_shot": one_shot,
            })
            if "error" in result:
                return f"Failed to set schedule: {result['error']}"
            mode = "direct-send" if direct_send else "wake"
            shot = ", one-shot" if one_shot else ""
            return f"Schedule '{result.get('name', name)}' set: {cron} ({timezone}), mode={mode}{shot}. ID: {result.get('id')}"

        @mcp.tool()
        def update_wake_schedule(
            schedule_id: int,
            cron: str | None = None,
            prompt: str | None = None,
            timezone: str | None = None,
            name: str | None = None,
            direct_send: bool | None = None,
            target_channel: str | None = None,
            one_shot: bool | None = None,
        ) -> str:
            """Update selected fields without changing a wake schedule's ID.

            Distinct concurrent schedules need distinct names; renaming onto another
            enabled schedule's name is refused.
            """
            values = {
                "cron": cron,
                "prompt": prompt,
                "timezone": timezone,
                "name": name,
                "direct_send": direct_send,
                "target_channel": target_channel,
                "one_shot": one_shot,
            }
            body = {field: value for field, value in values.items() if value is not None}
            if not body:
                return "Failed to update schedule: provide at least one field to change."
            result = _api(
                "PATCH",
                f"/agents/{agent_name}/schedules/{schedule_id}",
                body,
            )
            if "error" in result:
                return f"Failed to update schedule #{schedule_id}: {result['error']}"
            return (
                f"Schedule #{schedule_id} updated: {result.get('name', '')} — "
                f"{result.get('cron', '')} ({result.get('timezone', '')})."
            )

        def _recent_one_shot(schedule: dict, now: float) -> bool:
            if not schedule.get("one_shot"):
                return False
            # The newest valid fire is recent if either timestamp is in the window.
            fires = (schedule.get("last_run"), schedule.get("last_accepted_fired_at"))
            return any(
                type(fired) in (int, float) and 0 < fired <= now and now - fired <= 86_400
                for fired in fires
            )

        @mcp.tool(annotations=ToolAnnotations(readOnlyHint=True))
        def list_my_schedules(include_disabled: bool = False) -> str:
            """List enabled schedules and one-shots that fired in the last 24 hours.
            Set include_disabled=true to show all schedules.
            """
            result = _api("GET", f"/agents/{agent_name}/schedules?enabled_only=false")
            if "error" in result:
                return f"Failed to list schedules: {result['error']}"
            schedules = result.get("schedules", [])
            if not schedules:
                return "No schedules set."
            now = time.time()
            lines = []
            for s in schedules:
                if not include_disabled and not s["enabled"] and not _recent_one_shot(s, now):
                    continue
                status = "active" if s["enabled"] else "disabled"
                last = s.get("last_run", 0)
                last_str = f"last ran at {last}" if last else "never run"
                delivered = s.get("last_delivered", 0)
                delivered_str = f"last delivered at {delivered}" if delivered else "never delivered"
                lines.append(f"#{s['id']} [{status}] {s['name']}: {s['cron']} — {s.get('prompt', '')[:80]} ({last_str}, {delivered_str})")
            hidden = len(schedules) - len(lines)
            if hidden:
                if not lines:
                    lines.append("No active schedules.")
                noun = "schedule" if hidden == 1 else "schedules"
                lines.append(
                    f"{hidden} disabled {noun} hidden. Use include_disabled=true to show all."
                )
            return "\n".join(lines)

        @mcp.tool(annotations=ToolAnnotations(readOnlyHint=True))
        def get_schedule(schedule_id: int) -> str:
            """Return the full record of one of your own wake schedules as JSON.

            Same rows as list_my_schedules, with the prompt untruncated: id, agent_name, name, prompt,
            cron, timezone, enabled, one_shot, direct_send, target_channel,
            last_run, last_delivered, last_accepted_fired_at, next_run and created_at.
            A schedule owned by another agent is refused.
            """
            result = _api("GET", f"/agents/{agent_name}/schedules?enabled_only=false")
            if not isinstance(result, dict):
                return (
                    f"Failed to get schedule #{schedule_id}: unexpected response "
                    f"of type {type(result).__name__}"
                )
            if "error" in result:
                return f"Failed to get schedule #{schedule_id}: {result['error']}"
            rows = result.get("schedules") or []
            schedule = next(
                (
                    s for s in rows
                    if isinstance(s, dict) and s.get("id") == schedule_id
                ),
                None,
            )
            if schedule is None:
                return f"Schedule #{schedule_id} not found among your schedules."
            return json.dumps(schedule, indent=2, ensure_ascii=False)

        @mcp.tool()
        def remove_wake_schedule(schedule_id: int) -> str:
            """Delete a wake schedule by ID (from list_my_schedules)."""
            result = _api("DELETE", f"/agents/{agent_name}/schedules/{schedule_id}")
            if result.get("deleted"):
                return f"Schedule #{schedule_id} removed."
            return f"Failed to remove schedule: {result.get('error', 'not found')}"

        @mcp.tool()
        def discard_pending_schedule_wake(pending_id: int) -> str:
            """Discard one stranded wake from your own durable outbox by row ID.

            Find the row ID in "pending #<id>" in the restart context's
            "Owed scheduled wakes" list. Discard works only on rows that are
            not yet abandoned. Lost-paste entries are already abandoned:
            they cannot be discarded and leave the list 24 hours after
            they were abandoned.

            This removes the frozen pending prompt without marking its schedule
            delivered. It cannot erase another agent's or a terminal ledger row.
            """
            result = _api(
                "DELETE",
                f"/agents/{agent_name}/pending-schedule-wakes/{pending_id}",
            )
            if result.get("discarded"):
                return f"Pending schedule wake #{pending_id} discarded."
            return (
                f"Failed to discard pending schedule wake #{pending_id}: "
                f"{result.get('error', 'not found')}"
            )


    # ── MCP transport probe (issue #663) ──────────────────────

    @mcp.tool()
    def mcp_probe(nonce: str, launch_id: str = "") -> str:
        """Liveness probe for THIS session's MCP transport (daemon bind verifier).

        No side effects beyond recording a success in the daemon's in-memory
        bind ledger. On launch the daemon may inject a silent directive asking
        you to call this with a nonce/launch_id — do NOT mention it to the user
        unless it fails and blocks startup. A successful return is positive proof
        this session's MCP client can traverse the current gateway generation.
        """
        name = str(agent_name)
        entry: dict = {}
        try:
            entry = record_probe_success(name, nonce, launch_id) or {}
        except Exception as e:  # pragma: no cover - defensive
            _log(f"[mcp_probe] ledger write failed for {name}: {e}")
        return json.dumps({
            "ok": True,
            "agent": name,
            "nonce": nonce,
            "launch_id": launch_id,
            "gateway_epoch": entry.get("gateway_epoch", ""),
            "observed_at": entry.get("observed_at", time.time()),
        })

    # ── Context Management ─────────────────────────────────

    @mcp.tool()
    def save_my_context(
        task: str = "",
        context: str = "",
        notes: str = "",
        blockers: list[str] | None = None,
        priority_items: list[str] | None = None,
        wake_action: str = "",
    ) -> str:
        """Snapshot working state for restoration after restart/sleep.
        Required by restart guard — MUST call before context_restart.
        Not for long-term memory (use reflect).

        wake_action: Required first thing to do on wake-up. Injected prominently
        at the top of the saved state so the agent acts on it immediately.
        Example: "Report deploy results to Brad on telegram"
        """
        result = _api("PUT", f"/agents/{agent_name}/context", {
            "task": task,
            "context": context,
            "notes": notes,
            "blockers": blockers or [],
            "priority_items": priority_items or [],
            "wake_action": wake_action,
            "metadata": {"source": "save_my_context", "server": "pinky-self"},
        })
        if "error" in result:
            return f"Failed to save context: {result['error']}"
        return "Context saved. You'll see this when you wake up."

    @mcp.tool(annotations=ToolAnnotations(readOnlyHint=True))
    def load_my_context() -> str:
        """Restore working state from before last restart/sleep. Call on wake-up to pick up where you left off."""
        result = _api("GET", f"/agents/{agent_name}/context")
        if "error" in result:
            return (
                f"Failed to load context: {result['error']} "
                "(do not assume a fresh start - retry before overwriting saved state)"
            )
        if result.get("context") is None:
            return "No saved context. This is a fresh start."
        ctx = result
        freshness = ctx.get("freshness", {})
        parts = []
        updated_at = ctx.get("updated_at")
        if updated_at:
            age = freshness.get("age_human") or _format_age(freshness.get("age_seconds"))
            parts.append(f"Saved: {_format_timestamp(updated_at)} ({age} ago)")
        if freshness.get("stale_warning"):
            parts.append("WARNING: Saved context is old. Verify it against current work before trusting it.")
        if ctx.get("wake_action"):
            parts.append(f"⚡ WAKE ACTION (do this FIRST): {ctx['wake_action']}")
        if ctx.get("task"):
            parts.append(f"Task: {ctx['task']}")
        if ctx.get("context"):
            parts.append(f"Context: {ctx['context']}")
        if ctx.get("notes"):
            parts.append(f"Notes: {ctx['notes']}")
        if ctx.get("blockers"):
            parts.append(f"Blockers: {', '.join(ctx['blockers'])}")
        if ctx.get("priority_items"):
            parts.append(f"Priority: {', '.join(ctx['priority_items'])}")
        return "\n".join(parts) if parts else "Context is empty."

    # ── Task Management ────────────────────────────────────

    @mcp.tool(annotations=ToolAnnotations(readOnlyHint=True))
    def get_next_task(agent_name_override: str = "") -> str:
        """Get your highest-priority unblocked task. Respects blocked_by dependencies."""
        target = agent_name_override or agent_name
        result = _api("GET", f"/tasks?assigned_agent={target}&status=pending&limit=50")
        if isinstance(result, dict) and "error" in result:
            return f"Failed to get tasks: {result['error']}"
        tasks = result if isinstance(result, list) else result.get("tasks", [])
        if not tasks:
            return "No unblocked tasks available."

        # Check blockers, caching results to avoid redundant API calls
        blocker_cache: dict[int, str] = {}

        def blocker_status(blocker_id: int) -> str:
            if blocker_id not in blocker_cache:
                r = _api("GET", f"/tasks/{blocker_id}")
                blocker_cache[blocker_id] = r.get("status", "unknown")
            return blocker_cache[blocker_id]

        priority_order = {"urgent": 0, "high": 1, "normal": 2, "low": 3}
        unblocked = []
        for t in tasks:
            blocked_by = t.get("blocked_by") or []
            if all(blocker_status(bid) == "completed" for bid in blocked_by):
                unblocked.append(t)

        if not unblocked:
            return "No unblocked tasks available."

        unblocked.sort(key=lambda t: priority_order.get(t.get("priority", "normal"), 2))
        t = unblocked[0]
        project_id = t.get("project_id") or 0
        project_str = f"Project: #{project_id}" if project_id else "Project: none"
        return (
            f"#{t['id']}: {t['title']}\n"
            f"Priority: {t.get('priority', 'normal')} | Status: {t.get('status', 'pending')}\n"
            f"Description: {t.get('description') or 'none'}\n"
            f"Tags: {', '.join(t.get('tags') or []) or 'none'}\n"
            f"{project_str}"
        )

    @mcp.tool(annotations=ToolAnnotations(readOnlyHint=True))
    def get_task(task_id: int) -> str:
        """Return the full record of one task you can see as JSON.

        Visible tasks are those assigned to you, created by you, or still
        unassigned. Every field is returned untruncated (id, title, description,
        status, priority, tags, assigned_agent, created_by, project, milestone,
        sprint, blocked_by, timestamps), plus comments (newest first, each with
        its author and time) and the subtasks you can see under the same rule;
        hidden_subtasks counts the ones omitted. Any other task is refused.
        """
        result = _api("GET", f"/tasks/{task_id}")
        if not isinstance(result, dict):
            return (
                f"Failed to get task #{task_id}: unexpected response "
                f"of type {type(result).__name__}"
            )
        if "error" in result:
            return f"Failed to get task #{task_id}: {result['error']}"
        task = result.get("task")
        if not isinstance(task, dict) or "id" not in task:
            return f"Task #{task_id} not found."
        me = str(agent_name)

        def _visible(row: dict) -> bool:
            assigned = row.get("assigned_agent") or ""
            created_by = row.get("created_by") or ""
            return not assigned or assigned == me or created_by == me

        if not _visible(task):
            return f"Task #{task_id} is not visible to you."
        subtasks = [
            s for s in (result.get("subtasks") or []) if isinstance(s, dict)
        ]
        visible_subtasks = [s for s in subtasks if _visible(s)]
        record = dict(task)
        record["subtasks"] = visible_subtasks
        record["hidden_subtasks"] = len(subtasks) - len(visible_subtasks)
        record["comments"] = result.get("comments") or []
        return json.dumps(record, indent=2, ensure_ascii=False)

    @mcp.tool()
    def claim_task(task_id: int) -> str:
        """Assign an unassigned task to yourself and set it to in_progress."""
        result = _api("POST", f"/tasks/claim/{task_id}?agent_name={agent_name}")
        if "error" in result:
            return f"Failed to claim task: {result['error']}"
        return f"Claimed task #{task_id}: {result.get('title', '')}. Status: in_progress."

    @mcp.tool()
    def complete_task(task_id: int, summary: str = "") -> str:
        """Mark a task as done and notify its creator. Include a summary of what was done."""
        result = _api("POST", f"/tasks/complete/{task_id}?agent_name={agent_name}&summary={urllib.request.quote(summary)}")
        if "error" in result:
            return f"Failed to complete task: {result['error']}"
        return f"Task #{task_id} completed. Creator has been notified."

    @mcp.tool()
    def block_task(task_id: int, reason: str = "") -> str:
        """Flag a task as blocked. Always include a reason."""
        result = _api("POST", f"/tasks/block/{task_id}?agent_name={agent_name}&reason={urllib.request.quote(reason)}")
        if "error" in result:
            return f"Failed to block task: {result['error']}"
        return f"Task #{task_id} marked as blocked: {reason}"

    @mcp.tool()
    def create_task(
        title: str,
        description: str = "",
        priority: str = "normal",
        assigned_agent: str = "",
        tags: list[str] | None = None,
    ) -> str:
        """Create a task for yourself or delegate to another agent.
        Leave assigned_agent empty to self-assign.
        """
        result = _api("POST", "/tasks", {
            "title": title,
            "description": description,
            "priority": priority,
            "assigned_agent": assigned_agent or agent_name,
            "created_by": agent_name,
            "tags": tags or [],
        })
        if "error" in result:
            return f"Failed to create task: {result['error']}"
        assignee = result.get("assigned_agent", agent_name)
        return f"Task #{result['id']} created: {title} (assigned to {assignee})"

    def _register_tasks_admin_tools():
        @mcp.tool()
        def decompose_project(project_id: int, tasks: list[dict], description: str = "") -> str:
            """Create all tasks for a project from a structured breakdown.
            Each task dict needs title (required), plus optional description, priority, tags,
            assigned_agent, milestone_id, sprint_id, blocked_by.
            """
            if description:
                _api("PUT", f"/projects/{project_id}", {"description": description})

            created = []
            failed = []
            for task in tasks:
                body = {
                    "title": task.get("title", ""),
                    "description": task.get("description", ""),
                    "priority": task.get("priority", "normal"),
                    "assigned_agent": task.get("assigned_agent", agent_name),
                    "created_by": agent_name,
                    "tags": task.get("tags", []),
                    "project_id": project_id,
                }
                if task.get("milestone_id"):
                    body["milestone_id"] = task["milestone_id"]
                if task.get("sprint_id"):
                    body["sprint_id"] = task["sprint_id"]
                if task.get("blocked_by"):
                    body["blocked_by"] = task["blocked_by"]
                result = _api("POST", "/tasks", body)
                if "error" in result:
                    failed.append(f"'{body['title']}': {result['error']}")
                else:
                    created.append(f"#{result['id']} {result.get('title', body['title'])}")

            lines = [f"Decomposed project #{project_id} — created {len(created)} tasks:"]
            lines.extend(f"  - {entry}" for entry in created)
            if failed:
                lines.append(f"Failed {len(failed)}:")
                lines.extend(f"  - {entry}" for entry in failed)
            return "\n".join(lines)

        @mcp.tool()
        def bulk_create_tasks(project_id: int, tasks: list[dict]) -> str:
            """Create multiple tasks for a project at once. Each task dict needs title (required),
            plus optional description, priority, tags, assigned_agent.
            """
            created = []
            failed = []
            for task in tasks:
                body = {
                    "title": task.get("title", ""),
                    "description": task.get("description", ""),
                    "priority": task.get("priority", "normal"),
                    "assigned_agent": task.get("assigned_agent", agent_name),
                    "created_by": agent_name,
                    "tags": task.get("tags", []),
                    "project_id": project_id,
                }
                result = _api("POST", "/tasks", body)
                if "error" in result:
                    failed.append(f"'{body['title']}': {result['error']}")
                else:
                    created.append(f"#{result['id']} {result.get('title', body['title'])}")

            lines = [f"Created {len(created)} tasks:"]
            lines.extend(f"  - {entry}" for entry in created)
            if failed:
                lines.append(f"Failed {len(failed)}:")
                lines.extend(f"  - {entry}" for entry in failed)
            return "\n".join(lines)


    def _register_presentations_tools():
        # ── Presentations ──────────────────────────────────────

        @mcp.tool(annotations=ToolAnnotations(readOnlyHint=True))
        def get_presentation_template(variant: str = "default") -> str:
            """Get the branded HTML/CSS template shell for a new presentation.
            Call before create_presentation(). Variants: default, minimal, figma, stitch.
            """
            template_default = '''<!DOCTYPE html>
    <html lang="en">
    <head>
    <meta charset="utf-8">
    <meta name="viewport" content="width=device-width, initial-scale=1">
    <title>{{TITLE}}</title>
    <style>
      @import url('https://fonts.googleapis.com/css2?family=Space+Grotesk:wght@300;400;500;600;700&family=Space+Mono:wght@400;700&display=swap');
      *, *::before, *::after { box-sizing: border-box; margin: 0; padding: 0; }
      :root {
        --bg: #0d0d0f; --surface: #141417; --surface2: #1c1c21;
        --border: #2a2a32; --text: #e8e8f0; --muted: #666680;
        --accent: #7c6af7; --accent2: #f7c56a; --accent3: #6af7b8;
        --font: \'Space Grotesk\', system-ui, sans-serif;
        --mono: \'Space Mono\', monospace;
      }
      html, body { width:100%; height:100%; overflow:hidden; background:var(--bg); color:var(--text); font-family:var(--font); }
      .deck { width:100%; height:100%; position:relative; }
      .slide {
        position:absolute; inset:0; display:flex; flex-direction:column;
        justify-content:center; align-items:center; padding:4rem;
        opacity:0; pointer-events:none;
        transition:opacity 0.4s ease, transform 0.4s ease;
        transform:translateX(40px);
      }
      .slide.active { opacity:1; pointer-events:all; transform:translateX(0); }
      .slide.prev { transform:translateX(-40px); }
      /* Tag chips */
      .tag {
        font-family:var(--mono); font-size:0.7rem; letter-spacing:0.15em;
        text-transform:uppercase; color:var(--accent);
        background:rgba(124,106,247,0.12); border:1px solid rgba(124,106,247,0.25);
        padding:0.25rem 0.75rem; border-radius:999px; margin-bottom:1.5rem;
      }
      /* Typography */
      h1 { font-size:clamp(2rem,5vw,3.5rem); font-weight:700; line-height:1.1; text-align:center; }
      h2 { font-size:clamp(1.5rem,3vw,2.2rem); font-weight:600; line-height:1.2; margin-bottom:1rem; }
      .sub { color:var(--muted); font-size:1.05rem; text-align:center; margin-top:1rem; max-width:540px; line-height:1.6; }
      .highlight  { color:var(--accent);  }
      .highlight2 { color:var(--accent2); }
      .highlight3 { color:var(--accent3); }
      /* Cards */
      .grid { display:grid; gap:1rem; width:100%; max-width:800px; }
      .grid-2 { grid-template-columns:1fr 1fr; }
      .grid-3 { grid-template-columns:1fr 1fr 1fr; }
      .card { background:var(--surface); border:1px solid var(--border); border-radius:12px; padding:1.25rem 1.5rem; }
      .card .icon { font-size:1.5rem; margin-bottom:0.5rem; }
      .card h3 { font-size:0.95rem; font-weight:600; margin-bottom:0.4rem; }
      .card p { font-size:0.82rem; color:var(--muted); line-height:1.55; }
      /* Code */
      .code {
        background:var(--surface); border:1px solid var(--border); border-radius:10px;
        font-family:var(--mono); font-size:0.78rem; line-height:1.7;
        padding:1.25rem 1.5rem; max-width:700px; width:100%; color:#c8c8e0;
      }
      .code .k { color:var(--accent); } .code .s { color:var(--accent3); }
      .code .c { color:var(--muted); } .code .n { color:var(--accent2); }
      /* Flow */
      .flow { display:flex; align-items:center; gap:0.75rem; flex-wrap:wrap; justify-content:center; max-width:760px; }
      .flow-step { background:var(--surface); border:1px solid var(--border); border-radius:10px; padding:0.75rem 1.1rem; font-size:0.82rem; text-align:center; min-width:100px; }
      .flow-step .label { font-size:0.7rem; color:var(--muted); margin-top:0.2rem; font-family:var(--mono); }
      .arrow { color:var(--muted); font-size:1.2rem; }
      /* Stats */
      .stats-row { display:flex; gap:3rem; justify-content:center; margin-top:1rem; }
      .stat { text-align:center; }
      .stat .num { font-size:3rem; font-weight:700; color:var(--accent); font-family:var(--mono); }
      .stat .lbl { font-size:0.78rem; color:var(--muted); text-transform:uppercase; letter-spacing:0.1em; margin-top:0.25rem; }
      /* Title bg glow */
      .title-slide { background:radial-gradient(ellipse at 60% 40%,rgba(124,106,247,0.12) 0%,transparent 60%),radial-gradient(ellipse at 20% 80%,rgba(106,247,184,0.06) 0%,transparent 50%); }
      .wordmark { font-family:var(--mono); font-size:0.85rem; color:var(--muted); margin-bottom:2rem; letter-spacing:0.2em; }
      /* Nav */
      .nav {
        position:fixed; bottom:2rem; left:50%; transform:translateX(-50%);
        display:flex; align-items:center; gap:1rem; z-index:100;
        background:var(--surface2); border:1px solid var(--border);
        border-radius:999px; padding:0.5rem 1rem;
      }
      .nav button { background:none; border:none; color:var(--text); cursor:pointer; font-size:1.1rem; padding:0.3rem 0.6rem; border-radius:6px; transition:background 0.15s; }
      .nav button:hover { background:var(--border); }
      .nav button:disabled { color:var(--muted); cursor:default; }
      .counter { font-family:var(--mono); font-size:0.8rem; color:var(--muted); min-width:3rem; text-align:center; }
      .dots { display:flex; gap:0.4rem; align-items:center; }
      .dot { width:6px; height:6px; border-radius:50%; background:var(--border); transition:background 0.2s,transform 0.2s; cursor:pointer; }
      .dot.active { background:var(--accent); transform:scale(1.4); }
    </style>
    </head>
    <body>
    <div class="deck" id="deck">

      <!-- SLIDE 1: Title -->
      <div class="slide title-slide active" data-index="0">
        <div class="wordmark">PINKYBOT</div>
        <div class="tag">{{TAG_1}}</div>
        <h1>{{TITLE_LINE_1}}<br><span class="highlight">{{TITLE_LINE_2}}</span></h1>
        <p class="sub">{{SUBTITLE}}</p>
      </div>

      <!-- SLIDE 2: Section -->
      <div class="slide" data-index="1">
        <div class="tag">{{TAG_2}}</div>
        <h2>{{HEADING_2} with a <span class="highlight">key word</span></h2>
        <div class="grid grid-3" style="margin-top:2rem;">
          <div class="card"><div class="icon">📌</div><h3>Point 1</h3><p>Description here.</p></div>
          <div class="card"><div class="icon">📌</div><h3>Point 2</h3><p>Description here.</p></div>
          <div class="card"><div class="icon">📌</div><h3>Point 3</h3><p>Description here.</p></div>
        </div>
      </div>

      <!-- ADD MORE SLIDES HERE following brand-presentation skill patterns -->
      <!-- Patterns: title-slide, section+cards, data/stats, flow diagram, code block, closing -->

      <!-- LAST SLIDE: Closing -->
      <div class="slide title-slide" data-index="2">
        <div class="tag">{{CLOSING_TAG}}</div>
        <h1>{{CLOSING_LINE_1}}<br><span class="highlight3">{{CLOSING_LINE_2}}</span></h1>
        <p class="sub">{{CLOSING_SUBTITLE}}</p>
      </div>

    </div>
    <div class="nav">
      <button id="prev" onclick="go(-1)" disabled>←</button>
      <div class="dots" id="dots"></div>
      <span class="counter" id="counter"></span>
      <button id="next" onclick="go(1)">→</button>
    </div>
    <script>
      const slides = document.querySelectorAll(\'.slide\');
      const dotsEl = document.getElementById(\'dots\');
      const counter = document.getElementById(\'counter\');
      let current = 0;
      slides.forEach((_,i) => {
        const d = document.createElement(\'div\');
        d.className = \'dot\' + (i===0?\' active\':\'\');
        d.onclick = () => goTo(i);
        dotsEl.appendChild(d);
      });
      counter.textContent = \'1 / \' + slides.length;
      function goTo(n) {
        slides[current].classList.remove(\'active\');
        slides[current].classList.add(\'prev\');
        setTimeout(() => slides[current].classList.remove(\'prev\'), 400);
        current = n;
        slides[current].classList.add(\'active\');
        document.querySelectorAll(\'.dot\').forEach((d,i) => d.classList.toggle(\'active\',i===current));
        counter.textContent = (current+1) + \' / \' + slides.length;
        document.getElementById(\'prev\').disabled = current===0;
        document.getElementById(\'next\').disabled = current===slides.length-1;
      }
      function go(dir) { const n=current+dir; if(n>=0&&n<slides.length) goTo(n); }
      document.addEventListener(\'keydown\', e => {
        if(e.key===\'ArrowRight\'||e.key===\' \') go(1);
        if(e.key===\'ArrowLeft\') go(-1);
      });
    </script>
    </body>
    </html>'''

            template_minimal = '''<!DOCTYPE html>
    <html lang="en">
    <head>
    <meta charset="utf-8">
    <title>{{TITLE}}</title>
    <style>
      @import url('https://fonts.googleapis.com/css2?family=Space+Grotesk:wght@400;600;700&family=Space+Mono&display=swap');
      :root { --bg:#0d0d0f; --surface:#141417; --border:#2a2a32; --text:#e8e8f0; --muted:#666680; --accent:#7c6af7; --accent2:#f7c56a; --accent3:#6af7b8; }
      *, *::before, *::after { box-sizing:border-box; margin:0; padding:0; }
      body { font-family:\'Space Grotesk\',sans-serif; background:var(--bg); color:var(--text); }
      .slide { min-height:100vh; display:flex; flex-direction:column; justify-content:center; align-items:center; padding:4rem; border-bottom:1px solid var(--border); }
      h1 { font-size:2.5rem; font-weight:700; text-align:center; }
      h2 { font-size:1.8rem; font-weight:600; margin-bottom:1rem; }
      .sub { color:var(--muted); font-size:1rem; text-align:center; margin-top:1rem; max-width:540px; line-height:1.6; }
      .tag { font-family:\'Space Mono\',monospace; font-size:0.7rem; letter-spacing:0.15em; text-transform:uppercase; color:var(--accent); background:rgba(124,106,247,0.12); border:1px solid rgba(124,106,247,0.25); padding:0.25rem 0.75rem; border-radius:999px; margin-bottom:1.5rem; }
      .highlight { color:var(--accent); } .highlight2 { color:var(--accent2); } .highlight3 { color:var(--accent3); }
      .card { background:var(--surface); border:1px solid var(--border); border-radius:12px; padding:1.25rem 1.5rem; }
      .grid { display:grid; gap:1rem; width:100%; max-width:800px; }
      .grid-2 { grid-template-columns:1fr 1fr; } .grid-3 { grid-template-columns:1fr 1fr 1fr; }
    </style>
    </head>
    <body>
      <!-- Scrollable slides — good for print/PDF export -->
      <!-- Each .slide is a full-viewport section -->
      <div class="slide">
        <div class="tag">{{TAG}}</div>
        <h1>{{TITLE}}</h1>
        <p class="sub">{{SUBTITLE}}</p>
      </div>
      <!-- Add more .slide sections here -->
    </body>
    </html>'''

            template_figma = '''<!DOCTYPE html>
    <html lang="en">
    <head>
    <meta charset="utf-8">
    <meta name="viewport" content="width=device-width, initial-scale=1">
    <title>{{TITLE}}</title>
    <link rel="preconnect" href="https://fonts.googleapis.com">
    <link rel="preconnect" href="https://fonts.gstatic.com" crossorigin>
    <link href="https://fonts.googleapis.com/css2?family=Inter:wght@300;400;500;600;700&display=swap" rel="stylesheet">
    <style>
      *, *::before, *::after { box-sizing: border-box; margin: 0; padding: 0; }
      :root {
        --bg: #FFFFFF; --surface: #F9FAFB; --surface2: #F3F4F6;
        --border: #E5E7EB; --text: #111827; --muted: #6B7280;
        --accent: #7C3AED; --accent-light: rgba(124,58,237,0.08);
        --accent-border: rgba(124,58,237,0.2);
        --font: \'Inter\', system-ui, sans-serif;
      }
      html, body { width:100%; height:100%; overflow:hidden; background:var(--bg); color:var(--text); font-family:var(--font); }
      .deck { width:100%; height:100%; position:relative; }
      .slide {
        position:absolute; inset:0; display:flex; flex-direction:column;
        justify-content:center; align-items:center; padding:4rem;
        opacity:0; pointer-events:none;
        transition:opacity 0.35s ease, transform 0.35s ease;
        transform:translateX(32px);
      }
      .slide.active { opacity:1; pointer-events:all; transform:translateX(0); }
      .slide.prev { transform:translateX(-32px); }
      .slide-inner { width:100%; max-width:860px; }
      .tag {
        display:inline-block; font-family:var(--font); font-size:0.7rem; font-weight:500;
        letter-spacing:0.08em; text-transform:uppercase; color:var(--accent);
        background:var(--accent-light); border:1px solid var(--accent-border);
        padding:0.2rem 0.65rem; border-radius:4px; margin-bottom:1.25rem;
      }
      h1 { font-size:clamp(1.8rem,4vw,3rem); font-weight:700; line-height:1.15; color:var(--text); }
      h2 { font-size:clamp(1.4rem,2.5vw,2rem); font-weight:600; line-height:1.2; color:var(--text); margin-bottom:0.75rem; }
      .sub { color:var(--muted); font-size:1rem; margin-top:0.75rem; max-width:520px; line-height:1.65; }
      .highlight { color:var(--accent); }
      .wordmark { font-size:0.78rem; font-weight:600; letter-spacing:0.12em; text-transform:uppercase; color:var(--muted); margin-bottom:2rem; }
      .title-divider { width:48px; height:3px; background:var(--accent); border-radius:2px; margin:1.25rem 0; }
      .grid { display:grid; gap:1rem; width:100%; margin-top:1.75rem; }
      .grid-3 { grid-template-columns:1fr 1fr 1fr; }
      .card { background:var(--bg); border:1.5px solid var(--border); border-radius:8px; padding:1.25rem 1.5rem; transition:border-color 0.15s, box-shadow 0.15s; }
      .card:hover { border-color:var(--accent); box-shadow:0 0 0 3px var(--accent-light); }
      .card .icon { font-size:1.4rem; margin-bottom:0.6rem; }
      .card h3 { font-size:0.9rem; font-weight:600; color:var(--text); margin-bottom:0.35rem; }
      .card p { font-size:0.82rem; color:var(--muted); line-height:1.55; }
      .title-bg { background:linear-gradient(135deg, #faf5ff 0%, #ede9fe 100%); }
      .nav { position:fixed; bottom:1.75rem; left:50%; transform:translateX(-50%); display:flex; align-items:center; gap:0.75rem; z-index:100; background:var(--bg); border:1.5px solid var(--border); border-radius:8px; padding:0.45rem 0.9rem; box-shadow:0 4px 12px rgba(0,0,0,0.08); }
      .nav button { background:none; border:none; color:var(--muted); cursor:pointer; font-size:1rem; padding:0.25rem 0.5rem; border-radius:4px; transition:background 0.15s, color 0.15s; }
      .nav button:hover { background:var(--surface2); color:var(--text); }
      .nav button:disabled { color:var(--border); cursor:default; }
      .counter { font-size:0.78rem; color:var(--muted); min-width:2.5rem; text-align:center; }
      .dots { display:flex; gap:0.35rem; align-items:center; }
      .dot { width:5px; height:5px; border-radius:50%; background:var(--border); transition:background 0.2s,transform 0.2s; cursor:pointer; }
      .dot.active { background:var(--accent); transform:scale(1.5); }
    </style>
    </head>
    <body>
    <div class="deck" id="deck">
      <div class="slide title-bg active" data-index="0">
        <div class="slide-inner">
          <div class="wordmark">{{WORDMARK}}</div>
          <div class="tag">{{TAG_1}}</div>
          <h1>{{TITLE_LINE_1}}<br><span class="highlight">{{TITLE_LINE_2}}</span></h1>
          <div class="title-divider"></div>
          <p class="sub">{{SUBTITLE}}</p>
        </div>
      </div>
      <div class="slide" data-index="1">
        <div class="slide-inner">
          <div class="tag">{{TAG_2}}</div>
          <h2>{{HEADING_2}} — <span class="highlight">{{HEADING_2_ACCENT}}</span></h2>
          <div class="grid grid-3">
            <div class="card"><div class="icon">🔷</div><h3>Component A</h3><p>Describe the first component or concept clearly.</p></div>
            <div class="card"><div class="icon">🔶</div><h3>Component B</h3><p>Describe the second component or concept clearly.</p></div>
            <div class="card"><div class="icon">🔵</div><h3>Component C</h3><p>Describe the third component or concept clearly.</p></div>
          </div>
        </div>
      </div>
      <div class="slide title-bg" data-index="2">
        <div class="slide-inner">
          <div class="tag">{{CLOSING_TAG}}</div>
          <h1>{{CLOSING_LINE_1}}<br><span class="highlight">{{CLOSING_LINE_2}}</span></h1>
          <div class="title-divider"></div>
          <p class="sub">{{CLOSING_SUBTITLE}}</p>
        </div>
      </div>
    </div>
    <div class="nav">
      <button id="prev" onclick="go(-1)" disabled>←</button>
      <div class="dots" id="dots"></div>
      <span class="counter" id="counter"></span>
      <button id="next" onclick="go(1)">→</button>
    </div>
    <script>
      const slides = document.querySelectorAll(\'.slide\');
      const dotsEl = document.getElementById(\'dots\');
      const counter = document.getElementById(\'counter\');
      let current = 0;
      slides.forEach((_,i) => { const d=document.createElement(\'div\'); d.className=\'dot\'+(i===0?\' active\':\'\'); d.onclick=()=>goTo(i); dotsEl.appendChild(d); });
      counter.textContent = \'1 / \' + slides.length;
      function goTo(n) {
        slides[current].classList.remove(\'active\'); slides[current].classList.add(\'prev\');
        setTimeout(()=>slides[current].classList.remove(\'prev\'),350);
        current=n; slides[current].classList.add(\'active\');
        document.querySelectorAll(\'.dot\').forEach((d,i)=>d.classList.toggle(\'active\',i===current));
        counter.textContent=(current+1)+\' / \'+slides.length;
        document.getElementById(\'prev\').disabled=current===0;
        document.getElementById(\'next\').disabled=current===slides.length-1;
      }
      function go(dir){const n=current+dir;if(n>=0&&n<slides.length)goTo(n);}
      document.addEventListener(\'keydown\',e=>{if(e.key===\'ArrowRight\'||e.key===\' \')go(1);if(e.key===\'ArrowLeft\')go(-1);});
    </script>
    </body>
    </html>'''

            template_stitch = '''<!DOCTYPE html>
    <html lang="en">
    <head>
    <meta charset="utf-8">
    <meta name="viewport" content="width=device-width, initial-scale=1">
    <title>{{TITLE}}</title>
    <link rel="preconnect" href="https://fonts.googleapis.com">
    <link rel="preconnect" href="https://fonts.gstatic.com" crossorigin>
    <link href="https://fonts.googleapis.com/css2?family=Google+Sans:wght@400;500;600;700&family=Roboto:wght@300;400;500&display=swap" rel="stylesheet">
    <style>
      *, *::before, *::after { box-sizing: border-box; margin: 0; padding: 0; }
      :root {
        --bg: #FAFAFA; --surface: #FFFFFF; --surface2: #F1F3F4;
        --border: #E8EAED; --text: #202124; --muted: #5F6368;
        --primary: #1A73E8; --primary-light: rgba(26,115,232,0.1);
        --accent-red: #EA4335; --accent-green: #34A853; --accent-yellow: #FBBC04;
        --shadow-1: 0 1px 3px rgba(0,0,0,0.12), 0 1px 2px rgba(0,0,0,0.08);
        --shadow-2: 0 3px 8px rgba(0,0,0,0.12), 0 1px 3px rgba(0,0,0,0.08);
        --shadow-3: 0 8px 24px rgba(0,0,0,0.12), 0 2px 6px rgba(0,0,0,0.08);
        --font: \'Google Sans\', \'Roboto\', system-ui, sans-serif;
        --font-body: \'Roboto\', system-ui, sans-serif;
        --radius: 16px;
      }
      html, body { width:100%; height:100%; overflow:hidden; background:var(--bg); color:var(--text); font-family:var(--font); }
      .deck { width:100%; height:100%; position:relative; }
      .slide {
        position:absolute; inset:0; display:flex; flex-direction:column;
        justify-content:center; align-items:center; padding:4rem;
        opacity:0; pointer-events:none;
        transition:opacity 0.4s cubic-bezier(0.4,0,0.2,1), transform 0.4s cubic-bezier(0.4,0,0.2,1);
        transform:translateX(32px);
      }
      .slide.active { opacity:1; pointer-events:all; transform:translateX(0); }
      .slide.prev { transform:translateX(-32px); }
      .slide-inner { width:100%; max-width:880px; }
      .badge { display:inline-flex; align-items:center; font-family:var(--font-body); font-size:0.72rem; font-weight:500; letter-spacing:0.04em; text-transform:uppercase; color:var(--primary); background:var(--primary-light); padding:0.3rem 0.9rem; border-radius:999px; margin-bottom:1.5rem; }
      h1 { font-size:clamp(2rem,4.5vw,3.2rem); font-weight:700; line-height:1.15; color:var(--text); }
      h2 { font-size:clamp(1.5rem,3vw,2.2rem); font-weight:600; line-height:1.2; color:var(--text); margin-bottom:0.75rem; }
      .sub { font-family:var(--font-body); color:var(--muted); font-size:1.05rem; margin-top:1rem; max-width:560px; line-height:1.7; font-weight:300; }
      .highlight { color:var(--primary); } .highlight-green { color:var(--accent-green); }
      .wordmark { font-size:0.8rem; font-weight:600; letter-spacing:0.1em; text-transform:uppercase; color:var(--muted); margin-bottom:2rem; font-family:var(--font-body); }
      .color-bar { display:flex; gap:6px; margin:1.25rem 0 0; }
      .color-bar span { height:4px; border-radius:2px; flex:1; }
      .bar-blue{background:var(--primary);} .bar-red{background:var(--accent-red);} .bar-yellow{background:var(--accent-yellow);} .bar-green{background:var(--accent-green);}
      .grid { display:grid; gap:1.25rem; width:100%; margin-top:2rem; }
      .grid-3 { grid-template-columns:1fr 1fr 1fr; }
      .card { background:var(--surface); border-radius:var(--radius); padding:1.5rem; box-shadow:var(--shadow-1); transition:box-shadow 0.2s, transform 0.2s; }
      .card:hover { box-shadow:var(--shadow-3); transform:translateY(-2px); }
      .card .icon { font-size:1.6rem; margin-bottom:0.75rem; }
      .card h3 { font-size:0.95rem; font-weight:600; color:var(--text); margin-bottom:0.4rem; }
      .card p { font-family:var(--font-body); font-size:0.83rem; color:var(--muted); line-height:1.6; }
      .title-bg { background:linear-gradient(160deg, #e8f0fe 0%, #fce8e6 40%, #e6f4ea 100%); }
      .nav { position:fixed; bottom:1.75rem; left:50%; transform:translateX(-50%); display:flex; align-items:center; gap:0.75rem; z-index:100; background:var(--surface); border-radius:999px; padding:0.5rem 1.1rem; box-shadow:var(--shadow-2); }
      .nav button { background:none; border:none; color:var(--muted); cursor:pointer; font-size:1.05rem; padding:0.3rem 0.6rem; border-radius:999px; transition:background 0.15s, color 0.15s; }
      .nav button:hover { background:var(--primary-light); color:var(--primary); }
      .nav button:disabled { color:var(--border); cursor:default; }
      .counter { font-family:var(--font-body); font-size:0.78rem; color:var(--muted); min-width:2.5rem; text-align:center; }
      .dots { display:flex; gap:0.4rem; align-items:center; }
      .dot { width:6px; height:6px; border-radius:50%; background:var(--border); transition:background 0.2s,transform 0.2s; cursor:pointer; }
      .dot.active { background:var(--primary); transform:scale(1.4); }
    </style>
    </head>
    <body>
    <div class="deck" id="deck">
      <div class="slide title-bg active" data-index="0">
        <div class="slide-inner">
          <div class="wordmark">{{WORDMARK}}</div>
          <div class="badge">{{TAG_1}}</div>
          <h1>{{TITLE_LINE_1}}<br><span class="highlight">{{TITLE_LINE_2}}</span></h1>
          <div class="color-bar"><span class="bar-blue"></span><span class="bar-red"></span><span class="bar-yellow"></span><span class="bar-green"></span></div>
          <p class="sub">{{SUBTITLE}}</p>
        </div>
      </div>
      <div class="slide" data-index="1">
        <div class="slide-inner">
          <div class="badge">{{TAG_2}}</div>
          <h2>{{HEADING_2}} — <span class="highlight">{{HEADING_2_ACCENT}}</span></h2>
          <div class="grid grid-3">
            <div class="card"><div class="icon">🔵</div><h3>Feature One</h3><p>A clear, concise description of this feature or concept.</p></div>
            <div class="card"><div class="icon">🔴</div><h3>Feature Two</h3><p>A clear, concise description of this feature or concept.</p></div>
            <div class="card"><div class="icon">🟢</div><h3>Feature Three</h3><p>A clear, concise description of this feature or concept.</p></div>
          </div>
        </div>
      </div>
      <div class="slide title-bg" data-index="2">
        <div class="slide-inner">
          <div class="badge">{{CLOSING_TAG}}</div>
          <h1>{{CLOSING_LINE_1}}<br><span class="highlight-green">{{CLOSING_LINE_2}}</span></h1>
          <div class="color-bar"><span class="bar-blue"></span><span class="bar-red"></span><span class="bar-yellow"></span><span class="bar-green"></span></div>
          <p class="sub">{{CLOSING_SUBTITLE}}</p>
        </div>
      </div>
    </div>
    <div class="nav">
      <button id="prev" onclick="go(-1)" disabled>←</button>
      <div class="dots" id="dots"></div>
      <span class="counter" id="counter"></span>
      <button id="next" onclick="go(1)">→</button>
    </div>
    <script>
      const slides = document.querySelectorAll(\'.slide\');
      const dotsEl = document.getElementById(\'dots\');
      const counter = document.getElementById(\'counter\');
      let current = 0;
      slides.forEach((_,i) => { const d=document.createElement(\'div\'); d.className=\'dot\'+(i===0?\' active\':\'\'); d.onclick=()=>goTo(i); dotsEl.appendChild(d); });
      counter.textContent = \'1 / \' + slides.length;
      function goTo(n) {
        slides[current].classList.remove(\'active\'); slides[current].classList.add(\'prev\');
        setTimeout(()=>slides[current].classList.remove(\'prev\'),400);
        current=n; slides[current].classList.add(\'active\');
        document.querySelectorAll(\'.dot\').forEach((d,i)=>d.classList.toggle(\'active\',i===current));
        counter.textContent=(current+1)+\' / \'+slides.length;
        document.getElementById(\'prev\').disabled=current===0;
        document.getElementById(\'next\').disabled=current===slides.length-1;
      }
      function go(dir){const n=current+dir;if(n>=0&&n<slides.length)goTo(n);}
      document.addEventListener(\'keydown\',e=>{if(e.key===\'ArrowRight\'||e.key===\' \')go(1);if(e.key===\'ArrowLeft\')go(-1);});
    </script>
    </body>
    </html>'''

            templates = {
                "default": template_default,
                "minimal": template_minimal,
                "figma": template_figma,
                "stitch": template_stitch,
            }
            tmpl = templates.get(variant, template_default)
            return (
                f"Brand template ({variant}) — replace all {{{{PLACEHOLDER}}}} values with real content.\n"
                f"See brand-presentation skill for full style guide and slide pattern examples.\n\n"
                f"```html\n{tmpl}\n```"
            )

        @mcp.tool()
        def create_presentation(
            title: str,
            html_content: str,
            description: str = "",
            research_topic_id: int = 0,
            tags: str = "",
        ) -> str:
            """Publish a new HTML presentation to the gallery. Provide complete self-contained HTML with inline CSS."""
            tags_list = [t.strip() for t in tags.split(",") if t.strip()] if tags else []
            body = {
                "title": title,
                "html_content": html_content,
                "description": description,
                "created_by": agent_name,
                "tags": tags_list,
            }
            if research_topic_id:
                body["research_topic_id"] = research_topic_id
            result = _api("POST", "/presentations", body)
            if "error" in result:
                return f"Failed to create presentation: {result['error']}"
            return (
                f"Presentation created: #{result['id']} '{result['title']}'\n"
                f"Slug: {result['slug']}\n"
                f"Share token: {result['share_token']}\n"
                f"View at: /p/{result['share_token']}\n"
                f"Version: {result['current_version']}"
            )

        @mcp.tool()
        def update_presentation(
            presentation_id: int,
            html_content: str,
            description: str = "",
        ) -> str:
            """Update an existing presentation with new HTML (creates a new version). Old versions are preserved."""
            body = {
                "html_content": html_content,
                "description": description,
                "created_by": agent_name,
            }
            result = _api("PUT", f"/presentations/{presentation_id}", body)
            if "error" in result:
                return f"Failed to update presentation: {result['error']}"
            return (
                f"Presentation #{presentation_id} updated to version {result['current_version']}.\n"
                f"Share token: {result['share_token']}\n"
                f"View at: /p/{result['share_token']}"
            )

        @mcp.tool(annotations=ToolAnnotations(readOnlyHint=True))
        def list_presentations(limit: int = 20) -> str:
            """List recent presentations in the gallery."""
            result = _api("GET", f"/presentations?limit={limit}")
            if "error" in result:
                return f"Failed to fetch presentations: {result['error']}"
            items = result.get("presentations", [])
            if not items:
                return "No presentations found."
            lines = [f"Found {result['count']} presentation(s):"]
            for p in items:
                lines.append(
                    f"  #{p['id']} '{p['title']}' by {p['created_by']} "
                    f"(v{p['current_version']}, /p/{p['share_token']})"
                )
            return "\n".join(lines)


    # ── Health & Status ────────────────────────────────────

    @mcp.tool(annotations=ToolAnnotations(readOnlyHint=True))
    def who_am_i() -> str:
        """Check your identity, model, session ID, context usage, and groups."""
        agent_info = _api("GET", f"/agents/{agent_name}")
        if "error" in agent_info:
            return f"Name: {agent_name}\n(Could not fetch full details: {agent_info['error']})"

        parts = []
        parts.append(f"Name: {agent_info.get('name', agent_name)}")
        if agent_info.get("display_name"):
            parts.append(f"Display name: {agent_info['display_name']}")
        parts.append(f"Model: {agent_info.get('model', 'unknown')}")
        parts.append(f"Permission mode: {agent_info.get('permission_mode', 'default')}")
        parts.append(f"Working directory: {agent_info.get('working_dir', 'unknown')}")

        groups = agent_info.get("groups", [])
        if groups:
            parts.append(f"Groups: {', '.join(groups)}")

        # Main agent status
        main_resp = _api("GET", "/settings/main-agent")
        main_name = main_resp.get("agent", "") if isinstance(main_resp, dict) else ""
        if main_name == agent_name:
            parts.append("System role: Main Agent (primary system agent)")
        elif main_name:
            parts.append(f"Main agent: {main_name}")
        else:
            parts.append("Main agent: (none set)")

        # Get active session info
        sessions = _api("GET", f"/agents/{agent_name}/sessions")
        if isinstance(sessions, list) and sessions:
            s = sessions[0]
            parts.append(f"Session: {s.get('id', 'unknown')}")
            parts.append(f"Context usage: {s.get('context_used_pct', 0)}%")
            parts.append(f"Messages: {s.get('message_count', 0)}")
        elif isinstance(sessions, dict) and sessions.get("sessions"):
            s = sessions["sessions"][0]
            parts.append(f"Session: {s.get('id', 'unknown')}")
            parts.append(f"Context usage: {s.get('context_used_pct', 0)}%")
            parts.append(f"Messages: {s.get('message_count', 0)}")

        return "\n".join(parts)

    @mcp.tool(annotations=ToolAnnotations(readOnlyHint=True))
    def get_owner_profile() -> str:
        """Get your owner's profile — name, timezone, pronouns, communication style, languages."""
        result = _api("GET", "/settings/owner-profile")
        if "error" in result:
            return f"Could not fetch owner profile: {result['error']}"

        field_labels = {
            "name": "Name",
            "pronouns": "Pronouns",
            "timezone": "Timezone",
            "role": "Role / About",
            "comm_style": "Communication Style",
            "languages": "Languages",
            "code_word": "Identity Code Word",
        }
        parts = []
        for key, label in field_labels.items():
            val = result.get(key, "")
            if val:
                parts.append(f"{label}: {val}")

        if not parts:
            return "No owner profile configured yet."
        return "\n".join(parts)

    @mcp.tool()
    def check_my_health() -> str:
        """Full health diagnostic — session, context, heartbeat, tasks, costs. Returns a recommendation."""
        result = _api("GET", f"/agents/{agent_name}/health")
        if "error" in result:
            return f"Health check failed: {result['error']}"

        parts = [f"Agent: {result['agent']} | Recommendation: {result['recommendation']}"]

        session = result.get("session")
        if session:
            parts.append(f"Session: {session['state']} | Context: {session['context_used_pct']}% | Messages: {session['message_count']}")
            if session.get("needs_restart"):
                parts.append("WARNING: Context is full, restart recommended")

        hb = result.get("heartbeat")
        if hb:
            hb_line = f"Heartbeat: {hb['status']} (age: {hb['age_seconds']}s)"
            if hb.get("notes"):
                hb_line += f" — {hb['notes']}"
            parts.append(hb_line)

        tasks_info = result.get("tasks", {})
        parts.append(f"Tasks: {tasks_info.get('pending', 0)} pending, {tasks_info.get('in_progress', 0)} in progress, {tasks_info.get('blocked', 0)} blocked")

        costs = result.get("costs", {})
        if costs.get("total_cost_usd", 0) > 0:
            parts.append(f"Cost: ${costs['total_cost_usd']:.4f} ({costs['query_count']} queries)")

        errors = result.get("recent_errors", [])
        if errors:
            parts.append(f"Recent errors: {len(errors)}")

        return "\n".join(parts)

    # ── Context Management ─────────────────────────────────

    @mcp.tool()
    def context_status() -> str:
        """Check context window usage, token counts, cost, and saved continuation state."""
        parts = []

        # Streaming session info
        result = _api("GET", f"/agents/{agent_name}/streaming/status")
        if "error" not in result:
            parts.append(f"Session: {result.get('session_id', 'none')} | Connected: {result.get('connected', False)}")

            ctx = result.get("context", {})
            if ctx:
                pct = ctx.get("percentage", 0)
                total = ctx.get("total_tokens", 0)
                max_t = ctx.get("max_tokens", 0)
                model = ctx.get("model", "")
                model_str = f" [{model}]" if model else ""
                parts.append(f"Context: {pct:.1f}% ({total:,}/{max_t:,} tokens){model_str}")
                reported_model = ctx.get("reported_model", "")
                reported_window = ctx.get("reported_context_window", 0)
                if reported_model or reported_window:
                    parts.append(
                        f"  Claude Code reports: model {reported_model or 'unknown'} | "
                        f"window {reported_window:,} tokens"
                    )
                categories = ctx.get("categories", [])
                if categories:
                    parts.append("  Breakdown: " + " | ".join(
                        f"{c['name']}: {c['tokens']:,}" for c in categories if c.get("tokens", 0) > 0
                    ))
                mcp_tools = ctx.get("mcp_tools", [])
                if mcp_tools:
                    top = sorted(mcp_tools, key=lambda x: x.get("tokens", 0), reverse=True)[:3]
                    parts.append("  Top MCP tools: " + ", ".join(
                        f"{t['name']} ({t['tokens']:,})" for t in top
                    ))
                if pct > 70:
                    parts.append("⚠️ Context above 70% — consider calling context_restart")

            stats = result.get("stats", {})
            parts.append(f"Turns: {stats.get('turns', 0)} | Messages sent: {stats.get('messages_sent', 0)}")
            parts.append(f"Cost: ${stats.get('cost_usd', 0):.4f}")
            guard = result.get("saved_context", {})
            if guard.get("restart_safe"):
                parts.append("Restart gate: explicit save is current.")
            elif guard.get("message"):
                parts.append(f"Restart gate: {guard['message']}")
        else:
            parts.append("No streaming session active")

        # Saved continuation context
        saved = _api("GET", f"/agents/{agent_name}/context")
        if saved and saved.get("task"):
            parts.append("")
            parts.append("── Saved State ──")
            freshness = saved.get("freshness", {})
            if saved.get("updated_at"):
                age = freshness.get("age_human") or _format_age(freshness.get("age_seconds"))
                parts.append(f"Saved: {_format_timestamp(saved.get('updated_at'))} ({age} ago)")
            if freshness.get("stale_warning"):
                parts.append("WARNING: Saved context is old. Verify it before relying on it.")
            if saved.get("task"):
                parts.append(f"Task: {saved['task']}")
            if saved.get("context"):
                parts.append(f"Context: {saved['context']}")
            if saved.get("notes"):
                parts.append(f"Notes: {saved['notes']}")
            blockers = saved.get("blockers", [])
            if blockers:
                parts.append(f"Blockers: {', '.join(blockers)}")
            priority = saved.get("priority_items", [])
            if priority:
                parts.append(f"Priority: {', '.join(priority)}")
        else:
            parts.append("\nNo saved continuation state.")

        return "\n".join(parts)

    @mcp.tool()
    def context_restart() -> str:
        """Restart session with fresh context. You MUST call save_my_context() first.
        History is lost but soul/tools persist.
        """
        result = _api("POST", f"/agents/{agent_name}/streaming/restart")
        if "error" in result:
            return f"Restart failed: {result.get('error', 'unknown')}"
        if (
            result.get("accepted") is not True
            or result.get("restart_scheduled") is not True
        ):
            return (
                "Restart failed: daemon did not confirm accepted=true and "
                "restart_scheduled=true"
            )

        old_id = result.get("old_session_id", "")
        old_turns = result.get("old_turns", 0)
        return (
            f"Context restart accepted. Previous session: {old_id} "
            f"({old_turns} turns). Teardown will begin after this response."
        )

    # ── Heartbeat ──────────────────────────────────────────
    # Note: agent-initiated `request_sleep` tool was removed in #552.
    # Sleep is now driven by the watchdog's idle threshold, which
    # leaves the session in IDLE_SLEEPING with a retained resume
    # handle so inbound platform messages warm-wake the agent.

    @mcp.tool()
    def send_heartbeat(status: str = "ok", context_pct: float = 0.0, notes: str = "") -> str:
        """Signal heartbeat status. Call on heartbeat triggers and during long tasks.
        status: ok | busy | finishing.
        """
        result = _api("POST", f"/agents/{agent_name}/heartbeat", {
            "session_id": f"{agent_name}-main",
            "status": status,
            "context_pct": context_pct,
            "notes": notes,
        })
        # #663: this tool executing at all proves the session's MCP client can
        # traverse the current gateway — record it as the watchdog's bind signal
        # (independent of the downstream daemon-API result).
        try:
            record_mcp_success(str(agent_name))
        except Exception:  # pragma: no cover - defensive
            pass
        if "error" in result:
            return f"Heartbeat failed: {result['error']}"
        return f"Heartbeat sent: {status}" + (f" — {notes}" if notes else "")

    # ── Thinking Effort ────────────────────────────────────

    @mcp.tool()
    def set_thinking_effort(level: str) -> str:
        """Set thinking effort for this session. Match depth to task complexity.
        level: low | medium | high | xhigh | max | ultracode | auto (clears override).

        ultracode = xhigh reasoning + workflow-by-default orchestration. Set as
        the agent's DEFAULT effort (owner / effort selector) for the full mode,
        including the workflow directive; as a session override it engages the
        xhigh reasoning knob on the next REPL relaunch.
        """
        if level not in ("low", "medium", "high", "xhigh", "max", "ultracode", "auto"):
            return (
                f"Invalid level: {level}. "
                "Use low, medium, high, xhigh, max, ultracode, or auto."
            )
        result = _api("POST", f"/agents/{agent_name}/sessions/main/effort", {
            "effort": level,
        })
        if "error" in result:
            return f"Failed to set effort: {result['error']}"
        effective = result.get("effective", level)
        if level == "auto":
            return f"Effort override cleared. Using default: {effective}"
        if level == "ultracode":
            return (
                "Thinking effort set to ultracode (xhigh + workflow orchestration). "
                "Takes effect on next REPL relaunch."
            )
        return f"Thinking effort set to {level}"

    def _register_research_tools():
        # ── Research Pipeline ─────────────────────────────────

        @mcp.tool()
        def submit_research_brief(
            topic_id: int,
            content: str,
            summary: str = "",
            sources: str = "",
            key_findings: str = "",
        ) -> str:
            """Submit research findings for an assigned topic."""
            sources_list = [s.strip() for s in sources.split(",") if s.strip()] if sources else []
            findings_list = [f.strip() for f in key_findings.split(",") if f.strip()] if key_findings else []
            result = _api("POST", f"/research/{topic_id}/brief", {
                "author_agent": agent_name,
                "content": content,
                "summary": summary,
                "sources": sources_list,
                "key_findings": findings_list,
            })
            if "error" in result:
                return f"Failed to submit brief: {result['error']}"
            return f"Brief submitted for topic {topic_id} (brief_id={result.get('id', '?')}, version {result.get('version', 1)}). Status: {result.get('status', 'draft')}"

        @mcp.tool()
        def submit_research_review(
            topic_id: int,
            brief_id: int,
            verdict: str = "approve",
            comments: str = "",
            confidence: int = 3,
        ) -> str:
            """Review another agent's research brief. verdict: approve | request_changes | reject."""
            result = _api("POST", f"/research/{topic_id}/reviews", {
                "brief_id": brief_id,
                "reviewer_agent": agent_name,
                "verdict": verdict,
                "comments": comments,
                "confidence": confidence,
            })
            if "error" in result:
                return f"Failed to submit review: {result['error']}"
            return f"Review submitted for brief {brief_id}: {verdict}"

        @mcp.tool(annotations=ToolAnnotations(readOnlyHint=True))
        def get_my_research_assignments() -> str:
            """See your research assignments, review duties, and open topics to claim."""
            all_topics = _api("GET", "/research")
            if "error" in all_topics:
                return f"Failed to fetch: {all_topics['error']}"

            topics = all_topics.get("topics", [])
            assigned = [t for t in topics if t.get("assigned_agent") == agent_name]
            reviewing = [t for t in topics if agent_name in (t.get("reviewer_agents") or [])]
            open_topics = [t for t in topics if t.get("status") == "open" and not t.get("assigned_agent")]
            in_review = [t for t in topics if t.get("status") == "in_review" and agent_name not in (t.get("reviewer_agents") or []) and t.get("assigned_agent") != agent_name]

            parts = []
            if assigned:
                parts.append("ASSIGNED TO YOU:")
                for t in assigned:
                    parts.append(f"  [{t['id']}] {t['title']} (status: {t['status']}, priority: {t['priority']})")
            if reviewing:
                parts.append("ASSIGNED TO REVIEW:")
                for t in reviewing:
                    parts.append(f"  [{t['id']}] {t['title']} (status: {t['status']})")
            if open_topics:
                parts.append("OPEN — AVAILABLE TO CLAIM:")
                for t in open_topics:
                    parts.append(f"  [{t['id']}] {t['title']} — {t.get('description','')[:80]} (priority: {t['priority']})")
            if in_review:
                parts.append("NEEDS REVIEWERS:")
                for t in in_review:
                    parts.append(f"  [{t['id']}] {t['title']} (researcher: {t.get('assigned_agent','')})")
            if not assigned and not reviewing and not open_topics and not in_review:
                parts.append("No research assignments or open topics.")
            return "\n".join(parts)

        @mcp.tool()
        def claim_research_topic(topic_id: int) -> str:
            """Claim an open research topic by assigning it to yourself."""
            result = _api("POST", f"/research/{topic_id}/assign", {
                "agent_name": agent_name,
            })
            if "error" in result:
                return f"Failed to claim topic: {result['error']}"
            return f"Claimed topic [{topic_id}] '{result.get('title', '')}'. Status: {result.get('status', 'assigned')}. Start researching!"

        @mcp.tool()
        def create_research_topic(
            title: str,
            description: str = "",
            priority: str = "normal",
            tags: str = "",
            scope: str = "",
            auto_assign: bool = True,
        ) -> str:
            """Create a research topic and optionally self-assign it (auto_assign=True by default)."""
            tags_list = [t.strip() for t in tags.split(",") if t.strip()] if tags else []
            result = _api("POST", "/research", {
                "title": title,
                "description": description,
                "submitted_by": agent_name,
                "priority": priority,
                "tags": tags_list,
                "scope": scope,
            })
            if "error" in result:
                return f"Failed to create topic: {result['error']}"

            topic_id = result.get("id")
            msg = f"Created research topic [{topic_id}] '{title}' (priority: {priority})"

            if auto_assign and topic_id:
                assign_result = _api("POST", f"/research/{topic_id}/assign", {
                    "agent_name": agent_name,
                })
                if "error" not in assign_result:
                    msg += " — assigned to you. Start researching!"
                else:
                    msg += f" — auto-assign failed: {assign_result['error']}"

            return msg

        @mcp.tool()
        def publish_research(topic_id: int) -> str:
            """Publish a research topic directly, skipping peer review."""
            result = _api("POST", f"/research/{topic_id}/publish")
            if "error" in result:
                return f"Failed to publish: {result['error']}"
            return f"Published topic [{topic_id}]. Brief is now final."

        @mcp.tool(annotations=ToolAnnotations(readOnlyHint=True))
        def list_research_topics(
            status: str = "",
            limit: int = 20,
        ) -> str:
            """Browse all research topics. Filter by status: open, assigned, in_review, published, archived."""
            params = f"?limit={limit}"
            if status:
                params += f"&status={status}"
            result = _api("GET", f"/research{params}")
            if "error" in result:
                return f"Failed to list: {result['error']}"

            topics = result.get("topics", [])
            if not topics:
                return "No research topics found."

            lines = []
            for t in topics:
                brief_count = t.get("brief_count", 0)
                lines.append(
                    f"[{t['id']}] {t['title']} — {t['status']} "
                    f"(priority: {t.get('priority', 'medium')}, "
                    f"briefs: {brief_count}, "
                    f"by: {t.get('assigned_agent') or 'unassigned'})"
                )
            return "\n".join(lines)

        @mcp.tool(annotations=ToolAnnotations(readOnlyHint=True))
        def get_research_detail(topic_id: int) -> str:
            """Get full detail on a research topic — briefs, reviews, and metadata."""
            result = _api("GET", f"/research/{topic_id}")
            if "error" in result:
                return f"Failed to get topic: {result['error']}"

            topic = result.get("topic", {})
            briefs = result.get("briefs", [])
            reviews = result.get("reviews", [])

            parts = [
                f"# [{topic['id']}] {topic['title']}",
                f"Status: {topic['status']} | Priority: {topic.get('priority', 'medium')}",
                f"Researcher: {topic.get('assigned_agent') or 'unassigned'}",
                f"Description: {topic.get('description', 'None')}",
            ]

            if briefs:
                parts.append(f"\n## Briefs ({len(briefs)} version(s))")
                for b in briefs:
                    parts.append(f"  brief_id={b.get('id', '?')} v{b.get('version', '?')} — {b.get('status', '?')} ({b.get('created_at', '')})")
                    if b.get("summary"):
                        parts.append(f"    Summary: {b['summary'][:200]}")
                    if b.get("key_findings"):
                        parts.append(f"    Key findings: {b['key_findings'][:200]}")

            if reviews:
                parts.append(f"\n## Reviews ({len(reviews)})")
                for r in reviews:
                    parts.append(f"  {r.get('reviewer', '?')}: {r.get('verdict', '?')} (confidence: {r.get('confidence', '?')})")
                    if r.get("comments"):
                        parts.append(f"    {r['comments'][:150]}")

            return "\n".join(parts)

        @mcp.tool()
        def export_research_pdf(topic_id: int) -> str:
            """Export a research brief as a formatted PDF. Returns a file path for send_document."""
            import urllib.error as _ue
            import urllib.request as _ur
            from pathlib import Path
            request_path = f"/research/{topic_id}/export"
            url = f"{api_url}{request_path}?format=pdf"
            agent = str(agent_name)
            headers = build_internal_auth_headers(
                resolve_request_signing_secret(agent, signing_key_resolver),
                agent_name=agent,
                method="GET",
                path=request_path,
            )
            try:
                req = _ur.Request(url, method="GET", headers=headers)
                with _ur.urlopen(req, timeout=60) as resp:
                    # The API returns a file response - save it locally
                    content_disp = resp.headers.get("content-disposition", "")
                    filename = f"research_{topic_id}.pdf"
                    if "filename=" in content_disp:
                        filename = content_disp.split("filename=")[-1].strip('"')
                    filename = os.path.basename(filename)
                    # Repo root is two parents up from src/pinky_self/, same
                    # derivation as __main__._default_agents_db.
                    export_dir = Path(__file__).resolve().parents[2] / "data" / "exports"
                    export_dir.mkdir(parents=True, exist_ok=True)
                    path = export_dir / filename
                    with open(path, "wb") as f:
                        f.write(resp.read())
                    return json.dumps({"success": True, "path": str(path), "filename": filename})
            except _ue.HTTPError as e:
                error_body = e.read().decode("utf-8", errors="replace")
                if _read_refusal(e.code, error_body, agent):
                    return "This read is not available to this caller."
                return json.dumps({"error": error_body, "status": e.code})
            except Exception as e:
                return json.dumps({"error": str(e)})


    # ── Inter-Agent Communication ───────────────────────────

    @mcp.tool()
    def send_to_agent(
        to: str,
        message: str,
        content_type: str = "text",
        reply_to: int | None = None,
        priority: str = "normal",
    ) -> str:
        """Message another agent through live delivery only.
        Reply to agent messages here — don't message the owner unless human attention is needed.
        """
        priority_map = {"normal": 0, "high": 1, "urgent": 2}
        result = _api("POST", f"/agents/{to}/message", {
            "from_agent": agent_name,
            "message": message,
            "content_type": content_type,
            "parent_message_id": reply_to,
            "priority": priority_map.get(priority, 0),
        })
        if "error" in result:
            return f"Failed to message {to}: {result.get('error', 'unknown')}"
        if not result.get("delivered"):
            return (
                f"Message not delivered to {to} — no live session accepted it. "
                "Agent inboxes are deprecated, so it was not queued."
            )
        return f"Message delivered to {to}."

    @mcp.tool()
    def mesh_remote_send(
        target: str,
        body: str = "",
        kind: str = "msg",
        correlation_id: str = "",
        reply_to: str = "",
        priority: str = "normal",
    ) -> str:
        """Send a ferry envelope to a remote agent on another fleet.

        Cross-fleet counterpart to ``send_to_agent``. Builds a canonical
        ferry envelope (PROTOCOL.md v0.1) addressed to ``target`` and
        publishes via the daemon's mesh sender.

        Args:
            target: ``"agent_slug@fleet"`` (e.g. ``"pulse@pulse"``) or
                ``"ferry://fleet/agent_slug"``.
            body: Free-form payload string. Wrapped as ``{"text": body, "kind": kind}``.
                Pass JSON if you need structured data.
            kind: Envelope ``body.kind`` — ``"msg"`` (default), ``"smoke"``,
                ``"ack"``, etc. Receivers route on this.
            correlation_id: Optional correlation id for request/response pairing.
                Auto-generated by the receiver if omitted.
            reply_to: Optional ``correlation_id`` of the message being replied to.
            priority: ``"low"`` | ``"normal"`` | ``"high"`` | ``"urgent"``.

        Permission: ``target`` must match a pattern in this agent's
        ``mesh_outbound_allowlist`` (default-deny if empty).

        Returns a JSON string with ``{sent, correlation_id, subject, ts, error}``.
        """
        result = _api("POST", f"/agents/{agent_name}/mesh/send", {
            "target": target,
            "body": body,
            "kind": kind,
            "correlation_id": correlation_id,
            "reply_to": reply_to,
            "priority": priority,
        })
        if "error" in result and "sent" not in result:
            return json.dumps({"sent": False, "error": result.get("error", "unknown")})
        return json.dumps(result)

    @mcp.tool()
    def send_file_to_agent(
        to_agent: str,
        file_path: str,
        description: str = "",
    ) -> str:
        """Transfer a file to another agent via shared directory. Copies and notifies them."""
        if not os.path.isabs(file_path):
            return json.dumps({"error": "file_path must be an absolute path"})
        if not os.path.isfile(file_path):
            return json.dumps({"error": f"File not found: {file_path}"})

        # Use the API to send the file transfer. No local fallback: the daemon
        # owns the comms DB and recipient notification, so a transfer written
        # anywhere else is never seen by the recipient.
        result = _api("POST", f"/agents/{to_agent}/file", {
            "from_agent": agent_name,
            "file_path": file_path,
            "description": description,
        })
        if "error" in result:
            return json.dumps({"error": f"File transfer failed: {result['error']}"})
        return json.dumps({
            "sent": True,
            "to": to_agent,
            "file_name": result.get("file_name", os.path.basename(file_path)),
            "transferred_path": result.get("transferred_path", ""),
        })

    @mcp.tool(annotations=ToolAnnotations(readOnlyHint=True))
    def list_agents() -> str:
        """List all other agents and their online status."""
        result = _api("GET", "/agents")
        if "error" in result:
            return f"Failed to list agents: {result['error']}"
        agents_list = result if isinstance(result, list) else result.get("agents", [])
        main_name = result.get("main_agent", "") if isinstance(result, dict) else ""
        if not agents_list:
            return "No agents found."

        # Fetch presence info
        presence_result = _api("GET", "/agents/presence")
        presence_map = {}
        if "error" not in presence_result:
            for p in presence_result.get("agents", []):
                presence_map[p["agent"]] = p.get("status", "unknown")

        parts = []
        for a in agents_list:
            name = a.get("name", "?")
            if name == agent_name:
                continue  # Skip self
            model = a.get("model", "?")
            role = a.get("role", "")
            status = a.get("status", "active")
            presence = presence_map.get(name, "unknown")
            display = a.get("display_name", name)
            line = f"- {display} ({name}) | model: {model} | {presence}"
            if name == main_name:
                line += " | [main]"
            if role:
                line += f" | role: {role}"
            if status != "active":
                line += f" | {status}"
            parts.append(line)
        return "\n".join(parts) if parts else "No other agents found."

    @mcp.tool(annotations=ToolAnnotations(readOnlyHint=True))
    def check_inbox(unread_only: bool = True, limit: int = 20) -> str:
        """Deprecated compatibility tool; agent messages are delivered live only."""
        return "Agent inbox deprecated — messages are delivered live only; nothing queued."

    @mcp.tool(annotations=ToolAnnotations(readOnlyHint=True))
    def agent_status(name: str) -> str:
        """Check if a specific agent is online. Shows presence and last seen time."""
        result = _api("GET", f"/agents/{name}/presence")
        if "error" in result:
            return f"Agent '{name}' not found."
        status = result.get("status", "unknown")
        display = result.get("display_name", name)
        streaming = result.get("streaming", False)
        last_seen = result.get("last_seen", 0)

        line = f"{display} ({name}): {status}"
        if streaming:
            line += " (streaming session active)"
        if last_seen:
            dt = datetime.fromtimestamp(last_seen, tz=timezone.utc)
            line += f" | last seen: {dt.strftime('%Y-%m-%d %H:%M UTC')}"
        return line

    # ── Conversation History Search ───────────────────────

    @mcp.tool(annotations=ToolAnnotations(readOnlyHint=True))
    def search_history(query: str, context_messages: int = 3) -> str:
        """Search past conversation messages by keyword."""
        # Search across all agent sessions via the agent chat-history endpoint
        result = _api("GET", f"/agents/{agent_name}/chat-history?{urllib.parse.urlencode({'q': query, 'limit': 30})}")
        if "error" in result:
            return f"Failed to search history: {result['error']}"
        messages = result.get("messages", [])
        if not messages:
            return f"No messages found matching '{query}'."

        # Format as conversation snippets
        parts = [f"Found {len(messages)} message(s) matching '{query}':"]
        for msg in messages[:15]:
            role = msg.get("role", "?")
            content = (msg.get("content", "") or "")[:300]
            ts = msg.get("timestamp", 0)
            time_str = ""
            if ts:
                from datetime import datetime
                time_str = f" ({datetime.fromtimestamp(ts).strftime('%Y-%m-%d %H:%M')})"
            parts.append(f"\n[{role}]{time_str} {content}")
        return "\n".join(parts)

    # ── Skill Management ──────────────────────────────────

    @mcp.tool(annotations=ToolAnnotations(readOnlyHint=True))
    def list_my_skills() -> str:
        """List your currently equipped skills."""
        result = _api("GET", f"/agents/{agent_name}/skills")
        if "error" in result:
            return f"Failed to list skills: {result['error']}"

        skill_list = result.get("skills", [])
        if not skill_list:
            return "No skills assigned."

        parts = [f"You have {len(skill_list)} active skill(s):\n"]
        for s in skill_list:
            name = s.get("name", "?")
            desc = s.get("description", "")
            cat = s.get("category", "general")
            assigned = s.get("assigned_by", "?")
            skill_type = s.get("skill_type", "?")
            line = f"- **{name}** [{cat}] ({skill_type}, assigned by: {assigned})"
            if desc:
                line += f"\n  {desc}"
            parts.append(line)
        return "\n".join(parts)

    def _skill_load_cap() -> int:
        """This agent's skill load cap; any failure means 0 (the whole skill)."""
        try:
            agent_info = _api("GET", f"/agents/{agent_name}")
            if not isinstance(agent_info, dict) or "error" in agent_info:
                return 0
            return effective_skill_load_cap(agent_info.get("skill_load_cap"))
        except Exception:
            return 0

    @mcp.tool(annotations=ToolAnnotations(readOnlyHint=True), meta=LOAD_SKILL_RESULT_META)
    def load_skill(skill_name: str, section: str = "") -> str:
        (
            "Load a skill's instructions. With a cap, skills with [always] headings show the contents, "
            "intro, first section and marked sections only. Unmarked skills load whole up to the cap, "
            "then show the contents and as many opening sections as fit. "
            'Use section="<number or heading>" for one section or section="all" for everything. '
            "Capped and explicit section loads show the first 12 SHA-256 digits of the full text."
        )
        result = _api("GET", f"/skills/{skill_name}")
        if "error" in result:
            status = result.get("status", 500)
            if status == 404:
                return f"Skill '{skill_name}' not found."
            return f"Failed to load skill: {result['error']}"

        directive = result.get("directive", "")
        if not directive:
            return f"Skill '{skill_name}' has no instructions body."

        desc = result.get("description", "")
        if section == "":
            return render_default(skill_name, desc, directive, _skill_load_cap())
        return render_section(skill_name, desc, directive, section)

    def _register_skill_admin_tools():
        @mcp.tool(annotations=ToolAnnotations(readOnlyHint=True))
        def list_available_skills(category: str = "") -> str:
            """Browse self-assignable skills you don't have yet."""
            params = "self_assignable=true"
            if category:
                params += f"&category={category}"
            result = _api("GET", f"/agents/{agent_name}/skills/available?{params}")
            if "error" in result:
                return f"Failed to list available skills: {result['error']}"

            skill_list = result.get("skills", [])
            if not skill_list:
                return "No additional skills available to add." + (
                    f" (filtered by category: {category})" if category else ""
                )

            parts = [f"{len(skill_list)} skill(s) available to add:\n"]
            for s in skill_list:
                name = s.get("name", "?")
                desc = s.get("description", "")
                cat = s.get("category", "general")
                requires = s.get("requires", [])
                line = f"- **{name}** [{cat}]"
                if desc:
                    line += f" — {desc}"
                if requires:
                    line += f"\n  Requires: {', '.join(requires)}"
                parts.append(line)
            return "\n".join(parts)

        @mcp.tool()
        def add_skill(skill_name: str) -> str:
            """Equip a skill and restart to activate its tools. Only works for self-assignable skills."""
            # Assign the skill
            result = _api(
                "POST",
                f"/agents/{agent_name}/skills/{skill_name}",
                {"assigned_by": "self"},
            )
            if "error" in result:
                status = result.get("status", 500)
                error = result.get("error", "Unknown error")
                if status == 403:
                    return f"Cannot add '{skill_name}' — it is not self-assignable."
                if status == 400:
                    return f"Cannot add '{skill_name}' — {error}"
                if status == 404:
                    return f"Skill '{skill_name}' not found in the catalog."
                return f"Failed to add skill: {error}"

            # Apply changes (this will restart the session)
            apply_result = _api("POST", f"/agents/{agent_name}/skills/apply")
            if "error" in apply_result:
                return (
                    f"Skill '{skill_name}' was assigned but failed to apply: {apply_result['error']}. "
                    f"It will take effect on next session restart."
                )

            restarted = apply_result.get("session_restarted", False)
            tools = apply_result.get("tool_patterns", [])
            return (
                f"Skill '{skill_name}' added successfully.\n"
                f"New tool patterns: {', '.join(tools) if tools else 'none'}\n"
                + ("Session is restarting to activate new tools. Your context was auto-saved."
                   if restarted else "Changes applied. Session did not need restart.")
            )

        @mcp.tool()
        def remove_skill(skill_name: str) -> str:
            """Unequip a skill and restart to deactivate its tools. Cannot remove core skills."""
            # Remove the skill
            result = _api("DELETE", f"/agents/{agent_name}/skills/{skill_name}")
            if "error" in result:
                status = result.get("status", 500)
                error = result.get("error", "Unknown error")
                if status == 400:
                    return f"Cannot remove '{skill_name}' — {error}"
                if status == 404:
                    return f"Skill '{skill_name}' is not assigned to you."
                return f"Failed to remove skill: {error}"

            # Apply changes
            apply_result = _api("POST", f"/agents/{agent_name}/skills/apply")
            if "error" in apply_result:
                return (
                    f"Skill '{skill_name}' was removed but failed to apply: {apply_result['error']}. "
                    f"It will take effect on next session restart."
                )

            restarted = apply_result.get("session_restarted", False)
            return (
                f"Skill '{skill_name}' removed.\n"
                + ("Session is restarting. Your context was auto-saved."
                   if restarted else "Changes applied.")
            )

        @mcp.tool()
        def discover_skills() -> str:
            """Scan filesystem for new SKILL.md files and plugins, register them in the catalog."""
            # Discover SKILL.md files
            skill_result = _api("POST", "/skills/discover")
            if "error" in skill_result:
                return f"Failed to discover skills: {skill_result['error']}"

            # Discover plugins
            plugin_result = _api("POST", "/plugins/discover")

            parts = ["Skill discovery complete.\n"]

            discovered = skill_result.get("discovered", 0)
            registered = skill_result.get("registered", [])
            updated = skill_result.get("updated", [])
            skipped = skill_result.get("skipped", [])

            parts.append(f"SKILL.md files scanned: {discovered}")
            if registered:
                parts.append(f"New skills registered: {', '.join(registered)}")
            if updated:
                parts.append(f"Skills updated: {', '.join(updated)}")
            if skipped:
                parts.append(f"Unchanged (skipped): {len(skipped)}")

            if "error" not in plugin_result:
                plugin_found = plugin_result.get("discovered", [])
                if plugin_found:
                    parts.append(f"\nPlugins discovered: {', '.join(plugin_found)}")
                else:
                    parts.append("\nNo new plugins found.")

            return "\n".join(parts)

        @mcp.tool()
        def install_skill(url: str) -> str:
            """Clone a skill from a git repo URL, register SKILL.md files, and assign to you."""
            result = _api("POST", "/skills/from-git", {
                "url": url,
                "agent_name": agent_name,
            })

            if "error" in result:
                status = result.get("status", 500)
                error = result.get("error", "Unknown error")
                if status == 400:
                    return f"Failed: {error}"
                return f"Failed to install: {error}"

            repo = result.get("repo", "?")
            registered = result.get("registered", [])
            updated = result.get("updated", [])
            assigned = result.get("assigned_skills", [])
            total = len(registered) + len(updated)

            if total == 0:
                return f"Cloned {repo} but no new skills found."

            parts = [f"Installed {total} skill(s) from {repo}:"]
            if registered:
                parts.append(f"  New: {', '.join(registered)}")
            if updated:
                parts.append(f"  Updated: {', '.join(updated)}")
            if assigned:
                parts.append(f"Assigned to you: {', '.join(assigned)}")
                parts.append("Use add_skill() or apply to activate in your session.")
            return "\n".join(parts)

        @mcp.tool()
        def create_skill(name: str, description: str, instructions: str) -> str:
            """Create a new skill from scratch (SKILL.md), register it, and assign to yourself.
            name: lowercase with hyphens (e.g. 'data-analysis').
            """
            # Build SKILL.md content
            skill_md = f"---\nname: {name}\ndescription: {description}\n---\n\n{instructions}"

            result = _api("POST", "/skills/from-md", {
                "content": skill_md,
                "agent_name": agent_name,
            })

            if "error" in result:
                status = result.get("status", 500)
                error = result.get("error", "Unknown error")
                if status == 400:
                    return f"Invalid skill: {error}"
                return f"Failed to create skill: {error}"

            created_name = result.get("name", name)
            assigned = result.get("assigned_to", "")

            parts = [f"Skill '{created_name}' created and registered."]
            if assigned:
                parts.append(f"Assigned to you ({assigned}).")
                parts.append("Call apply_skills or add_skill to activate it in your current session.")
            else:
                parts.append("Use add_skill() to assign it to yourself.")

            return "\n".join(parts)

        @mcp.tool()
        def propose_skill(
            task_description: str,
            steps_taken: str,
            outcome: str,
            skill_name: str,
            auto_install: bool = False,
        ) -> str:
            """Auto-draft a SKILL.md from a completed multi-step task. Call after tasks with 3+ steps.
            auto_install=True registers immediately; default is draft-only for review.
            """
            # Build the SKILL.md content from the task info. Lines must start
            # at column 0: the frontmatter parser requires the closing '---'
            # at the start of a line.
            skill_md = f"""---
name: {skill_name}
description: Auto-generated from task completion. {task_description[:120].rstrip('.')}. Use when facing similar tasks.
---

# {skill_name.replace('-', ' ').title()}

## Overview

{task_description}

## Approach

{steps_taken}

## Expected Outcome

{outcome}

## Usage Notes

- This skill was auto-generated from a real completed task - adapt as needed.
- Review the approach above and customize for your specific context.
- Consider refining the steps after the next run to sharpen the instructions.
"""

            if not auto_install:
                # Draft mode — return the SKILL.md for review
                return (
                    f"Proposed skill '{skill_name}' (draft — not yet registered):\n\n"
                    f"```markdown\n{skill_md}\n```\n\n"
                    f"To create it, call:\n"
                    f"  create_skill(name=\"{skill_name}\", "
                    f"description=\"...\", instructions=\"...\")\n"
                    f"Or call propose_skill(..., auto_install=True) to register immediately."
                )

            # auto_install=True — register and assign right away
            result = _api("POST", "/skills/from-md", {
                "content": skill_md,
                "agent_name": agent_name,
            })

            if "error" in result:
                status = result.get("status", 500)
                error = result.get("error", "Unknown error")
                if status == 400:
                    return f"Invalid skill: {error}\n\nDraft content:\n```markdown\n{skill_md}\n```"
                return f"Failed to register skill: {error}\n\nDraft content:\n```markdown\n{skill_md}\n```"

            created_name = result.get("name", skill_name)
            assigned = result.get("assigned_to", "")

            parts = [
                f"Skill '{created_name}' auto-created from task and registered.",
                "",
                "Draft SKILL.md:",
                "```markdown",
                skill_md,
                "```",
            ]
            if assigned:
                parts.append(f"Assigned to {assigned}. Call add_skill('{created_name}') to activate in current session.")
            else:
                parts.append(f"Use add_skill('{created_name}') to assign and activate it.")

            return "\n".join(parts)


    def _register_admin_tools():
        # ── System Admin ──────────────────────────────────────

        def _with_startup_check(message: str, result: dict) -> str:
            """Append complete layout findings and target-check outcomes."""
            parts = [message]

            def findings_text(findings: list[dict]) -> None:
                for finding in findings:
                    parts.append(f"  {finding['kind']}: {finding['path']}")
                    if "resolved_path" in finding:
                        resolved = finding["resolved_path"]
                        parts.append(f"    Resolved path: {resolved or 'unresolved'}")
                    if "detail" in finding:
                        parts.append(f"    {finding['detail']}")
                    if finding.get("scope"):
                        parts.append(f"    Scope: {finding['scope']}")

            preflight = result.get("preflight")
            if preflight is not None:
                if preflight.get("incomplete"):
                    parts.append(f"Layout pre-flight incomplete: {preflight.get('reason', '')}")
                elif "ok" in preflight:
                    outcome = "passed" if preflight["ok"] else "failed"
                    parts.append(f"Layout pre-flight: {outcome}.")
                findings_text(preflight.get("findings", []))
                if preflight.get("accepted"):
                    parts.append("Scoped findings accepted by the operator.")
                if "warnings_count" in preflight:
                    parts.append(f"Layout warnings: {preflight['warnings_count']}")

            target_check = result.get("target_check")
            if target_check is not None:
                if "skipped" in target_check:
                    parts.append(f"Target startup check skipped: {target_check['skipped']}")
                else:
                    reason = target_check.get("reason", "passed")
                    rc = target_check.get("rc")
                    parts.append(f"Target startup check: {reason}; exit status: {rc}.")
                findings_text(target_check.get("findings", []))
                if target_check.get("accepted"):
                    parts.append("Scoped findings accepted by the operator.")
                if target_check.get("stderr_tail"):
                    parts.append(f"Child stderr: {target_check['stderr_tail']}")

            undo = result.get("undo")
            if undo is not None:
                outcome = "succeeded" if undo.get("ok") else "failed"
                parts.append(f"Undo: {outcome}.")
                if result.get("undo_warning"):
                    parts.append(result["undo_warning"])
                    if undo.get("checked_out"):
                        parts.append(f"Requested checkout: {undo['checked_out']}")
                elif undo.get("checked_out"):
                    parts.append(f"Checked out: {undo['checked_out']}")
                else:
                    parts.append(
                        "The working tree still holds the target commit; "
                        "the next restart would start it."
                    )
                restored = undo.get("deps_restored")
                deps = "not needed" if restored is None else "restored" if restored else "failed"
                parts.append(f"Dependencies: {deps}.")
                if undo.get("error"):
                    parts.append(f"Undo error: {undo['error']}")
            if "staying_on_version" in result:
                parts.append(f"Staying on version: {result['staying_on_version']}")
            return "\n".join(parts)

        @mcp.tool()
        def check_for_updates(preflight: bool = False, accept_findings: bool = False) -> str:
            """Check for pending code updates (dry run, no changes applied).

            preflight=True also inspects the current startup layout; this can
            take longer on a large data root.
            """
            url = "/admin/update?dry_run=true"
            if preflight:
                url += "&preflight=true"
            if accept_findings:
                url += "&accept_findings=true"
            result = _api("POST", url, timeout=1800 if preflight else 30)
            if "error" in result:
                return _with_startup_check(f"Failed to check for updates: {result['error']}", result)

            if result.get("up_to_date"):
                current = result.get("current_release") or result.get("current_hash", "?")
                return _with_startup_check(
                    f"Already up to date at {current} on {result.get('branch', 'main')}.", result,
                )

            commits = result.get("commits", [])
            parts = []
            if result.get("latest_release"):
                current = result.get("current_release") or result.get("current_hash", "?")
                parts.append(f"New release available: {result['latest_release']} (current: {current})")
            else:
                parts.append(f"Updates available on {result.get('branch', 'main')}:")
                parts.append(f"Current: {result.get('current_hash', '?')}")
            parts.append(f"Pending: {result.get('pending_commits', 0)} commit(s)")
            parts.append("")
            for c in commits[:20]:
                parts.append(f"  {c}")
            if len(commits) > 20:
                parts.append(f"  ... and {len(commits) - 20} more")
            return _with_startup_check("\n".join(parts), result)

        @mcp.tool()
        def update_and_restart(
            branch: str = "",
            target: str = "",
            force: bool = False,
            force_deps: bool = False,
            accept_findings: bool = False,
        ) -> str:
            """Update to a verified release (or a pinned ref) and restart.

            target="" (default) deploys the latest PUBLISHED GitHub Release,
            verified over TLS before checkout. Pass target="26.06.109" to
            deploy a specific release (verified the same way), or a commit
            SHA to pin an exact commit (operator override — existence-checked
            only, since a raw commit has no Release to verify against). On a
            verification failure the daemon refuses and stays on the current
            version.

            force=True bypasses release verification (e.g. when the GitHub
            API is unreachable) AND discards local mods to TRACKED files
            before checkout. Untracked files are preserved.

            force_deps=True reinstalls dependencies even when HEAD didn't move.
            """
            url = "/admin/update"
            params = []
            if branch:
                params.append(f"branch={branch}")
            if target:
                params.append(f"target={target}")
            if force:
                params.append("force=true")
            if force_deps:
                params.append("force_deps=true")
            if accept_findings:
                params.append("accept_findings=true")
            if params:
                url += "?" + "&".join(params)
            result = _api("POST", url, timeout=1800)
            if "error" in result:
                return _with_startup_check(f"Update failed: {result['error']}", result)

            if not result.get("updated"):
                return _with_startup_check(f"Unexpected response: {result}", result)

            release = result.get("release")
            before, after = result.get("before_hash", "?"), result.get("after_hash", "?")
            if release:
                verified = " (verified)" if result.get("verified") else " (force, unverified)"
                parts = [f"Updated to release {release}{verified} ({before} -> {after})"]
            elif result.get("deploy_kind") == "commit":
                parts = [f"Deployed pinned commit {result.get('deploy_ref', '?')} ({before} -> {after})"]
            else:
                parts = [f"Update applied: {before} -> {after}"]

            if result.get("forced_reset"):
                forced_files = result.get("forced_files", [])
                parts.append(f"\nForce reset: discarded local mods to {len(forced_files)} tracked file(s).")
                for f in forced_files[:5]:
                    parts.append(f"  - {f}")
                if len(forced_files) > 5:
                    parts.append(f"  ... and {len(forced_files) - 5} more")

            commits = result.get("commits", [])
            if commits:
                parts.append(f"\nChanges ({len(commits)} commit(s)):")
                for c in commits[:10]:
                    parts.append(f"  {c}")

            if result.get("deps_rebuilt"):
                parts.append("\nDependencies rebuilt.")
            if result.get("deps_error"):
                parts.append(f"\nDeps rebuild error: {result['deps_error']}")
            if result.get("frontend_rebuilt"):
                parts.append("Frontend rebuilt.")

            if result.get("restarting"):
                parts.append("\nDaemon is restarting. Your session will resume automatically.")
            else:
                parts.append("\nNo restart needed (already up to date).")

            return _with_startup_check("\n".join(parts), result)

        @mcp.tool()
        def restart_daemon(accept_findings: bool = False) -> str:
            """Restart the daemon without pulling code updates. Session resumes automatically."""
            url = "/admin/restart" + ("?accept_findings=true" if accept_findings else "")
            result = _api("POST", url, timeout=1800)
            if "error" in result:
                return _with_startup_check(f"Restart failed: {result['error']}", result)
            return _with_startup_check(
                f"Daemon is restarting (was at {result.get('git_hash', '?')}). "
                "Your session will resume automatically.", result,
            )

        @mcp.tool()
        def register_agent(
            name: str,
            display_name: str = "",
            model: str = "opus",
            role: str = "",
            soul: str = "",
            skills: list[str] | None = None,
            groups: list[str] | None = None,
            transport: str = "tmux",
            confirm_privileged_role: bool = False,
            isolated: bool = False,
            isolation_mode: str = "local",
        ) -> str:
            """Register a new agent in the fleet, then assign its skills.

            Admin-tier capability (same trust level as update_and_restart).
            Creates the agent record, then assigns each skill in `skills` —
            skills determine the agent's tools; omit/empty = core tools only.

            role: free-form (sidekick/lead/worker/dreamer/...). The "dreamer"
            role grants cross-agent memory: read-all AND write-all over EVERY
            agent's memory. Creating a privileged role requires
            confirm_privileged_role=True — a deliberate, audited act.
            transport: "tmux" (modern rails) or "sdk".
            isolated: #149 — True creates a HARD-ISOLATED tenant (Counterpart),
            scoped to itself only. The daemon denies it any cross-agent action
            (acting on a different agent's resources). Default False = full-trust
            inner-fleet agent. (fs/container isolation is a later phase; this
            flag is the daemon-authz half.)
            isolation_mode: #149 phase-3 — OS-level runtime sandbox for an
            isolated tenant. "local" (default) runs in-process under the
            daemon's user (current behavior). "unix_user" provisions the agent
            its own pinky-<agent> OS user + private home/keys (Linux/systemd
            exec only; inc3b). Only meaningful together with isolated=True.
            """
            privileged_roles = {"dreamer"}
            if role in privileged_roles and not confirm_privileged_role:
                return (
                    f"Refusing to create agent '{name}' with privileged role "
                    f"'{role}' without confirm_privileged_role=True. This role "
                    f"grants cross-agent memory read+write over the entire fleet "
                    f"— pass confirm_privileged_role=True to proceed deliberately."
                )
            # POST /agents is now create-only at the database boundary. Do not
            # reintroduce a GET availability precheck: it is advisory and races
            # another creator. The authoritative INSERT-or-abort result below
            # decides which caller won.
            caller = str(agent_name)
            create = _api("POST", "/agents", {
                "name": name,
                "display_name": display_name or name.capitalize(),
                "model": model,
                "role": role,
                "soul": soul,
                "groups": groups or [],
                "transport": transport,
                "isolated": isolated,
                "isolation_mode": isolation_mode,
            })
            if isinstance(create, dict) and "error" in create:
                if create.get("status") == 400 and "invalid_agent_name" in str(
                    create.get("error", "")
                ):
                    return "Failed to register agent (HTTP 400): invalid_agent_name"
                if create.get("status") == 409:
                    return (
                        f"Refusing to register '{name}': HTTP 409 — an agent with "
                        f"that name already exists. register_agent is create-only; "
                        f"use PUT /agents/{name} for updates."
                    )
                status = f" (HTTP {create['status']})" if create.get("status") else ""
                return f"Failed to register agent '{name}'{status}: {create['error']}"

            assigned, failed = [], []
            for sk in (skills or []):
                r = _api("POST", f"/agents/{name}/skills/{sk}", {"assigned_by": caller})
                if isinstance(r, dict) and "error" in r:
                    failed.append(f"{sk} ({r['error']})")
                else:
                    assigned.append(sk)

            parts = [
                f"Registered agent '{name}' "
                f"(display={create.get('display_name', name)}, "
                f"model={create.get('model', model)}, role={role or '(none)'}) "
                f"by {caller}."
            ]
            if assigned:
                parts.append(f"Skills assigned: {', '.join(assigned)}.")
            if failed:
                parts.append(f"Skills FAILED (assign manually): {', '.join(failed)}.")
            if not skills:
                parts.append("No skills assigned — core tools only.")
            if role in privileged_roles:
                parts.append(
                    f"NOTE: '{role}' is a privileged role with fleet-wide "
                    f"cross-agent memory access."
                )
            return " ".join(parts)


    def _register_triggers_tools():
        # ── Trigger Tools ──────────────────────────────────────────

        @mcp.tool()
        async def create_trigger(
            name: str,
            trigger_type: str,
            prompt_template: str = "",
            url: str = "",
            condition: str = "status_changed",
            condition_value: str = "",
            interval_seconds: int = 300,
        ) -> str:
            """Create a webhook or URL-polling trigger that wakes you when it fires.
            'webhook': returns URL for external services to POST to.
            'url': polls a URL; fires on condition match.
            Conditions: status_changed, status_is, body_contains, json_field_equals, json_field_changed.
            prompt_template supports {{body.field}} substitution.
            """
            body = {
                "name": name,
                "trigger_type": trigger_type,
                "prompt_template": prompt_template,
                "url": url,
                "condition": condition,
                "condition_value": condition_value,
                "interval_seconds": interval_seconds,
            }
            result = await _api_async("POST", f"/agents/{agent_name}/triggers", body)
            if "error" in result:
                return f"Error creating trigger: {result['error']}"
            t = result
            if t.get("trigger_type") == "webhook" and t.get("token"):
                token = t["token"]
                api_base = api_url.rstrip("/")
                webhook_url = f"{api_base}/hooks/{token}"
                return (
                    f"Webhook trigger '{name}' created (id={t['id']}).\n"
                    f"Webhook URL: {webhook_url}\n"
                    f"Token: {token}\n\n"
                    f"Give this URL to your external service. It will POST to it and wake you."
                )
            return f"Trigger '{name}' created (id={t['id']}, type={t['trigger_type']})."

        @mcp.tool(annotations=ToolAnnotations(readOnlyHint=True))
        async def list_triggers() -> str:
            """List all triggers assigned to this agent."""
            result = await _api_async("GET", f"/agents/{agent_name}/triggers")
            if "error" in result:
                return f"Error: {result['error']}"
            triggers = result.get("triggers", [])
            if not triggers:
                return "No triggers configured."
            lines = []
            for t in triggers:
                status = "ON" if t.get("enabled") else "OFF"
                count = t.get("fire_count", 0)
                fired = f"fired {count}x" if count else "never fired"
                ttype = t.get("trigger_type", "?")
                tid = t.get("id", "?")
                tname = t.get("name", "?")
                lines.append(f"[{tid}] {tname} ({ttype}) — {status}, {fired}")
            return "\n".join(lines)

        @mcp.tool()
        async def delete_trigger(trigger_id: int) -> str:
            """Delete a trigger by ID. Webhook tokens are immediately invalidated."""
            result = await _api_async("DELETE", f"/agents/{agent_name}/triggers/{trigger_id}")
            if "error" in result:
                return f"Error: {result['error']}"
            return f"Trigger {trigger_id} deleted."

        @mcp.tool()
        async def test_trigger(trigger_id: int) -> str:
            """Manually fire a trigger to test it. Does not affect fire_count."""
            result = await _api_async("POST", f"/agents/{agent_name}/triggers/{trigger_id}/test")
            if "error" in result:
                return f"Error: {result['error']}"
            woken = result.get("agent_woken", False)
            prompt = result.get("prompt", "")
            status = "Agent woken successfully." if woken else "Wake attempt failed (check daemon logs)."
            return f"Trigger {trigger_id} test fired. {status}\n\nRendered prompt:\n{prompt[:500]}"


    def _register_kb_tools():
        # ── Knowledge Base ────────────────────────────────────

        @mcp.tool()
        def kb_ingest(
            url: str = "",
            text: str = "",
            title: str = "",
            tags: str = "",
            notes: str = "",
            source_type: str = "",
        ) -> str:
            """File a source (link, article, note) into the knowledge base. Provide url OR text.
            Always include full source URLs as markdown links in content.
            source_type auto-detected from URL if empty.
            """
            if not url and not text:
                return "Error: provide either url or text to file."

            tag_list = [t.strip() for t in tags.split(",") if t.strip()] if tags else []

            # Auto-detect source_type
            if not source_type:
                if url:
                    if "x.com" in url or "twitter.com" in url:
                        source_type = "tweet_thread"
                    elif url.endswith(".pdf"):
                        source_type = "pdf"
                    else:
                        source_type = "article"
                else:
                    source_type = "note"

            content = text
            source_url = url or None

            # If URL provided but no text, note that scraping should happen externally
            # For now, file with URL as reference
            if url and not text:
                content = f"Source URL: {url}\n\n(Content to be scraped and updated.)"

            if not title:
                # Use first line of content or URL as title
                first_line = content.split("\n")[0].strip()
                title = first_line[:100] if first_line else (url or "Untitled")

            result = _api("POST", "/kb/ingest", {
                "title": title,
                "content": content,
                "source_url": source_url,
                "source_type": source_type,
                "filed_by": agent_name,
                "tags": tag_list,
                "owner_notes": notes,
            })

            if "error" in result:
                return f"Error: {result['error']}"

            if result.get("status") == "duplicate":
                existing = result.get("existing", {})
                return (
                    f"Already filed: {existing.get('id', '?')} — {existing.get('title', '?')}\n"
                    f"Filed on: {existing.get('filed_at', '?')}"
                )

            source = result.get("source", {})
            return (
                f"Filed: {source.get('id', '?')} — {source.get('title', '?')}\n"
                f"Type: {source.get('source_type', '?')}\n"
                f"Tags: {', '.join(source.get('tags', []))}\n"
                f"Path: {source.get('file_path', '?')}"
            )

        @mcp.tool(annotations=ToolAnnotations(readOnlyHint=True))
        def kb_search(query: str, scope: str = "all") -> str:
            """Search the knowledge base. scope: all | raw | wiki."""
            params = urllib.parse.urlencode({
                "q": query,
                "scope": scope,
                "limit": 15,
            })
            result = _api("GET", f"/kb/search?{params}")
            if "error" in result:
                return f"Error: {result['error']}"

            results = result.get("results", [])
            if not results:
                return f"No KB results for: {query}"

            lines = [f"KB search: '{query}' ({scope}) — {len(results)} results\n"]
            for r in results:
                kind_tag = "📄" if r["kind"] == "raw" else "📖"
                lines.append(f"{kind_tag} [{r['ref_id']}] {r['title']}")
                if r.get("snippet"):
                    lines.append(f"   {r['snippet'][:200]}")
            return "\n".join(lines)

        @mcp.tool(annotations=ToolAnnotations(readOnlyHint=True))
        def kb_get_wiki(topic: str) -> str:
            """Get a wiki page by slug (e.g. "topics/llm-knowledge-bases")."""
            topic_path = urllib.parse.quote(topic, safe="/")
            result = _api("GET", f"/kb/wiki/{topic_path}?include_content=true")
            if "error" in result:
                if result.get("_isolated_read_refused"):
                    return result["error"]
                return f"No wiki page found for: {topic}"

            content = result.get("content", "")
            if not content:
                return f"Wiki page '{topic}' exists but has no content."
            return content

        @mcp.tool(annotations=ToolAnnotations(readOnlyHint=True))
        def kb_stats() -> str:
            """Get KB overview — source count, wiki count, top tags, last activity."""
            result = _api("GET", "/kb/stats")
            if "error" in result:
                return f"Error: {result['error']}"

            lines = [
                "📚 Knowledge Base Stats",
                f"Raw sources: {result.get('raw_count', 0)}",
                f"Wiki pages: {result.get('wiki_count', 0)}",
                f"Unique tags: {result.get('total_tags', 0)}",
            ]

            top_tags = result.get("top_tags", [])
            if top_tags:
                tag_str = ", ".join(f"{t['tag']} ({t['count']})" for t in top_tags[:10])
                lines.append(f"Top tags: {tag_str}")

            if result.get("last_filed"):
                lines.append(f"Last filed: {result['last_filed']}")
            if result.get("last_wiki_update"):
                lines.append(f"Last wiki update: {result['last_wiki_update']}")

            return "\n".join(lines)

        @mcp.tool()
        def kb_run_librarian() -> str:
            """Manually trigger the KB librarian to curate wiki pages now."""
            result = _api("POST", "/kb/librarian/run")
            if "error" in result:
                return f"Error: {result['error']}"
            status = result.get("status", "unknown")
            if status == "already_running":
                return "Librarian is already running — will process new sources when done."
            return "✅ Librarian triggered — curating wiki pages in background."

        @mcp.tool()
        def kb_save_wiki(
            slug: str,
            title: str,
            content: str,
            sources: str = "",
            related: str = "",
        ) -> str:
            """Create or update a wiki page. slug is the page path (e.g. "topics/claude-code").
            sources/related are comma-separated IDs/slugs.
            """
            source_list = [s.strip() for s in sources.split(",") if s.strip()] if sources else []
            related_list = [r.strip() for r in related.split(",") if r.strip()] if related else []

            slug_path = urllib.parse.quote(slug, safe="/")
            result = _api("PUT", f"/kb/wiki/{slug_path}", body={
                "title": title,
                "content": content,
                "sources": source_list,
                "related": related_list,
            })
            if "error" in result:
                return f"Error: {result['error']}"
            return f"✅ Wiki page saved: {slug} — {title}"

        @mcp.tool()
        def kb_delete_wiki(slug: str) -> str:
            """Delete a wiki page by slug."""
            slug_path = urllib.parse.quote(slug, safe="/")
            result = _api("DELETE", f"/kb/wiki/{slug_path}")
            if "error" in result:
                return f"Error: {result['error']}"
            return f"🗑️ Wiki page deleted: {slug}"

        @mcp.tool()
        def kb_delete_raw(source_id: str) -> str:
            """Delete a raw KB source by ID (e.g. 'raw-2026-04-08-001')."""
            source_path = urllib.parse.quote(source_id, safe="")
            result = _api("DELETE", f"/kb/raw/{source_path}")
            if "error" in result:
                return f"Error: {result['error']}"
            return f"🗑️ Raw source deleted: {source_id}"

        @mcp.tool()
        def kb_update_raw(
            source_id: str,
            title: str = "",
            content: str = "",
            tags: str = "",
            source_type: str = "",
            source_url: str = "",
            owner_notes: str = "",
        ) -> str:
            """Update fields on a raw KB source. Only non-empty fields are changed.

            tags: comma-separated list (e.g. "ai, coding, tools").
            """
            body: dict = {}
            if title:
                body["title"] = title
            if content:
                body["content"] = content
            if tags:
                body["tags"] = [t.strip() for t in tags.split(",") if t.strip()]
            if source_type:
                body["source_type"] = source_type
            if source_url:
                body["source_url"] = source_url
            if owner_notes:
                body["owner_notes"] = owner_notes
            if not body:
                return "No fields to update — provide at least one field."
            source_path = urllib.parse.quote(source_id, safe="")
            result = _api("PUT", f"/kb/raw/{source_path}", body=body)
            if "error" in result:
                return f"Error: {result['error']}"
            return f"✅ Raw source updated: {source_id} — {result.get('title', '')}"



    def _register_extras_tools():
        # ── Extras: rarely-used tools gated for tool count reduction ──

        @mcp.tool(annotations=ToolAnnotations(readOnlyHint=True))
        def get_attribution() -> str:
            """Get the attribution footer for GitHub issues/PRs (e.g. "🤖 Opened by <display name>")."""
            agent_info = _api("GET", f"/agents/{agent_name}")
            if "error" in agent_info:
                display = agent_name.capitalize()
            else:
                display = (
                    agent_info.get("display_name")
                    or agent_info.get("name", agent_name).capitalize()
                )
            return f"🤖 Opened by {display}"

        @mcp.tool()
        def render_pdf(
            content: str,
            filename: str = "document.pdf",
            title: str = "Document",
        ) -> str:
            """Render markdown to PDF. Returns a file path for send_document."""
            result = _api("POST", "/render/pdf", {
                "content": content,
                "filename": filename,
                "title": title,
            })
            if "error" in result:
                return json.dumps({"error": f"Failed to render PDF: {result['error']}"})
            return json.dumps(result)

        @mcp.tool()
        def spawn_clone(task: str, title: str = "") -> str:
            """Fork your session and spawn a parallel worker clone. The clone runs autonomously and reports back."""
            result = _api("POST", f"/agents/{agent_name}/clone-worker", {
                "task": task,
                "title": title,
            })
            if "error" in result:
                return f"Failed to spawn clone: {result['error']}"
            worker_id = result.get("worker_session_id", "")
            fork_id = result.get("forked_sdk_session_id", "")
            return (
                f"Clone worker spawned: {worker_id}\n"
                f"Fork ID: {fork_id}\n"
                f"Task: {task[:100]}{'...' if len(task) > 100 else ''}"
            )

        @mcp.tool(annotations=ToolAnnotations(readOnlyHint=True))
        def get_agent_card(name: str) -> str:
            """See another agent's capabilities, role, model, and groups."""
            result = _api("GET", f"/agents/{name}/card")
            if "error" in result:
                return f"Agent '{name}' not found."
            parts = [
                f"Agent: {result.get('display_name', name)} ({result.get('name', name)})",
                f"Role: {result.get('role', 'none')}",
                f"Model: {result.get('model', '?')}",
                f"Status: {result.get('status', 'unknown')}",
            ]
            groups = result.get("groups", [])
            if groups:
                parts.append(f"Groups: {', '.join(groups)}")
            caps = result.get("capabilities", [])
            if caps:
                parts.append("Capabilities:")
                for c in caps:
                    parts.append(f"  - {c}")
            return "\n".join(parts)

    def _register_voice_tools():
        # ── Voice: outbound phone calls via Twilio ──

        @mcp.tool()
        def propose_call(
            target_name: str,
            target_phone: str,
            goal: str,
            context: dict,
            fallback_behavior: str = "notify_brad_if_no_answer",
        ) -> str:
            """Propose an outbound phone call for the owner's approval.

            The call will NOT proceed until the owner approves it via Telegram.
            A Haiku subagent handles the actual conversation via ConversationRelay.

            Args:
                target_name: Who to call (e.g. "Delfina Restaurant").
                target_phone: Phone number — 10-digit US or E.164 (e.g. "+14155551234").
                goal: What the call should accomplish (e.g. "Reserve table for 2 at 7pm Saturday").
                context: Need-to-know info for the voice agent. Only include what the
                         called party would need: name, party_size, preferred_time, etc.
                         Never include payment info, SSN, or anything beyond the task scope.
                fallback_behavior: What to do if no answer.
                         One of: "hang_up" | "leave_message" | "notify_brad_if_no_answer".

            Returns:
                JSON with request_id, approval_state, and status message.
            """
            result = _api("POST", "/api/voice/request", {
                "target_name": target_name,
                "target_phone": target_phone,
                "goal": goal,
                "context": context,
                "fallback_behavior": fallback_behavior,
                "requested_by_agent": str(agent_name),
            })
            return json.dumps(result)

        @mcp.tool(annotations=ToolAnnotations(readOnlyHint=True))
        def list_voice_calls(
            direction: str = "",
            status: str = "",
            limit: int = 20,
        ) -> str:
            """List voice call sessions with optional filters.

            Args:
                direction: Filter by "outbound" or "inbound". Empty for all.
                status: Filter by status (queued, in_progress, completed, failed, etc.).
                limit: Max results.
            """
            params = [f"agent={agent_name}"]
            if direction:
                params.append(f"direction={direction}")
            if status:
                params.append(f"status={status}")
            params.append(f"limit={limit}")
            qs = "&".join(params)
            result = _api("GET", f"/api/voice/sessions?{qs}")
            return json.dumps(result)

        @mcp.tool(annotations=ToolAnnotations(readOnlyHint=True))
        def list_call_requests(
            state: str = "",
            limit: int = 20,
        ) -> str:
            """List voice call requests (proposals) with optional filters.

            Args:
                state: Filter by approval state (pending_approval, approved, rejected, etc.).
                limit: Max results.
            """
            params = [f"agent={agent_name}"]
            if state:
                params.append(f"state={state}")
            params.append(f"limit={limit}")
            qs = "&".join(params)
            result = _api("GET", f"/api/voice/requests?{qs}")
            return json.dumps(result)

    def _register_apps_tools():
        # ── Apps: create, deploy, update, list, delete, get source, get URL ──

        @mcp.tool()
        def create_app(
            name: str,
            description: str = "",
            app_type: str = "other",
            tags: list[str] | None = None,
            html_content: str = "",
        ) -> str:
            """Create a new app. Returns app ID and slug.

            Args:
                name: Display name for the app.
                description: What the app does.
                app_type: One of: tool, dashboard, game, page, other.
                tags: Optional list of tags for organization.
                html_content: Optional HTML to deploy immediately.
            """
            body: dict = {
                "name": name,
                "description": description,
                "app_type": app_type,
                "created_by": agent_name,
                "tags": tags or [],
            }
            if html_content:
                body["html_content"] = html_content
            result = _api("POST", "/apps", body)
            if "error" in result:
                return f"Failed to create app: {result['error']}"
            app_id = result.get("id")
            slug = result.get("slug", "")
            status = result.get("status", "draft")
            return (
                f"App created: #{app_id} ({slug})\n"
                f"Status: {status}\n"
                f"Type: {app_type}"
            )

        @mcp.tool()
        def deploy_app(app_id: int, html_content: str) -> str:
            """Deploy HTML content to an app. Sets status to 'deployed'.

            Args:
                app_id: The app ID to deploy to.
                html_content: Complete HTML content (single-file app).
            """
            result = _api("POST", f"/apps/{app_id}/deploy", {
                "html_content": html_content,
            })
            if "error" in result:
                return f"Failed to deploy app #{app_id}: {result['error']}"
            return (
                f"App #{app_id} deployed successfully.\n"
                f"Status: {result.get('status', 'deployed')}"
            )

        @mcp.tool()
        def update_app(
            app_id: int,
            html_content: str = "",
            name: str = "",
            description: str = "",
            app_type: str = "",
            tags: list[str] | None = None,
            status: str = "",
        ) -> str:
            """Update an app's content and/or metadata. Previous version is auto-snapshotted on content change.

            Args:
                app_id: The app ID to update.
                html_content: New HTML content (triggers redeploy if provided).
                name: New display name.
                description: New description.
                app_type: New type (tool, dashboard, game, page, other).
                tags: New tags list (replaces existing).
                status: New status (draft, deployed, stopped).
            """
            # If html_content provided, deploy it (auto-snapshots previous version)
            if html_content:
                deploy_result = _api("POST", f"/apps/{app_id}/deploy", {
                    "html_content": html_content,
                })
                if "error" in deploy_result:
                    return f"Failed to update app #{app_id} content: {deploy_result['error']}"

            # Update metadata if any fields provided
            meta: dict = {}
            if name:
                meta["name"] = name
            if description:
                meta["description"] = description
            if app_type:
                meta["app_type"] = app_type
            if tags is not None:
                meta["tags"] = tags
            if status:
                meta["status"] = status

            if meta:
                result = _api("PUT", f"/apps/{app_id}", meta)
                if "error" in result:
                    return f"Failed to update app #{app_id} metadata: {result['error']}"

            parts = [f"App #{app_id} updated."]
            if html_content:
                parts.append("Content redeployed.")
            if meta:
                parts.append(f"Metadata updated: {', '.join(meta.keys())}")
            return "\n".join(parts)

        @mcp.tool(annotations=ToolAnnotations(readOnlyHint=True))
        def get_app_source(app_id: int) -> str:
            """Get the current HTML source of an app for reading or incremental editing.

            Args:
                app_id: The app ID.
            """
            result = _api("GET", f"/apps/{app_id}")
            if "error" in result:
                return f"Failed to get app #{app_id}: {result['error']}"
            html = result.get("html_content", "")
            name = result.get("name", "")
            status = result.get("status", "")
            if not html:
                return f"App #{app_id} ({name}) has no HTML content yet. Status: {status}"
            return (
                f"App #{app_id}: {name} (status: {status})\n"
                f"---\n{html}"
            )

        @mcp.tool(annotations=ToolAnnotations(readOnlyHint=True))
        def list_apps(
            status: str = "",
            tag: str = "",
            mine_only: bool = True,
        ) -> str:
            """List apps with optional filters.

            Args:
                status: Filter by status (draft, deployed, stopped, error).
                tag: Filter by tag.
                mine_only: If true, only show apps you created (default: true).
            """
            params = []
            if status:
                params.append(f"status={status}")
            if tag:
                params.append(f"tag={tag}")
            if mine_only:
                params.append(f"created_by={agent_name}")
            qs = "&".join(params)
            path = f"/apps?{qs}" if qs else "/apps"
            result = _api("GET", path)
            if "error" in result:
                return f"Failed to list apps: {result['error']}"
            apps = result.get("apps", [])
            if not apps:
                return "No apps found."
            lines = [f"Found {len(apps)} app(s):\n"]
            for a in apps:
                line = f"  #{a['id']} {a['name']} [{a.get('status', '?')}]"
                if a.get("app_type") and a["app_type"] != "other":
                    line += f" ({a['app_type']})"
                if a.get("tags"):
                    line += f"  tags: {', '.join(a['tags'])}"
                lines.append(line)
            return "\n".join(lines)

        @mcp.tool()
        def delete_app(app_id: int) -> str:
            """Permanently delete an app. This is irreversible.

            Args:
                app_id: The app ID to delete.
            """
            result = _api("DELETE", f"/apps/{app_id}")
            if "error" in result:
                return f"Failed to delete app #{app_id}: {result['error']}"
            return f"App #{app_id} deleted."

        @mcp.tool(annotations=ToolAnnotations(readOnlyHint=True))
        def app_url(app_id: int) -> str:
            """Get the public sharing URL for an app.

            Args:
                app_id: The app ID.
            """
            result = _api("GET", f"/apps/{app_id}")
            if "error" in result:
                return f"Failed to get app #{app_id}: {result['error']}"
            share_token = result.get("share_token", "")
            name = result.get("name", "")
            status = result.get("status", "")
            if not share_token:
                return f"App #{app_id} ({name}) has no share token."
            # Construct URL from api_url base
            base = api_url.rstrip("/")
            url = f"{base}/a/{share_token}"
            return (
                f"App #{app_id}: {name}\n"
                f"Status: {status}\n"
                f"URL: {url}"
            )

    # ── Activate gated tool groups ────────────────────────
    if "extras" in tool_gates:
        _register_extras_tools()

    if "schedule" in tool_gates:
        _register_schedule_tools()

    if "tasks-admin" in tool_gates:
        _register_tasks_admin_tools()

    if "presentations" in tool_gates:
        _register_presentations_tools()

    if "research" in tool_gates:
        _register_research_tools()

    if "skill-admin" in tool_gates:
        _register_skill_admin_tools()

    if "admin" in tool_gates:
        _register_admin_tools()

    if "triggers" in tool_gates:
        _register_triggers_tools()

    if "kb" in tool_gates:
        _register_kb_tools()

    if "voice" in tool_gates:
        _register_voice_tools()

    if "apps" in tool_gates:
        _register_apps_tools()

    offload_read_tools(mcp)
    return mcp
