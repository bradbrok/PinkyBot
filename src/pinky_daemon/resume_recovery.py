"""Positive startup evidence and a single recovery budget per logical operation."""

from __future__ import annotations

import os
import re
import time
import uuid
from collections import OrderedDict
from dataclasses import dataclass, field
from typing import Literal

EXPECTED_SDK_VERSION = "0.2.202"


def enabled() -> bool:
    return os.environ.get("PINKY_RESUME_FAILSAFE", "0") == "1"


def is_uuid(value: str) -> bool:
    try:
        return str(uuid.UUID(value)) == value.lower()
    except (ValueError, AttributeError, TypeError):
        return False


@dataclass(frozen=True)
class ResumeEvidence:
    backend: Literal["claude_sdk", "codex_app_server"]
    phase: Literal["initialize", "thread/resume"]
    reason: Literal["missing_conversation", "missing_rollout"]
    generation: int
    execution: Literal["not_started", "possible"] = "not_started"


@dataclass
class RecoveryOperation:
    deadline: float = field(default_factory=lambda: time.monotonic() + 600)
    operation_id: str = field(default_factory=lambda: uuid.uuid4().hex)
    fresh_used: bool = False
    cleanup_failed: bool = False
    generation: int = 0

    def claim(self, evidence: ResumeEvidence | None) -> bool:
        # Claim synchronously, before cleanup/persistence/spawn can yield.
        if (not enabled() or evidence is None or self.fresh_used
                or evidence.execution != "not_started"
                or evidence.generation != self.generation or time.monotonic() >= self.deadline):
            return False
        self.fresh_used = True
        self.generation += 1
        return True

    def event(self, kind: str, evidence: ResumeEvidence, agent: str, label: str) -> dict:
        return {"type": kind, "agent": agent, "label": label,
                "backend": evidence.backend, "phase": evidence.phase,
                "reason": evidence.reason, "operation_id": self.operation_id}


def sdk_rejection(error: BaseException, requested_id: str, generation: int) -> ResumeEvidence | None:
    from claude_agent_sdk._errors import ResultError

    # Bundled CLI 2.1.355 rejects an unknown ID during initialize, before any query.
    # Clearing a saved handle requires both the exact rendering and the result frame.
    if not is_uuid(requested_id) or not isinstance(error, ResultError):
        return None
    message = f"No conversation found with session ID: {requested_id}"
    data = error.data
    turns = data.get("num_turns")
    if (
        error.exit_code == 1
        and error.stderr is None
        and str(error) == f"Claude Code returned an error result: {message} (exit code: 1)"
        and data.get("type") == "result"
        and data.get("subtype") == "error_during_execution"
        and data.get("is_error") is True
        and data.get("startup_failure_reason") == "resume_target_not_found"
        and data.get("session_id") == requested_id
        and data.get("errors") == [message]
        and type(turns) is int and turns == 0
        and data.get("api_error_status") is None
        and data.get("terminal_reason") is None
        and data.get("stop_reason") is None
        and data.get("result") is None
    ):
        return ResumeEvidence("claude_sdk", "initialize", "missing_conversation", generation)
    return None


def appserver_rejection(error: BaseException, requested_id: str,
                        generation: int) -> ResumeEvidence | None:
    from pinky_daemon.codex_app_server import CodexAppServerError

    # rust-v0.154.0 thread_processor.rs:5819. Other -32600 errors are not evidence.
    if (is_uuid(requested_id) and isinstance(error, CodexAppServerError)
            and error.code == -32600 and error.data is None
            and str(error) == f"no rollout found for thread id {requested_id}"):
        return ResumeEvidence("codex_app_server", "thread/resume", "missing_rollout", generation)
    return None


def sdk_contract() -> tuple[str, bool]:
    """Characterize metadata and exception rendering without launching a CLI."""
    from importlib.metadata import PackageNotFoundError, version

    from claude_agent_sdk._errors import ProcessError

    try:
        installed = version("claude-agent-sdk")
    except PackageNotFoundError:
        installed = "unknown"
    display = installed if len(installed) <= 64 and re.fullmatch(r"\d+\.\d+\.\d+(?:[a-z0-9.+-]{0,20})?", installed) else "unknown"
    compatible = (
        installed == EXPECTED_SDK_VERSION
        and str(ProcessError("canary", exit_code=1)) == "canary (exit code: 1)"
    )
    return display, compatible


_sdk_drift_events: OrderedDict = OrderedDict()


def report_sdk_drift(log, version: str, reason: str) -> None:
    """Bound both event size and repeated emission, including cache retention."""
    import json

    key = (log, version, reason)
    now = time.monotonic()
    if now - _sdk_drift_events.get(key, float("-inf")) < 300:
        return
    _sdk_drift_events[key] = now
    _sdk_drift_events.move_to_end(key)
    while len(_sdk_drift_events) > 64:
        _sdk_drift_events.popitem(last=False)
    log(json.dumps({"type": "resume_signature_contract_drift",
                    "sdk_version": version, "reason": reason}))


def sanitized_diagnostic(value: str) -> str:
    """Sanitize a bounded raw prefix, including incomplete credential values."""
    value = re.sub(
        r"\x1b\][^\x07\x1b]*(?:\x07|\x1b\\|$)"
        r"|\x1b\[[0-?]*[ -/]*[@-~]|\x1b[()][0-2A-Z]|\x1b[78=>DEHMNc]",
        "", value[:4096],
    ).replace("\x1b", "")
    # Quoted fields can contain spaces, escaped quotes, or end at the input
    # cap. Consume an unfinished value too; never retain its raw prefix.
    value = re.sub(
        r'''(?i)(["']?(?:api[_-]?key|token|password|secret)["']?\s*[:=]\s*)'''
        r'''(?:"(?:\\.|[^"\\])*(?:"|\\?$)|'(?:\\.|[^'\\])*(?:'|\\?$)|\S+)''',
        r'\1"[redacted]"', value,
    )
    # Malformed authorization values may contain spaces. Withhold the rest
    # of their line rather than guessing where credential bytes end.
    value = re.sub(r"(?i)((?:basic|bearer)\s+)[^\r\n]+",
                   r"\1[redacted]", value)
    value = re.sub(r"(?i)\b(https?://)[^\s/?#]*@", r"\1[redacted]@", value)
    # At EOF/cap an authority may end before its @. Withhold ambiguous
    # user:password fragments even when the password could look like a port.
    value = re.sub(
        r"(?i)\b(https?://)([^\s/?#:@]+):([^\s/?#@]+)(?=$|\s)",
        lambda m: m[1] + "[redacted]", value,
    )
    value = re.sub(r"\bsk(?:-|_(?:live|test)_)[A-Za-z0-9_-]+", "[redacted]", value)
    value = re.sub(r"\beyJ[A-Za-z0-9_-]*(?:\.[A-Za-z0-9_-]*){0,2}", "[redacted]", value)
    return " ".join(value.split())[:1024]


async def drain_diagnostic(stream) -> str:
    retained = bytearray()
    while chunk := await stream.read(4096):
        retained.extend(chunk[:max(0, 4096 - len(retained))])
    return sanitized_diagnostic(retained.decode(errors="replace"))
