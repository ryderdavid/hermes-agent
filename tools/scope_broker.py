"""Point-of-access project scope broker for tools, execution backends, and delegated workers.

Every tool call (file, search, write, patch, git, terminal, execute_code, browser file bridge,
desktop_project, delegate_task) checks the session's authoritative ``SessionScope`` before
reading foreign filenames, returning file contents, mutating state, or launching child processes.

Denials return structured JSON errors containing ZERO foreign filenames or file content.
"""

from __future__ import annotations

import contextlib
import contextvars
import json
import logging
import os
import re
from pathlib import Path
from typing import Any, Optional

from hermes_constants import get_hermes_home

from agent.session_scope import (
    ScopeDeniedError,
    ScopeError,
    ScopeUnconfinedBackendError,
    SessionScope,
    canonical_path,
    classify_path_access,
    ensure_session_scratch,
    get_session_scope,
    get_task_scope,
    is_scope_revision_current,
    path_within_root,
    validate_worktree_placement,
)
from agent.session_scope_confinement import (
    get_scope_consent_manager,
    verify_backend_confinement,
    wrap_local_command_for_scope,
)

logger = logging.getLogger(__name__)

# Tool name -> (access_mode, path parameter names)
_PATH_TOOLS: dict[str, tuple[str, tuple[str, ...]]] = {
    "read_file": ("read", ("path",)),
    "write_file": ("write", ("path",)),
    "patch": ("write", ("path",)),
    "search_files": ("search", ("path", "directory", "root")),
    "list_directory": ("list", ("path", "directory")),
    "vision_analyze": ("read", ("image_path", "path")),
}

_EXECUTION_TOOLS: dict[str, str] = {
    "terminal": "execute",
    "execute_code": "execute",
    "process": "execute",
}

_GIT_WORKTREE_ADD_RE = re.compile(r"\bgit\s+(?:-[^\s]+\s+)*worktree\s+add\s+(?:-[^\s]+\s+)*([^\s;&|]+)")

# Scoped to a single handle_function_call invocation so a single-use allow_once grant
# consumed at dispatch covers the point-of-use TOCTOU re-check inside the tool handler
# ONLY for the exact same (session_id, revision, operation, canonical_target).
_INFLIGHT_GRANT: contextvars.ContextVar[Optional[tuple[str, int, str, str]]] = contextvars.ContextVar(
    "hermes_inflight_scope_grant", default=None
)


@contextlib.contextmanager
def scoped_tool_call_context():
    """Reset the per-call in-flight grant slot around one tool dispatch."""
    token = _INFLIGHT_GRANT.set(None)
    try:
        yield
    finally:
        _INFLIGHT_GRANT.reset(token)


def _redacted_denial(
    code: str,
    message: str,
    *,
    operation: str,
    scope: Optional[SessionScope] = None,
    extra: Optional[dict[str, Any]] = None,
) -> str:
    """Return a structured tool error JSON string containing ZERO foreign filenames or content."""
    payload: dict[str, Any] = {
        "success": False,
        "error": message,
        "scope_error": code,
        "operation": operation,
    }
    if scope is not None:
        payload["scope_mode"] = scope.mode
        payload["scope_revision"] = scope.revision
        payload["project_id"] = scope.project_id
    if extra:
        payload.update(extra)
    return json.dumps(payload, ensure_ascii=False)


def _active_scope(task_id: Optional[str], session_id: Optional[str]) -> Optional[SessionScope]:
    return get_task_scope(task_id=task_id, session_id=session_id)


def _scope_base_dir(scope: SessionScope) -> Optional[str]:
    if scope.mode == "project" and scope.allowed_roots:
        return scope.allowed_roots[0]
    if scope.scratch_dir:
        return scope.scratch_dir
    return None


