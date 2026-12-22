"""Daily checks for agents that use a dedicated, local Claude login."""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import pwd
import shlex
import subprocess
import threading
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pinky_daemon.auth_alerts import resolve_operator_chat
from pinky_daemon.provisioning import local_config_dir

PROBE_TIMEOUT = 30
WARNING_HOUR = 9
_SETTING = "claude_login_expiry"
_log = logging.getLogger(__name__)


def _login_scope(agent) -> str:
    # A re-created agent or a moved workspace can refer to a different login.
    identity = f"{agent.created_at}:{agent.working_dir}"
    return hashlib.sha256(os.fsencode(identity)).hexdigest()


def _instant(value) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        dt = datetime.fromisoformat(value)
        return dt.astimezone(UTC) if dt.tzinfo else None
    except (ValueError, OverflowError):
        return None


@dataclass(frozen=True)
class _LoginStatus:
    """A successful check can confirm that there is no expiry."""

    expires_at: datetime | None


class LoginExpiryMonitor:
    """One serial worker. Health reads use only the last sanitized observation."""

    def __init__(
        self, agents, send, *, allowed=lambda agent: True, clock=lambda: datetime.now(UTC),
    ):
        self.agents = agents
        self.send = send
        self.allowed = allowed
        self.clock = clock
        self._lock = asyncio.Lock()
        self._draining: threading.Thread | None = None

    def _directory(self, agent) -> str | None:
        if not (agent and agent.enabled and agent.dedicated_config_dir):
            return None
        if agent.status == "retired" or agent.isolation_mode not in ("", "local"):
            return None
        if agent.runtime not in ("", "claude_sdk") or agent.provider_url or agent.provider_key:
            return None
        wd = (agent.working_dir or "").strip()
        if Path(wd).is_absolute() and self.allowed(agent):
            return local_config_dir(wd)
        return None

    def _probe(self, directory: str) -> _LoginStatus | None:
        """Return None on failure so a transient error cannot erase a known date."""
        # Allow only the environment needed to locate the CLI and local account.
        env = {k: os.environ[k] for k in ("PATH", "HOME", "TMPDIR", "LANG") if k in os.environ}
        env["CLAUDE_CONFIG_DIR"] = directory
        try:
            # The macOS Keychain lookup needs USER even when the daemon lacks it.
            env["USER"] = os.environ.get("USER") or pwd.getpwuid(os.getuid()).pw_name
            proc = subprocess.Popen(
                ["claude", "auth", "status", "--json"],
                env=env, stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            )
            try:
                data, _ = proc.communicate(timeout=PROBE_TIMEOUT)
            except subprocess.TimeoutExpired:
                # A refresh can still be saving the login. Never escalate to SIGKILL.
                proc.terminate()
                try:
                    proc.communicate(timeout=1)
                except subprocess.TimeoutExpired:
                    self._draining = threading.Thread(target=proc.communicate, daemon=True)
                    self._draining.start()
                return None
            obj = json.loads(data)
            if not isinstance(obj, dict) or not isinstance(obj.get("loggedIn"), bool):
                return None
            # A logged-out CLI can still return a definitive status with exit code 1.
            if not obj["loggedIn"]:
                return _LoginStatus(None)
            if proc.returncode:
                return None
            method = obj.get("authMethod")
            expiry = obj.get("loginExpiresAt")
            if method is None and expiry is None:
                return _LoginStatus(None)
            if not isinstance(method, str) or not method.strip():
                return None
            if method != "claude.ai" or expiry is None:
                return _LoginStatus(None)
            end = _instant(expiry)
            return _LoginStatus(end) if end else None
        except (KeyError, OSError, ValueError, RecursionError):
            # Decoder and process errors may include private output.
            pass
        return None

    def _state(self, agent) -> dict:
        try:
            state = json.loads(self.agents.get_agent_setting(agent.name, _SETTING, "{}"))
        except ValueError:
            return {}
        if isinstance(state, dict) and state.get("scope") == _login_scope(agent):
            return state
        return {}

    def expires_at(self, agent) -> str | None:
        try:
            if not self._directory(agent):
                return None
            end = _instant(self._state(agent).get("expires_at"))
            return end.isoformat() if end else None
        except Exception:
            # Optional login metadata must not break the health endpoint.
            return None

    async def run(self):
        while True:
            try:
                await self.check()
            except Exception:
                _log.warning("Could not schedule dedicated login checks")
            # Revisit cached deadlines and failed deliveries without starting another CLI.
            await asyncio.sleep(900)

    async def check(self):
        async with self._lock:
            agents = [a for a in self.agents.list(enabled_only=True) if a.dedicated_config_dir]
            if not agents:
                return
            profile = await asyncio.to_thread(self.agents.get_owner_profile)
            try:
                zone = ZoneInfo(profile["timezone"])
            except (ValueError, ZoneInfoNotFoundError):
                zone = UTC
            for agent in agents:
                try:
                    await self._check_agent(self.agents.get(agent.name), zone)
                except Exception:
                    _log.warning("Dedicated login check unavailable for %s", agent.name)

    async def _check_agent(self, agent, zone):
        directory = self._directory(agent)
        if not directory:
            return
        state = self._state(agent)
        today = self.clock().astimezone(zone).date().isoformat()
        if state.get("checked_on") != today:
            if self._draining and self._draining.is_alive():
                return
            status = await asyncio.to_thread(self._probe, directory)
            current = self.agents.get(agent.name)
            if self._directory(current) != directory or current.created_at != agent.created_at:
                return
            state.update(scope=_login_scope(agent), checked_on=today)
            if status is not None:
                state["expires_at"] = status.expires_at.isoformat() if status.expires_at else None
            self.agents.set_agent_setting(agent.name, _SETTING, json.dumps(state))

        end = _instant(state.get("expires_at"))
        now = self.clock()
        if not end or end - now > timedelta(days=7):
            return
        expired = end <= now
        local_now = now.astimezone(zone)
        if not expired and local_now.hour < WARNING_HOUR:
            return
        key = "ended_at" if expired else "warned_on"
        marker = end.isoformat() if expired else local_now.date().isoformat()
        if state.get(key) == marker:
            return
        chat, platform = resolve_operator_chat(
            get_setting=self.agents.get_setting,
            list_all_approved_users=self.agents.list_all_approved_users,
        )
        if not chat:
            return
        when = end.astimezone(zone).strftime("%Y-%m-%d %H:%M %Z")
        verb = "expired" if expired else "expires"
        message = (
            f"Claude login for {agent.name} {verb} on {when}.\n"
            "Run this on the host, then restart the agent.\n"
            f"CLAUDE_CONFIG_DIR={shlex.quote(directory)} claude auth login"
        )
        result = await self.send(agent.name, platform, chat, message)
        if result.get("sent") is True:
            state[key] = marker
            self.agents.set_agent_setting(agent.name, _SETTING, json.dumps(state))
