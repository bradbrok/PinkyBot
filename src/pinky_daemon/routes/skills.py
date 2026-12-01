"""Skill catalog, plugin discovery, and session-scoped skill routes.

Extracted from api.py. The 7 `/agents/{name}/skills/*` endpoints are
NOT in this file — they call `_disconnect_streaming_sessions` and
`_start_streaming_session` which are deep closures in `create_api()`,
and pulling them across module boundaries would balloon scope. They
live in api.py until the agents domain is also extracted.
"""

from __future__ import annotations

import os
import shutil
import tempfile
from pathlib import Path, PurePosixPath
from typing import Any, Callable

from fastapi import APIRouter, HTTPException, Request

from pinky_daemon.api_models import (
    CreateSkillFromMdRequest,
    DiscoverSkillsRequest,
    InstallSkillFromGitRequest,
    RefreshDelegateRequest,
    RegisterSkillRequest,
    SessionSkillRequest,
    UpdateSkillRequest,
)
from pinky_daemon.auth import derive_skill_assignment_actor
from pinky_daemon.isolated_policy import can_read_skill, isolated_read_caller
from pinky_daemon.skill_loader import (
    _CONSECUTIVE_HYPHENS,
    _NAME_RE,
    discover_all_skills,
    parse_skill_md,
    register_discovered_skills,
)
from pinky_daemon.skill_store import skill_text_hash
from pinky_daemon.skill_tool_policy import ToolPatternValidationError, validate_tool_patterns

router = APIRouter(tags=["skills"])


# ── Shared dependency state ───────────────────────────────────────────────────

_skills: Any = None
_plugins: Any = None
_agents: Any = None
_manager: Any = None
_pinky_root: Path | None = None
_log: Callable[[str], None] | None = None
_on_text_changed: Callable[[list[tuple[str, str, str]]], None] | None = None
_rewrite_mcp: Callable[[str], None] | None = None


def set_dependencies(
    *,
    skills,
    plugins,
    agents,
    manager,
    pinky_root: Path,
    log: Callable[[str], None],
    on_text_changed: Callable[[list[tuple[str, str, str]]], None] | None = None,
    rewrite_mcp: Callable[[str], None] | None = None,
) -> None:
    """Wire shared instances and helpers for the skills router."""
    global _skills, _plugins, _agents, _manager, _pinky_root, _log, _on_text_changed
    global _rewrite_mcp
    _skills = skills
    _plugins = plugins
    _agents = agents
    _manager = manager
    _pinky_root = pinky_root
    _log = log
    _on_text_changed = on_text_changed
    _rewrite_mcp = rewrite_mcp


def _materialized_mcp_recipients(name: str) -> list[str]:
    """Capture direct and shared recipients before changing the catalog row."""
    skill = _skills.get(name)
    if skill is None or not skill.mcp_server_config:
        return []
    candidates = set(_skills.assigned_agents(name))
    if skill.shared:
        candidates.update(agent.name for agent in _agents.list())
    return sorted(
        agent for agent in candidates
        if name in _skills.materialize_for_agent(agent)["mcp_servers"]
    )


def _rewrite_mcp_recipients(agents: list[str]) -> None:
    if _rewrite_mcp is None:
        return
    for agent in agents:
        try:
            _rewrite_mcp(agent)
        except Exception as exc:
            if _log:
                _log(f"skills: MCP rewrite for {agent} failed: {type(exc).__name__}")


def _text_change(before, after) -> tuple[str, str, str] | None:
    """``(name, old directive, new directive)`` when the text hash moved, else ``None``."""
    if before is None or after is None:
        return None
    if skill_text_hash(before.description, before.directive) == skill_text_hash(
        after.description, after.directive
    ):
        return None
    return (after.name, before.directive, after.directive)