def _resolve_with_consent(
    scope: SessionScope,
    *,
    operation: str,
    access_mode: str,
    canonical_target: str,
    destination_project_id: Optional[str],
    destination_project_name: Optional[str],
    destination_root: Optional[str],
) -> tuple[bool, Optional[str]]:
    """Check single-use grant or block on owner-only consent. Never leaks foreign filenames on deny."""
    actor = "subagent" if scope.is_child else "parent"
    inflight = _INFLIGHT_GRANT.get()
    grant_key = (scope.session_id, int(scope.revision), operation, canonical_path(canonical_target))
    if inflight == grant_key:
        return True, None
    mgr = get_scope_consent_manager()
    grant = mgr.consume_one_time_grant(
        session_id=scope.session_id,
        revision=scope.revision,
        actor=actor,
        operation=operation,
        canonical_target=canonical_target,
        access_mode=access_mode,
    )
    if grant is not None:
        _INFLIGHT_GRANT.set(grant_key)
        return True, None

    outcome = mgr.request_decision(
        scope,
        operation=operation,
        access_mode=access_mode,
        target_path=canonical_target,
        destination_project_id=destination_project_id,
        destination_project_name=destination_project_name,
        destination_root=destination_root,
        effect_summary=f"{actor} requested {access_mode} via {operation}",
    )
    decision = str(outcome.get("decision") or "deny").lower()
    if decision == "allow_once":
        # Consume the newly minted single-use grant immediately so it cannot be reused by a second call.
        consumed = mgr.consume_one_time_grant(
            session_id=scope.session_id,
            revision=scope.revision,
            actor=actor,
            operation=operation,
            canonical_target=canonical_target,
            access_mode=access_mode,
        )
        if consumed is not None:
            _INFLIGHT_GRANT.set(grant_key)
            return True, None
        return False, _redacted_denial(
            "scope_denied",
            "One-time project access grant could not be verified.",
            operation=operation,
            scope=scope,
        )
    if decision in ("bind", "switch") and outcome.get("status") == "resolved":
        return True, None
    reason = str(outcome.get("reason") or outcome.get("status") or "denied")
    return False, _redacted_denial(
        "scope_denied",
        f"Access outside the session's approved project scope was denied ({reason}).",
        operation=operation,
        scope=scope,
        extra={"decision": "deny", "reason": reason},
    )


def enforce_path_access(
    raw_path: str,
    *,
    task_id: Optional[str] = None,
    session_id: Optional[str] = None,
    operation: str = "read_file",
    access_mode: str = "read",
    base_dir: Optional[str] = None,
) -> tuple[Optional[str], Optional[str]]:
    """Validate *raw_path* at point of use against the active ``SessionScope``.

    Returns ``(canonical_target, None)`` when allowed, or ``(None, json_error)`` when blocked.
    If no ``SessionScope`` is active (unscoped legacy CLI), returns ``(None, None)``.
    """
    scope = _active_scope(task_id, session_id)
    if scope is None:
        return None, None
    if not is_scope_revision_current(scope):
        return None, _redacted_denial(
            "scope_revision_stale",
            "Operation fenced: the session's project scope revision changed.",
            operation=operation,
            scope=scope,
        )

    # Every scoped session, project mode included, has a private scratch it may write
    # (hermes-agent-1hi): allocate it before classifying, so the scratch directory the prompt
    # names is writable on the very first call.
    if not scope.scratch_dir:
        scope, _ = ensure_session_scratch(scope)
    effective_base = base_dir or _scope_base_dir(scope)
    if scope.mode in ("unscoped", "quick_chat") and not os.path.isabs(os.path.expanduser(str(raw_path or ""))):
        # Relative path inside a Quick Chat / unscoped session targets its private scratch.
        effective_base = str(scope.scratch_dir)

    decision = classify_path_access(scope, raw_path, base_dir=effective_base)
    if decision.allowed:
        return decision.canonical_target, None
    if (
        decision.reason == "hermes_internal"
        and access_mode in ("read", "search")
        and operation in ("read_file", "search_files")
        and _in_hermes_read_only(scope, decision.canonical_target)
    ):
        # Installed skills (and Hermes' tool binaries) are readable, never writable: a SKILL.md
        # points the agent at its references/ and scripts/ (hermes-agent-1hi).
        return decision.canonical_target, None
    if decision.reason == "stale_revision":
        return None, _redacted_denial(
            "scope_revision_stale",
            "Operation fenced: the session's project scope revision changed.",
            operation=operation,
            scope=scope,
        )
    if not decision.requires_consent:
        # Hermes internal state (~/.hermes) or another session's scratch: hard deny, never prompt.
        # Name the session's own scratch so the agent writes there next instead of retrying or
        # falling back to the project (it was told ~/.hermes/cache/scratch by older prompts and skills).
        return None, _redacted_denial(
            "scope_forbidden",
            f"Access blocked: target lies in protected Hermes or foreign session state ({decision.reason}). "
            f"Write temporary files in this session's scratch directory instead: {scope.scratch_dir}",
            operation=operation,
            scope=scope,
            extra={"reason": decision.reason, "scratch_dir": scope.scratch_dir},
        )
    ok, err = _resolve_with_consent(
        scope,
        operation=operation,
        access_mode=access_mode,
        canonical_target=decision.canonical_target,
        destination_project_id=decision.destination_project_id,
        destination_project_name=decision.destination_project_name,
        destination_root=decision.destination_root,
    )
    if ok:
        return decision.canonical_target, None
    return None, err