def _notify_text_changed(changes) -> None:
    """Tell the owners of the changed skills, once per request.

    ``changes`` holds ``_text_change`` results; ``None`` entries (no-op
    refreshes) are dropped and an empty list notifies nobody. The hook must
    never fail the request itself.
    """
    changes = [c for c in changes if c]
    if _on_text_changed is None or not changes:
        return
    try:
        _on_text_changed(changes)
    except Exception as exc:  # noqa: BLE001
        if _log:
            names = ", ".join(c[0] for c in changes)
            _log(f"skills: text change notice for {names} failed: {type(exc).__name__}: {exc}")


def _reject_if_core(name: str, action: str) -> None:
    """Block destructive *global* skill ops on core skills.

    The four core skills (file-access, pinky-memory, pinky-messaging,
    pinky-self) are shared+core and underpin every agent — globally
    disabling or deleting one would strip foundational tooling
    (self-management/recovery, memory, messaging, file access) fleet-wide.
    Mirrors the per-agent DELETE/disable guards in api.py.
    """
    skill = _skills.get(name)
    if skill and skill.category == "core":
        raise HTTPException(400, f"Cannot {action} core skill '{name}'")


def _contained_scan_root(base: Path, subdir: str) -> Path:
    """Return base/subdir, refusing anything that escapes base lexically or via symlinks."""
    resolved_base = base.resolve()
    if not subdir:
        return resolved_base
    base_str = str(resolved_base)
    candidate = os.path.normpath(os.path.join(base_str, subdir))
    if not candidate.startswith(base_str + os.sep):
        raise HTTPException(400, "Invalid subdirectory")
    scan_root = Path(candidate).resolve()
    if not scan_root.is_relative_to(resolved_base):
        raise HTTPException(400, "Invalid subdirectory")
    return scan_root


def _reject_agent_catalog_overwrite(name: str, internal_caller: str) -> None:
    """Keep signed catalog writes from replacing operator-owned rows."""
    if not internal_caller:
        return
    skill = _skills.get(name)
    if not skill:
        return
    if (
        skill.origin_agent != internal_caller
        or skill.category == "core"
        or skill.shared
        or skill.privileged_tool_opt_in
    ):
        raise HTTPException(403, "operator-owned skill")
    if any(agent_name != internal_caller for agent_name in _skills.assigned_agents(name)):
        raise HTTPException(403, "skill assigned to another agent")


def _delegated_text_refresh(existing, internal_caller, changed_fields, approval_ref) -> None:
    """Authorize only the operator-designated origin agent's approved text edits."""
    if not (
        internal_caller
        and existing.refresh_delegate == internal_caller
        and existing.origin_agent == internal_caller
        and existing.skill_type == "skill"
    ):
        _reject_agent_catalog_overwrite(existing.name, internal_caller)
        raise HTTPException(403, "skill refresh is not delegated")
    if not set(changed_fields) <= {"description", "directive"}:
        raise HTTPException(403, "delegated refresh is text-only")
    if not approval_ref:
        raise HTTPException(403, "approval_ref required for delegated refresh")


def _disk_drift(skill) -> bool:
    if skill.skill_type != "skill":
        return False
    try:
        location = skill.config.get("location")
        parsed = parse_skill_md(location) if location else None
        return bool(parsed and (
            parsed.description != skill.description
            or parsed.body != skill.directive
            or parsed.allowed_tools != skill.tool_patterns
        ))
    except Exception:
        return False


def _assignment_refusal(skill_name: str, agent_name: str) -> dict[str, str]:
    operator_path = f"/agents/{agent_name}/skills/{skill_name}"
    return {
        "skill": skill_name,
        "reason": (
            "Skill requests tool access and cannot be self-assigned; "
            f"an operator can assign it with POST {operator_path}"
        ),
    }


def _validate_catalog_tool_patterns(
    patterns: list[str],
    *,
    skill_name: str,
    mcp_server_config: dict,
    skill_type: str,
) -> None:
    try:
        validate_tool_patterns(
            patterns,
            skill_name=skill_name,
            mcp_server_config=mcp_server_config,
            skill_type=skill_type,
        )
    except ToolPatternValidationError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


# ── Skill Management ──────────────────────────────────────────────────────────


@router.post("/skills")
async def register_skill(req: RegisterSkillRequest, request: Request):
    """Register a new skill or update an existing one."""
    internal_caller = getattr(request.state, "internal_caller", "")
    _reject_agent_catalog_overwrite(req.name, internal_caller)
    _validate_catalog_tool_patterns(
        req.tool_patterns,
        skill_name=req.name,
        mcp_server_config=req.mcp_server_config,
        skill_type=req.skill_type,
    )
    skill = _skills.register(
        req.name,
        description=req.description,
        skill_type=req.skill_type,
        version=req.version,
        enabled=req.enabled,
        config=req.config,
        mcp_server_config=req.mcp_server_config,
        tool_patterns=req.tool_patterns,
        directive=req.directive,
        requires=req.requires,
        self_assignable=req.self_assignable,
        privileged_tool_opt_in=req.self_assignable and not bool(internal_caller),
        category=req.category,
        shared=req.shared,
        file_templates=req.file_templates,
        default_config=req.default_config,
        origin_agent=internal_caller,
        agent_originated=bool(internal_caller),
    )
    return skill.to_dict()


@router.get("/skills")
async def list_skills(
    skill_type: str = "",
    enabled_only: bool = False,
    category: str = "",
    shared_only: bool = False,
    self_assignable_only: bool = False,
):
    """List all registered skills."""
    result = _skills.list(
        skill_type=skill_type,
        enabled_only=enabled_only,
        category=category,
        shared_only=shared_only,
        self_assignable_only=self_assignable_only,
    )
    return {"skills": [s.to_dict() for s in result], "count": len(result)}


# ── Skill specific-path routes (must be before /skills/{name}) ───


@router.get("/skills/catalog")
async def get_skill_catalog():
    """Get all skills with agent assignment counts."""
    return {"skills": _skills.get_catalog_with_counts()}


@router.get("/skills/categories")
async def get_skill_categories():
    """Get distinct skill categories."""
    return {"categories": _skills.get_categories()}


@router.get("/skills/{name}")
async def get_skill(name: str, request: Request):
    """Get a skill by name."""
    if caller := isolated_read_caller(request):
        try:
            skill = _skills.get(name)
            allowed = can_read_skill(_skills, caller, skill)
        except Exception:
            allowed = False
        if not allowed:
            raise HTTPException(404, f"Skill '{name}' not found")
    else:
        skill = _skills.get(name)
    if not skill:
        raise HTTPException(404, f"Skill '{name}' not found")
    return {**skill.to_dict(), "disk_drift": _disk_drift(skill)}