def check_terminal_command_scope(
    command: str,
    *,
    task_id: Optional[str] = None,
    session_id: Optional[str] = None,
    backend: str = "local",
    workdir: Optional[str] = None,
) -> Optional[str]:
    """Validate terminal/code execution against active ``SessionScope`` and backend confinement."""
    scope = _active_scope(task_id, session_id)
    if scope is None:
        return None
    if not is_scope_revision_current(scope):
        return _redacted_denial(
            "scope_revision_stale",
            "Execution fenced: the session's project scope revision changed.",
            operation="terminal",
            scope=scope,
        )
    try:
        verify_backend_confinement(backend)
    except ScopeUnconfinedBackendError as exc:
        return _redacted_denial(
            exc.code,
            str(exc),
            operation="terminal",
            scope=scope,
            extra=exc.details,
        )

    # Reject git worktree add targeting outside the owning repository.
    if match := _GIT_WORKTREE_ADD_RE.search(command or ""):
        wt_raw = match.group(1).strip("'\"")
        base = workdir or _scope_base_dir(scope) or ""
        wt_target = wt_raw if os.path.isabs(os.path.expanduser(wt_raw)) else os.path.join(base, wt_raw)
        if wt_err := validate_worktree_placement(scope, wt_target):
            return _redacted_denial(
                "scope_worktree_rejected",
                wt_err,
                operation="git_worktree",
                scope=scope,
            )

    if workdir:
        _, err = enforce_path_access(
            workdir,
            task_id=task_id,
            session_id=session_id,
            operation="terminal",
            access_mode="execute",
        )
        if err is not None:
            return err
    return None


def _in_hermes_read_only(scope, target: str) -> bool:
    from agent.session_scope_toolchains import hermes_read_only_roots
    home = canonical_path(scope.profile_home or str(get_hermes_home()))
    return any(path_within_root(target, root) for root in hermes_read_only_roots(home))


def scoped_start_dir(
    cwd: str,
    *,
    task_id: Optional[str] = None,
    session_id: Optional[str] = None,
) -> Optional[str]:
    """A replacement start directory when *cwd* is hidden by the session's sandbox, else None.

    The terminal keeps the last command's directory. After ``cd ~/.hermes/...`` (refused reads, but the
    cd itself lands) every later command would start in a directory the sandbox hides, and bash prints
    ``getcwd: cannot access parent directories`` before each one (hermes-agent-1hi). Directories outside
    HOME and HERMES_HOME are visible and kept."""
    scope = _active_scope(task_id, session_id)
    if scope is None or not cwd:
        return None
    from agent.session_scope_toolchains import hermes_read_only_roots, resolve_toolchain_access
    real = canonical_path(cwd)
    home_real = canonical_path(str(Path.home()))
    hermes_real = canonical_path(scope.profile_home or str(get_hermes_home()))
    if not (path_within_root(real, home_real) or path_within_root(real, hermes_real)):
        return None
    visible = [*scope.normalized_roots(), *hermes_read_only_roots(hermes_real)]
    if scope.normalized_scratch():
        visible.append(scope.normalized_scratch())
    try:
        access = resolve_toolchain_access(scope, home_real=home_real, hermes_real=hermes_real, create_cache=False)
        visible.extend(access.read_only)
        if access.cache_dir:
            visible.append(access.cache_dir)
    except Exception:
        logger.debug("scoped_start_dir: toolchain roots unavailable", exc_info=True)
    if any(path_within_root(real, root) for root in visible if root):
        return None
    fallback = _scope_base_dir(scope) or scope.normalized_scratch()
    return fallback if fallback and os.path.isdir(fallback) else None