@router.put("/skills/{name}")
async def update_skill(name: str, req: UpdateSkillRequest, request: Request):
    """Update an existing skill's properties."""
    existing = _skills.get(name)
    if not existing:
        raise HTTPException(404, f"Skill '{name}' not found")

    internal_caller = getattr(request.state, "internal_caller", "")
    changed_fields = {
        key for key, value in req.model_dump(exclude_none=True).items()
        if key != "approval_ref" and getattr(existing, key) != value
    }
    text_changed = changed_fields & {"description", "directive"}
    if internal_caller and existing.refresh_delegate == internal_caller:
        _delegated_text_refresh(existing, internal_caller, changed_fields, req.approval_ref)
        skill = _skills.refresh_text(
            name,
            description=req.description if req.description is not None else existing.description,
            directive=req.directive if req.directive is not None else existing.directive,
            actor=internal_caller, path="put", approval_ref=req.approval_ref,
        )
        _notify_text_changed([_text_change(existing, skill)])
        return skill.to_dict()
    if not internal_caller and text_changed and changed_fields <= {"description", "directive"}:
        skill = _skills.refresh_text(
            name,
            description=req.description if req.description is not None else existing.description,
            directive=req.directive if req.directive is not None else existing.directive,
            actor="user", path="put", approval_ref=req.approval_ref or "",
        )
        _notify_text_changed([_text_change(existing, skill)])
        return skill.to_dict()
    _reject_agent_catalog_overwrite(name, internal_caller)
    skill_type = req.skill_type if req.skill_type is not None else existing.skill_type
    mcp_server_config = (
        req.mcp_server_config
        if req.mcp_server_config is not None
        else existing.mcp_server_config
    )
    tool_patterns = req.tool_patterns if req.tool_patterns is not None else existing.tool_patterns
    _validate_catalog_tool_patterns(
        tool_patterns,
        skill_name=name,
        mcp_server_config=mcp_server_config,
        skill_type=skill_type,
    )
    privileged_tool_opt_in = (
        None
        if req.self_assignable is None
        else req.self_assignable and not bool(internal_caller)
    )
    description = req.description if req.description is not None else existing.description
    directive = req.directive if req.directive is not None else existing.directive
    audit = {
        "actor": internal_caller or "user", "path": "put",
        "approval_ref": req.approval_ref or "",
        "before_hash": skill_text_hash(existing.description, existing.directive),
        "after_hash": skill_text_hash(description, directive),
        "fields": sorted(changed_fields),
    } if text_changed else None
    skill = _skills.register(
        name,
        description=description,
        skill_type=skill_type,
        version=req.version if req.version is not None else existing.version,
        enabled=req.enabled if req.enabled is not None else existing.enabled,
        config=req.config if req.config is not None else existing.config,
        mcp_server_config=mcp_server_config,
        tool_patterns=tool_patterns,
        directive=directive,
        requires=req.requires if req.requires is not None else existing.requires,
        self_assignable=req.self_assignable if req.self_assignable is not None else existing.self_assignable,
        privileged_tool_opt_in=privileged_tool_opt_in,
        category=req.category if req.category is not None else existing.category,
        shared=req.shared if req.shared is not None else existing.shared,
        file_templates=req.file_templates if req.file_templates is not None else existing.file_templates,
        default_config=req.default_config if req.default_config is not None else existing.default_config,
        agent_originated=bool(internal_caller),
        audit=audit,
    )
    _notify_text_changed([_text_change(existing, skill)])
    return skill.to_dict()


@router.put("/skills/{name}/refresh-delegate")
async def set_refresh_delegate(name: str, req: RefreshDelegateRequest, request: Request):
    if getattr(request.state, "internal_caller", ""):
        raise HTTPException(403, "refresh delegation requires an operator session")
    existing = _skills.get(name)
    if existing is None:
        raise HTTPException(404, f"Skill '{name}' not found")
    if existing.skill_type != "skill":
        raise HTTPException(400, "refresh delegation requires a markdown skill")
    if req.agent and (req.agent != existing.origin_agent or _agents.get(req.agent) is None):
        raise HTTPException(400, "refresh delegate must be the registered origin agent")
    return _skills.set_refresh_delegate(name, req.agent).to_dict()


@router.get("/skills/{name}/refresh-audit")
async def get_refresh_audit(name: str, request: Request):
    existing = _skills.get(name)
    if existing is None:
        raise HTTPException(404, f"Skill '{name}' not found")
    caller = getattr(request.state, "internal_caller", "")
    if caller and caller != existing.refresh_delegate and caller not in _skills.assigned_agents(name):
        raise HTTPException(403, "refresh audit requires delegation or assignment")
    return {"skill": name, "audit": _skills.list_refresh_audit(name)}


@router.delete("/skills/{name}")
async def delete_skill(name: str, request: Request):
    """Unregister a skill."""
    internal_caller = getattr(request.state, "internal_caller", "")
    _reject_agent_catalog_overwrite(name, internal_caller)
    _reject_if_core(name, "delete")
    recipients = _materialized_mcp_recipients(name)
    deleted = _skills.delete(name)
    if not deleted:
        raise HTTPException(404, f"Skill '{name}' not found")
    _rewrite_mcp_recipients(recipients)
    return {"deleted": True, "name": name}


@router.post("/skills/{name}/enable")
async def enable_skill(name: str, request: Request):
    """Enable a skill globally."""
    internal_caller = getattr(request.state, "internal_caller", "")
    _reject_agent_catalog_overwrite(name, internal_caller)
    if not _skills.enable(name):
        raise HTTPException(404, f"Skill '{name}' not found")
    return {"enabled": True, "name": name}