def confine_local_argv_if_scoped(
    cmd_string: str,
    *,
    shell: str,
    task_id: Optional[str] = None,
    session_id: Optional[str] = None,
    extra_denied_roots: tuple[str, ...] = (),
) -> Optional[list[str]]:
    """Return confined argv for ``LocalEnvironment._run_bash`` when a ``SessionScope`` is active."""
    scope = _active_scope(task_id, session_id)
    if scope is None:
        return None
    if not is_scope_revision_current(scope):
        raise ScopeDeniedError("Execution fenced: session project scope revision changed.")
    if not scope.scratch_dir:  # every scoped session's shell may write its scratch (hermes-agent-1hi)
        scope, _ = ensure_session_scratch(scope)
    argv, _mech = wrap_local_command_for_scope(
        cmd_string,
        scope,
        shell=shell,
        extra_denied_roots=extra_denied_roots,
    )
    return argv


def enforce_tool_scope(
    function_name: str,
    function_args: dict[str, Any],
    *,
    task_id: Optional[str] = None,
    session_id: Optional[str] = None,
) -> Optional[str]:
    """Central tool-dispatch scope check run in ``model_tools.handle_function_call``."""
    scope = _active_scope(task_id, session_id)
    if scope is None:
        return None
    if not is_scope_revision_current(scope):
        return _redacted_denial(
            "scope_revision_stale",
            "Tool call fenced: the session's project scope revision changed.",
            operation=function_name,
            scope=scope,
        )

    if function_name in _PATH_TOOLS:
        access_mode, keys = _PATH_TOOLS[function_name]
        for key in keys:
            val = function_args.get(key)
            if isinstance(val, str) and val.strip():
                _, err = enforce_path_access(
                    val,
                    task_id=task_id,
                    session_id=session_id,
                    operation=function_name,
                    access_mode=access_mode,
                )
                if err is not None:
                    return err
        # search_files / list_directory without an explicit path defaults to cwd:
        # in an unscoped/quick_chat session, ensure lazy scratch (never project parent).
        if not any(isinstance(function_args.get(k), str) and function_args.get(k).strip() for k in keys):
            if scope.mode in ("unscoped", "quick_chat"):
                ensure_session_scratch(scope)
        return None

    if function_name in _EXECUTION_TOOLS:
        backend = "local"
        try:
            from tools.terminal_tool import resolve_task_overrides

            overrides = resolve_task_overrides(task_id) if task_id else {}
            backend = str(overrides.get("backend") or os.environ.get("TERMINAL_ENV") or "local").strip().lower()
        except (ImportError, KeyError, AttributeError, RuntimeError, ValueError):
            backend = "local"
        cmd = str(function_args.get("command") or function_args.get("code") or "")
        workdir = function_args.get("workdir") or function_args.get("cwd")
        return check_terminal_command_scope(
            cmd,
            task_id=task_id,
            session_id=session_id,
            backend=backend,
            workdir=str(workdir) if isinstance(workdir, str) and workdir.strip() else None,
        )

    # Browser file upload/bridge or connector file path args: check if a host path is supplied.
    if function_name.startswith("browser_") or function_name.startswith("connector_"):
        for key in ("file_path", "upload_path", "download_path", "path"):
            val = function_args.get(key)
            if isinstance(val, str) and val.strip() and (val.startswith("/") or val.startswith("~")):
                _, err = enforce_path_access(
                    val,
                    task_id=task_id,
                    session_id=session_id,
                    operation=function_name,
                    access_mode="read",
                )
                if err is not None:
                    return err

    return None