@router.post("/skills/{name}/disable")
async def disable_skill(name: str, request: Request):
    """Disable a skill globally."""
    internal_caller = getattr(request.state, "internal_caller", "")
    _reject_agent_catalog_overwrite(name, internal_caller)
    _reject_if_core(name, "disable")
    recipients = _materialized_mcp_recipients(name)
    if not _skills.disable(name):
        raise HTTPException(404, f"Skill '{name}' not found")
    _rewrite_mcp_recipients(recipients)
    return {"disabled": True, "name": name}


# ── Session-scoped skills ─────────────────────────────────────────────────────


@router.get("/sessions/{session_id}/skills")
async def get_session_skills(session_id: str):
    """Get skills for a session with effective enabled state."""
    session = _manager.get(session_id)
    if not session:
        raise HTTPException(404, f"Session '{session_id}' not found")
    result = _skills.get_session_skills(session_id)
    return {"session_id": session_id, "skills": result, "count": len(result)}


@router.put("/sessions/{session_id}/skills/{skill_name}")
async def set_session_skill(session_id: str, skill_name: str, req: SessionSkillRequest):
    """Enable or disable a skill for a specific session."""
    session = _manager.get(session_id)
    if not session:
        raise HTTPException(404, f"Session '{session_id}' not found")

    if req.enabled:
        ok = _skills.enable_for_session(session_id, skill_name)
    else:
        ok = _skills.disable_for_session(session_id, skill_name)

    if not ok:
        raise HTTPException(404, f"Skill '{skill_name}' not found")
    return {"session_id": session_id, "skill": skill_name, "enabled": req.enabled}


@router.delete("/sessions/{session_id}/skills/{skill_name}")
async def clear_session_skill_override(session_id: str, skill_name: str):
    """Remove per-session override, reverting to global default."""
    session = _manager.get(session_id)
    if not session:
        raise HTTPException(404, f"Session '{session_id}' not found")
    _skills.clear_session_override(session_id, skill_name)
    return {"session_id": session_id, "skill": skill_name, "override_cleared": True}


# ── Skill Discovery & Plugin Endpoints ────────────────────────────────────────


@router.post("/skills/from-md")
async def create_skill_from_md(req: CreateSkillFromMdRequest, request: Request):
    """Create a skill by parsing SKILL.md content inline.

    Parses the frontmatter + body, registers as a skill, and optionally
    assigns it to an agent.
    """
    from pinky_daemon.skill_loader import parse_skill_md

    if not req.content.strip():
        raise HTTPException(400, "Empty SKILL.md content")

    # Write to a temp file so the parser can work with it
    with tempfile.NamedTemporaryFile(mode="w", suffix=".md", prefix="skill_", delete=False) as f:
        f.write(req.content)
        tmp_path = f.name

    try:
        parsed = parse_skill_md(tmp_path)
    finally:
        os.unlink(tmp_path)

    if not parsed:
        raise HTTPException(400, "Failed to parse SKILL.md — check frontmatter (name and description required)")

    internal_caller = getattr(request.state, "internal_caller", "")
    _reject_agent_catalog_overwrite(parsed.name, internal_caller)

    _validate_catalog_tool_patterns(
        parsed.allowed_tools,
        skill_name=parsed.name,
        mcp_server_config={},
        skill_type="skill",
    )

    # The skill name becomes a directory under skills/, so enforce the naming
    # convention (reject, not warn) and assert containment — a crafted
    # frontmatter name must not be able to traverse out of skills/ and write
    # SKILL.md to an arbitrary path.
    if (
        not parsed.name
        or not _NAME_RE.match(parsed.name)
        or _CONSECUTIVE_HYPHENS.search(parsed.name)
        or len(parsed.name) > 64
    ):
        raise HTTPException(
            400,
            "Invalid skill name — use lowercase letters, digits, and single hyphens (max 64 chars)",
        )
    # Also write to skills/ directory for persistence
    skills_root = (_pinky_root / "skills").resolve()
    skill_dir = (skills_root / parsed.name).resolve()
    if not skill_dir.is_relative_to(skills_root):
        raise HTTPException(400, "Invalid skill name")
    skill_dir.mkdir(parents=True, exist_ok=True)
    (skill_dir / "SKILL.md").write_text(req.content)

    # Register in SkillStore
    config = {
        "location": str(skill_dir / "SKILL.md"),
        "base_dir": str(skill_dir),
        "source": "ui",
    }
    if parsed.metadata:
        config["metadata"] = parsed.metadata

    skill = _skills.register(
        parsed.name,
        description=parsed.description,
        skill_type="skill",
        version=parsed.metadata.get("version", "1.0.0") if parsed.metadata else "1.0.0",
        enabled=True,
        config=config,
        tool_patterns=parsed.allowed_tools,
        directive=parsed.body,
        self_assignable=True,
        privileged_tool_opt_in=None,
        category="skill",
        shared=False,
        origin_agent=internal_caller,
        agent_originated=bool(internal_caller),
    )

    result = skill.to_dict()

    # Auto-assign to agent if specified
    if req.agent_name:
        agent = _agents.get(req.agent_name)
        if agent:
            assigned_by = derive_skill_assignment_actor(
                internal_caller,
                req.agent_name,
            )
            if _skills.assign_to_agent(
                req.agent_name,
                parsed.name,
                assigned_by=assigned_by,
            ):
                result["assigned_to"] = req.agent_name
            else:
                result["assignment_refused"] = _assignment_refusal(
                    parsed.name,
                    req.agent_name,
                )

    return result


@router.post("/skills/from-git")
async def install_skill_from_git(req: InstallSkillFromGitRequest, request: Request):
    """Clone a git repo into skills/ and register any SKILL.md files found.

    Supports:
    - Full repo: https://github.com/org/skill-name
    - Repo with .git suffix: https://github.com/org/skill-name.git
    - Subdirectory hint: https://github.com/org/skills-collection/tree/main/my-skill
    """
    import re as _re
    import subprocess as sp

    url = req.url.strip()
    if not url:
        raise HTTPException(400, "URL is required")

    # Parse GitHub tree/blob URLs:
    #   github.com/org/repo/tree/branch/path
    #   github.com/org/repo/blob/branch/path/to/SKILL.md
    subdir = ""
    gh_match = _re.match(
        r"https?://github\.com/([^/]+/[^/]+)/(?:tree|blob)/[^/]+/(.*)", url,
    )
    if gh_match:
        repo_slug = gh_match.group(1)
        path = gh_match.group(2).rstrip("/")
        # If pointing at a file, use its parent directory
        if path.endswith(".md") or "." in path.rsplit("/", 1)[-1]:
            path = path.rsplit("/", 1)[0] if "/" in path else ""
        subdir = path
        url = f"https://github.com/{repo_slug}.git"
    elif _re.match(r"https?://github\.com/[^/]+/[^/]+$", url):
        # Plain repo URL: github.com/org/repo (no tree/blob)
        url = url.rstrip("/") + ".git" if not url.endswith(".git") else url

    if subdir:
        subdir_path = PurePosixPath(subdir)
        if (
            subdir_path.is_absolute()
            or ".." in subdir_path.parts
            or "\\" in subdir
            or "" in subdir.split("/")
        ):
            raise HTTPException(400, "Invalid subdirectory")

    # Derive a directory name from the URL
    repo_name = url.rstrip("/").rsplit("/", 1)[-1].removesuffix(".git")
    skills_root = (_pinky_root / "skills").resolve()
    skills_root.mkdir(parents=True, exist_ok=True)
    target_dir = (skills_root / repo_name).resolve()
    if (
        not repo_name
        or repo_name in {".", ".."}
        or not target_dir.is_relative_to(skills_root)
    ):
        raise HTTPException(400, "Invalid repository name")

    from pinky_daemon.skill_loader import register_discovered_skills as _register
    from pinky_daemon.skill_loader import scan_skills_directory

    staging_root = Path(
        tempfile.mkdtemp(prefix=f".{repo_name}-staging-", dir=skills_root)
    )
    staging_dir = staging_root / repo_name
    previous_dir = staging_root / "previous"
    promoted = False
    had_target = target_dir.exists()
    try:
        try:
            if had_target:
                shutil.copytree(target_dir, staging_dir, symlinks=True)
                sp.run(
                    ["git", "-C", str(staging_dir), "pull", "--ff-only"],
                    capture_output=True,
                    timeout=60,
                    check=True,
                )
            else:
                sp.run(
                    ["git", "clone", "--depth", "1", url, str(staging_dir)],
                    capture_output=True,
                    timeout=120,
                    check=True,
                )
        except sp.CalledProcessError as e:
            stderr = e.stderr.decode() if e.stderr else str(e)
            raise HTTPException(400, f"Git clone failed: {stderr.strip()}") from e
        except sp.TimeoutExpired as e:
            raise HTTPException(504, "Git clone timed out") from e

        staging_scan_root = _contained_scan_root(staging_dir, subdir)
        if not staging_scan_root.is_dir():
            raise HTTPException(400, f"Subdirectory '{subdir}' not found in cloned repo")
        staged_skills = scan_skills_directory(staging_scan_root)
        if not staged_skills:
            suffix = f"/{subdir}" if subdir else ""
            raise HTTPException(400, f"No SKILL.md files found in {repo_name}{suffix}")

        internal_caller = getattr(request.state, "internal_caller", "")
        for parsed in staged_skills:
            _reject_agent_catalog_overwrite(parsed.name, internal_caller)

        if had_target:
            target_dir.rename(previous_dir)
        staging_dir.rename(target_dir)
        promoted = True

        final_scan_root = _contained_scan_root(target_dir, subdir)
        found = scan_skills_directory(final_scan_root)
        if not found:
            raise HTTPException(400, "Promoted repository contains no readable skills")
        result = _register(
            _skills,
            found,
            overwrite=True,
            agent_originated=bool(internal_caller),
            privileged_tool_opt_in=None,
            origin_agent=internal_caller,
        )
        shutil.rmtree(previous_dir, ignore_errors=True)
        _log(f"api: {'updated' if had_target else 'cloned'} skill repo {repo_name}")
    except Exception:
        if promoted:
            shutil.rmtree(target_dir, ignore_errors=True)
            if previous_dir.exists():
                previous_dir.rename(target_dir)
        raise
    finally:
        shutil.rmtree(staging_root, ignore_errors=True)

    # Auto-assign to agent if specified
    assigned = []
    assignment_refused = []
    if req.agent_name:
        agent = _agents.get(req.agent_name)
        if agent:
            assigned_by = derive_skill_assignment_actor(
                internal_caller,
                req.agent_name,
            )
            for name in result["registered"] + result["updated"]:
                if _skills.assign_to_agent(
                    req.agent_name,
                    name,
                    assigned_by=assigned_by,
                ):
                    assigned.append(name)
                else:
                    assignment_refused.append(
                        _assignment_refusal(name, req.agent_name)
                    )

    response = {
        "repo": repo_name,
        "skills_found": len(found),
        "registered": result["registered"],
        "updated": result["updated"],
        "skipped": result["skipped"],
        "assigned_skills": assigned,
    }
    if assigned:
        response["assigned_to"] = req.agent_name
    if assignment_refused:
        response["assignment_refused"] = assignment_refused
    return response


@router.post("/skills/discover")
async def discover_skills_endpoint(request: Request, req: DiscoverSkillsRequest | None = None):
    """Register new files, optionally applying authorized, audited text refreshes."""
    req = req or DiscoverSkillsRequest()
    internal_caller = getattr(request.state, "internal_caller", "")
    found = discover_all_skills(project_root=str(_pinky_root))
    refreshes = []
    refused = []
    unchanged = []
    excluded = set()
    # Authorize the entire scan before applying any refresh or registration.
    for parsed in found:
        existing = _skills.get(parsed.name)
        if existing is None:
            continue
        fields = {
            key for key, value in (
                ("description", parsed.description), ("directive", parsed.body),
                ("tool_patterns", parsed.allowed_tools),
            ) if getattr(existing, key) != value
        } if existing.skill_type == "skill" else set()
        clamp_needed = existing.skill_type == "skill" and bool(existing.origin_agent) and (
            existing.shared or existing.privileged_tool_opt_in
            or (bool(existing.tool_patterns) and existing.self_assignable)
        )
        if req.refresh and fields:
            excluded.add(parsed.name)
            if "tool_patterns" in fields:
                refused.append({"name": parsed.name, "reason": "tool_patterns differ", "fields": ["tool_patterns"]})
                continue
            if internal_caller:
                _delegated_text_refresh(existing, internal_caller, fields, req.approval_ref)
            refreshes.append((existing, parsed))
        else:
            if fields or clamp_needed:
                _reject_agent_catalog_overwrite(parsed.name, internal_caller)
            if not fields:
                unchanged.append(parsed.name)
    result = register_discovered_skills(
        _skills, [parsed for parsed in found if parsed.name not in excluded],
        overwrite=False, agent_originated=bool(internal_caller), origin_agent=internal_caller,
    )
    updated, changes = [], []
    try:
        for existing, parsed in refreshes:
            refreshed = _skills.refresh_text(
                existing.name, description=parsed.description, directive=parsed.body,
                actor=internal_caller or "user", path="discover", approval_ref=req.approval_ref,
            )
            changes.append(_text_change(existing, refreshed))
            updated.append({
                "name": existing.name,
                "before_hash": skill_text_hash(existing.description, existing.directive),
                "after_hash": skill_text_hash(refreshed.description, refreshed.directive),
            })
    finally:
        # skills refreshed before a later failure are still announced
        _notify_text_changed(changes)
    if req.refresh:
        result.update(updated=updated, refused=refused, unchanged=unchanged)
    return {"discovered": len(found), **result}


@router.get("/plugins")
async def list_plugins_endpoint():
    """List all discovered plugins with their state."""
    plugin_list = _plugins.list_plugins()
    return {"plugins": plugin_list, "count": len(plugin_list)}


@router.post("/plugins/discover")
async def discover_plugins_endpoint():
    """Re-scan filesystem for Python plugins."""
    found = _plugins.discover_all(project_root=str(_pinky_root))
    return {"discovered": [m.name for m in found], "count": len(found)}


@router.post("/plugins/{name}/enable")
async def enable_plugin(name: str, request: Request):
    """Enable a discovered plugin."""
    info = _plugins.get(name)
    if not info:
        raise HTTPException(404, f"Plugin '{name}' not found")
    internal_caller = getattr(request.state, "internal_caller", "")
    _reject_agent_catalog_overwrite(name, internal_caller)
    ok = _plugins.enable(name)
    if not ok:
        raise HTTPException(500, f"Failed to enable plugin: {info.error}")
    if internal_caller and _skills.get(name) is None:
        _skills.register(
            name,
            skill_type="plugin",
            origin_agent=internal_caller,
            agent_originated=True,
        )
    _plugins.register_in_skill_store(
        _skills,
        name,
        agent_originated=bool(internal_caller),
    )
    return {"enabled": True, "name": name}


@router.post("/plugins/{name}/disable")
async def disable_plugin(name: str, request: Request):
    """Disable an active plugin."""
    internal_caller = getattr(request.state, "internal_caller", "")
    _reject_agent_catalog_overwrite(name, internal_caller)
    info = _plugins.get(name)
    if not info:
        raise HTTPException(404, f"Plugin '{name}' not found")
    _plugins.disable(name)
    return {"disabled": True, "name": name}


@router.get("/plugins/{name}")
async def get_plugin(name: str):
    """Get plugin details."""
    info = _plugins.get(name)
    if not info:
        raise HTTPException(404, f"Plugin '{name}' not found")
    m = info.manifest
    return {
        "name": m.name,
        "description": m.description,
        "version": m.version,
        "author": m.author,
        "state": info.state.value,
        "error": info.error,
        "permissions": m.permissions,
        "tools": m.tools,
        "hooks": m.hooks,
        "directory": m.directory,
    }
