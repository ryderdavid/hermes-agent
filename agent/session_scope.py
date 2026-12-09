"""Authoritative per-session project scope, canonical path broker, and lazy private scratch.

Design invariants:
- Process cwd, discovery roots (``desktop.repo_scan_roots``), and global active project confer NO authority.
- Every path check resolves through ``os.path.realpath`` at the point of use (TOCTOU / symlink safe).
- Quick Chat stays projectless; scratch is allocated lazily on first file need under
  ``<HERMES_HOME>/scratch/<session>/`` (0700), excluded from Git discovery and Projects,
  and retains user-visible artifacts under ``<HERMES_HOME>/artifacts/<session>/`` before cleanup.
- Delegated children inherit a scope equal to or narrower than their parent's revision snapshot;
  a parent scope switch bumps ``revision`` and fences stale child work and late results.
"""

from __future__ import annotations

import contextlib
import contextvars
import dataclasses
import hashlib
import os
import re
import shutil
import threading
import time
from pathlib import Path
from typing import Any, Callable, Iterable, Optional

from hermes_constants import get_hermes_home

SCOPE_PROTOCOL_VERSION = 1
SCOPE_DECISIONS: tuple[str, ...] = ("bind", "switch", "allow_once", "deny")
SCOPE_MODES: tuple[str, ...] = ("project", "unscoped", "quick_chat")
VALID_ACCESS_MODES: tuple[str, ...] = ("read", "list", "search", "write", "execute", "git", "delegate", "context")


class ScopeError(RuntimeError):
    """Base error for session project scope enforcement."""

    code: str = "scope_error"

    def __init__(self, message: str, *, details: Optional[dict[str, Any]] = None) -> None:
        super().__init__(message)
        self.details: dict[str, Any] = dict(details or {})


class ScopeRevisionConflictError(ScopeError):
    code = "scope_revision_conflict"


class ScopeViolationError(ScopeError):
    code = "scope_violation"


class ScopeDeniedError(ScopeError):
    code = "scope_denied"


class ScopeUnconfinedBackendError(ScopeError):
    code = "scope_backend_unconfined"


@dataclasses.dataclass(frozen=True)
class SessionScope:
    """Authoritative scope snapshot for one canonical stored session (or a narrowed child)."""

    session_id: str
    mode: str = "unscoped"  # "project" | "unscoped" | "quick_chat"
    project_id: Optional[str] = None
    project_name: Optional[str] = None
    allowed_roots: tuple[str, ...] = ()
    scratch_dir: Optional[str] = None
    revision: int = 1
    creation_mode: str = "standard"  # "standard" | "quick_chat" | "project" | "legacy"
    legacy_ambiguous: bool = False
    profile_home: Optional[str] = None
    is_child: bool = False
    parent_session_id: Optional[str] = None
    subagent_id: Optional[str] = None
    subagent_goal: Optional[str] = None
    owner_user_id: Optional[str] = None

    def normalized_roots(self) -> tuple[str, ...]:
        return tuple(canonical_path(r) for r in self.allowed_roots if r)

    def normalized_scratch(self) -> Optional[str]:
        return canonical_path(self.scratch_dir) if self.scratch_dir else None

    def to_wire(self) -> dict[str, Any]:
        return {
            "session_id": self.session_id,
            "mode": self.mode,
            "project_id": self.project_id,
            "project_name": self.project_name,
            "allowed_roots": list(self.allowed_roots),
            "scratch_dir": self.scratch_dir,
            "revision": int(self.revision),
            "creation_mode": self.creation_mode,
            "legacy_ambiguous": bool(self.legacy_ambiguous),
            "protocol_version": SCOPE_PROTOCOL_VERSION,
        }


def canonical_path(raw: str | os.PathLike[str]) -> str:
    """Resolve symlinks and normalize a filesystem path without assuming it exists."""
    expanded = os.path.expanduser(str(raw).strip())
    return os.path.realpath(os.path.abspath(expanded))


def _norm_cmp(path: str) -> str:
    return os.path.normcase(canonical_path(path))


def path_within_root(target: str | os.PathLike[str], root: str | os.PathLike[str]) -> bool:
    """True iff canonical *target* equals or lies inside canonical *root*."""
    if not target or not root:
        return False
    t = _norm_cmp(str(target))
    r = _norm_cmp(str(root))
    if t == r:
        return True
    sep = os.sep
    return t.startswith(r.rstrip(sep) + sep)


def path_within_roots(target: str | os.PathLike[str], roots: Iterable[str]) -> bool:
    return any(path_within_root(target, root) for root in roots if root)


def _safe_component(raw: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9_.-]+", "_", str(raw or "").strip()).strip("._")[:64]
    if cleaned and cleaned == raw:
        return cleaned
    digest = hashlib.sha256(str(raw).encode("utf-8", errors="surrogatepass")).hexdigest()[:12]
    return f"{cleaned or 'session'}_{digest}"


def _profile_home_path(profile_home: Optional[str] = None) -> Path:
    if profile_home:
        return Path(canonical_path(profile_home))
    return Path(canonical_path(str(get_hermes_home())))


def scratch_base_dir(profile_home: Optional[str] = None) -> Path:
    return _profile_home_path(profile_home) / "scratch"


def scratch_dir_for_session(session_id: str, profile_home: Optional[str] = None) -> Path:
    return scratch_base_dir(profile_home) / _safe_component(session_id)


def session_scratch_path(scope: SessionScope) -> str:
    """The session's private scratch path, allocated or not: fixed per session id, so the system
    prompt can name it before the first file or terminal use creates it (hermes-agent-1hi)."""
    if scope.scratch_dir:
        return canonical_path(scope.scratch_dir)
    return canonical_path(scratch_dir_for_session(scope.session_id, scope.profile_home))


def retained_artifacts_dir(session_id: str, profile_home: Optional[str] = None) -> Path:
    return _profile_home_path(profile_home) / "artifacts" / _safe_component(session_id)


def is_scratch_path(path: str | os.PathLike[str], profile_home: Optional[str] = None) -> bool:
    return path_within_root(path, scratch_base_dir(profile_home))


def is_hermes_internal_path(
    path: str | os.PathLike[str],
    *,
    profile_home: Optional[str] = None,
    allowed_scratch: Optional[str] = None,
    allowed_artifacts: Optional[str] = None,
) -> bool:
    """True when *path* targets Hermes profile state (config, .env, state.db, other sessions' scratch)."""
    home = _profile_home_path(profile_home)
    if not path_within_root(path, home):
        return False
    if allowed_scratch and path_within_root(path, allowed_scratch):
        return False
    if allowed_artifacts and path_within_root(path, allowed_artifacts):
        return False
    return True


# ── Process-wide scope registry and ContextVar ────────────────────────────────────────────────

_LOCK = threading.RLock()
_SESSION_SCOPES: dict[str, SessionScope] = {}
_TASK_SCOPES: dict[str, SessionScope] = {}
_TASK_TO_SESSION: dict[str, str] = {}
_SCRATCH_LEASES: dict[str, set[str]] = {}  # canonical scratch_dir -> set of lease_ids
_ACTIVE_SCOPE: contextvars.ContextVar[Optional[SessionScope]] = contextvars.ContextVar(
    "hermes_active_session_scope", default=None
)
_SCRATCH_PERSIST_HOOK: Optional[Callable[[str, str, Optional[str]], None]] = None


def set_scratch_persist_hook(fn: Optional[Callable[[str, str, Optional[str]], None]]) -> None:
    """Register a callback ``(session_id, scratch_dir, profile_home)`` to persist lazy scratch."""
    global _SCRATCH_PERSIST_HOOK
    _SCRATCH_PERSIST_HOOK = fn


def register_session_scope(scope: SessionScope, *, task_id: Optional[str] = None) -> SessionScope:
    """Record the authoritative scope for ``scope.session_id`` (and optional ``task_id``)."""
    with _LOCK:
        _SESSION_SCOPES[scope.session_id] = scope
        if task_id:
            _TASK_SCOPES[task_id] = scope
            _TASK_TO_SESSION[task_id] = scope.session_id
    return scope


def get_session_scope(session_id: Optional[str]) -> Optional[SessionScope]:
    if not session_id:
        return None
    with _LOCK:
        return _SESSION_SCOPES.get(session_id)


def bind_task_scope(task_id: str, scope: SessionScope) -> SessionScope:
    with _LOCK:
        _TASK_SCOPES[task_id] = scope
        _TASK_TO_SESSION[task_id] = scope.session_id
        if not scope.is_child:
            _SESSION_SCOPES[scope.session_id] = scope
    return scope


def get_task_scope(task_id: Optional[str] = None, session_id: Optional[str] = None) -> Optional[SessionScope]:
    """Resolve the active scope from task_id, session_id, or ContextVar (strictest match first)."""
    with _LOCK:
        if task_id and task_id in _TASK_SCOPES:
            task_scope = _TASK_SCOPES[task_id]
            # For a parent task, always return the latest live revision of its session.
            if not task_scope.is_child and task_scope.session_id in _SESSION_SCOPES:
                return _SESSION_SCOPES[task_scope.session_id]
            return task_scope
        if session_id and session_id in _SESSION_SCOPES:
            return _SESSION_SCOPES[session_id]
    return _ACTIVE_SCOPE.get()


def clear_task_scope(task_id: str) -> None:
    with _LOCK:
        _TASK_SCOPES.pop(task_id, None)
        _TASK_TO_SESSION.pop(task_id, None)


def clear_session_scope(session_id: str) -> None:
    with _LOCK:
        _SESSION_SCOPES.pop(session_id, None)
        stale_tasks = [tid for tid, sid in _TASK_TO_SESSION.items() if sid == session_id]
        for tid in stale_tasks:
            _TASK_SCOPES.pop(tid, None)
            _TASK_TO_SESSION.pop(tid, None)


@contextlib.contextmanager
def session_scope_context(scope: Optional[SessionScope]):
    """Context manager pinning *scope* into the current execution context (copied to child threads)."""
    token = _ACTIVE_SCOPE.set(scope)
    try:
        yield scope
    finally:
        _ACTIVE_SCOPE.reset(token)


def inherit_child_scope(
    parent_scope: SessionScope,
    *,
    child_task_id: str,
    subagent_id: str,
    subagent_goal: Optional[str] = None,
    narrowed_roots: Optional[Iterable[str]] = None,
) -> SessionScope:
    """Derive a child scope equal to or strictly narrower than ``parent_scope``."""
    parent_roots = parent_scope.normalized_roots()
    if narrowed_roots is not None:
        effective_roots = tuple(
            canonical_path(r) for r in narrowed_roots if r and path_within_roots(r, parent_roots)
        )
    else:
        effective_roots = parent_roots
    child_scope = SessionScope(
        session_id=parent_scope.session_id,
        mode=parent_scope.mode,
        project_id=parent_scope.project_id,
        project_name=parent_scope.project_name,
        allowed_roots=effective_roots,
        scratch_dir=parent_scope.scratch_dir,
        revision=parent_scope.revision,
        creation_mode=parent_scope.creation_mode,
        legacy_ambiguous=parent_scope.legacy_ambiguous,
        profile_home=parent_scope.profile_home,
        is_child=True,
        parent_session_id=parent_scope.session_id,
        subagent_id=subagent_id,
        subagent_goal=subagent_goal,
        owner_user_id=parent_scope.owner_user_id,
    )
    bind_task_scope(child_task_id, child_scope)
    return child_scope


def is_scope_revision_current(scope: SessionScope) -> bool:
    """True when *scope*'s revision still matches the live canonical session's revision."""
    live = get_session_scope(scope.session_id)
    if live is None:
        return True
    return int(live.revision) == int(scope.revision)


# ── Lazy private scratch & artifact retention ─────────────────────────────────────────────────

def ensure_session_scratch(scope: SessionScope) -> tuple[SessionScope, Path]:
    """Lazily allocate the session's private 0700 scratch directory on first file use."""
    if scope.scratch_dir:
        path = Path(canonical_path(scope.scratch_dir))
        path.mkdir(parents=True, exist_ok=True)
        with contextlib.suppress(OSError):
            os.chmod(path, 0o700)
        return scope, path

    path = scratch_dir_for_session(scope.session_id, scope.profile_home)
    path.parent.mkdir(parents=True, exist_ok=True)
    with contextlib.suppress(OSError):
        os.chmod(path.parent, 0o700)
    path.mkdir(parents=True, exist_ok=True)
    with contextlib.suppress(OSError):
        os.chmod(path, 0o700)
    real_scratch = canonical_path(path)
    updated = dataclasses.replace(scope, scratch_dir=real_scratch)
    with _LOCK:
        if not scope.is_child:
            _SESSION_SCOPES[scope.session_id] = updated
        for tid, existing in list(_TASK_SCOPES.items()):
            if existing.session_id == scope.session_id and existing.revision == scope.revision:
                _TASK_SCOPES[tid] = dataclasses.replace(existing, scratch_dir=real_scratch)
    if _SCRATCH_PERSIST_HOOK is not None:
        with contextlib.suppress(Exception):
            _SCRATCH_PERSIST_HOOK(scope.session_id, real_scratch, scope.profile_home)
    return updated, Path(real_scratch)


def acquire_scratch_lease(scratch_dir: str, lease_id: str) -> str:
    key = canonical_path(scratch_dir)
    with _LOCK:
        _SCRATCH_LEASES.setdefault(key, set()).add(lease_id)
    return lease_id


def release_scratch_lease(scratch_dir: str, lease_id: str) -> None:
    key = canonical_path(scratch_dir)
    with _LOCK:
        holders = _SCRATCH_LEASES.get(key)
        if holders:
            holders.discard(lease_id)
            if not holders:
                _SCRATCH_LEASES.pop(key, None)


def active_scratch_leases(scratch_dir: str) -> frozenset[str]:
    key = canonical_path(scratch_dir)
    with _LOCK:
        return frozenset(_SCRATCH_LEASES.get(key, ()))


def retain_scratch_artifacts(
    session_id: str,
    scratch_dir: str,
    *,
    profile_home: Optional[str] = None,
    relative_paths: Optional[Iterable[str]] = None,
) -> list[str]:
    """Copy user-visible files from session scratch into durable retained artifact storage.

    Idempotent: safe to re-run after an interrupted cleanup or restart.
    """
    src_root = Path(canonical_path(scratch_dir))
    if not src_root.is_dir():
        return []
    dst_root = retained_artifacts_dir(session_id, profile_home)
    dst_root.mkdir(parents=True, exist_ok=True)
    with contextlib.suppress(OSError):
        os.chmod(dst_root, 0o700)
    retained: list[str] = []
    if relative_paths is not None:
        candidates = [src_root / rel for rel in relative_paths]
    else:
        candidates = [p for p in src_root.rglob("*") if p.is_file() and not p.name.startswith(".")]
    for src in candidates:
        if not src.is_file() or not path_within_root(src, src_root):
            continue
        rel = Path(canonical_path(src)).relative_to(src_root)
        dst = dst_root / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        tmp = dst.with_suffix(dst.suffix + ".tmp")
        shutil.copy2(src, tmp)
        os.replace(tmp, dst)
        retained.append(str(dst))
    return retained


def cleanup_session_scratch(
    session_id: str,
    scratch_dir: Optional[str],
    *,
    profile_home: Optional[str] = None,
    retain_artifacts: bool = True,
    force: bool = False,
) -> dict[str, Any]:
    """Lease-aware, idempotent scratch reclamation.

    Preserves user-visible artifacts into retained storage before removing scratch,
    and refuses reclamation while active job leases hold the scratch directory.
    """
    if not scratch_dir:
        return {"removed": False, "reason": "no_scratch", "retained": []}
    real_scratch = canonical_path(scratch_dir)
    if not is_scratch_path(real_scratch, profile_home):
        raise ScopeViolationError("Refusing to reclaim path outside session scratch root")
    leases = active_scratch_leases(real_scratch)
    if leases and not force:
        return {"removed": False, "reason": "active_leases", "leases": sorted(leases), "retained": []}
    retained: list[str] = []
    if retain_artifacts and os.path.isdir(real_scratch):
        retained = retain_scratch_artifacts(session_id, real_scratch, profile_home=profile_home)
    if os.path.isdir(real_scratch):
        shutil.rmtree(real_scratch, ignore_errors=False)
        return {"removed": True, "reason": "reclaimed", "retained": retained}
    return {"removed": False, "reason": "already_absent", "retained": retained}


# ── Canonical resource classification & worktree guard ────────────────────────────────────────

@dataclasses.dataclass(frozen=True)
class PathAccessDecision:
    allowed: bool
    reason: str  # "in_project" | "in_scratch" | "in_artifacts" | "hermes_internal" | "other_scratch" | "foreign_path" | "unscoped_repo" | "stale_revision"
    canonical_target: str
    destination_project_id: Optional[str] = None
    destination_project_name: Optional[str] = None
    destination_root: Optional[str] = None
    requires_consent: bool = False


def lookup_registered_project_for_path(
    target_path: str,
    *,
    profile_home: Optional[str] = None,
) -> tuple[Optional[str], Optional[str], Optional[str]]:
    """Resolve ``(project_id, project_name, primary_root)`` from the profile's ``projects.db``."""
    try:
        import sqlite3
        from hermes_cli import projects_db as pdb

        db_path = _profile_home_path(profile_home) / "projects.db"
        if not db_path.exists():
            return None, None, None
        with pdb.connect_closing(db_path) as conn:
            proj = pdb.project_for_path(conn, canonical_path(target_path))
            if proj is None:
                return None, None, None
            root = proj.primary_path or (proj.folders[0].path if proj.folders else None)
            return proj.id, proj.name, (canonical_path(root) if root else None)
    except (OSError, sqlite3.Error, ImportError, ValueError):
        return None, None, None


def classify_path_access(
    scope: SessionScope,
    raw_path: str | os.PathLike[str],
    *,
    base_dir: Optional[str] = None,
) -> PathAccessDecision:
    """Evaluate *raw_path* against *scope* using canonical realpath resolution at use time."""
    if not is_scope_revision_current(scope):
        return PathAccessDecision(
            allowed=False,
            reason="stale_revision",
            canonical_target=str(raw_path),
            requires_consent=False,
        )
    text = str(raw_path or "").strip()
    expanded = os.path.expanduser(text)
    if base_dir and not os.path.isabs(expanded):
        candidate = os.path.join(base_dir, expanded)
    else:
        candidate = expanded
    target = canonical_path(candidate)

    allowed_scratch = scope.normalized_scratch()
    allowed_artifacts = canonical_path(retained_artifacts_dir(scope.session_id, scope.profile_home))

    if allowed_scratch and path_within_root(target, allowed_scratch):
        return PathAccessDecision(allowed=True, reason="in_scratch", canonical_target=target)
    if path_within_root(target, allowed_artifacts):
        return PathAccessDecision(allowed=True, reason="in_artifacts", canonical_target=target)
    if is_scratch_path(target, scope.profile_home):
        return PathAccessDecision(
            allowed=False, reason="other_scratch", canonical_target=target, requires_consent=False
        )
    if is_hermes_internal_path(
        target,
        profile_home=scope.profile_home,
        allowed_scratch=allowed_scratch,
        allowed_artifacts=allowed_artifacts,
    ):
        return PathAccessDecision(
            allowed=False, reason="hermes_internal", canonical_target=target, requires_consent=False
        )

    roots = scope.normalized_roots()
    if scope.mode == "project" and roots and path_within_roots(target, roots):
        return PathAccessDecision(allowed=True, reason="in_project", canonical_target=target)

    dest_id, dest_name, dest_root = lookup_registered_project_for_path(target, profile_home=scope.profile_home)
    reason = "unscoped_repo" if scope.mode in ("unscoped", "quick_chat") else "foreign_path"
    return PathAccessDecision(
        allowed=False,
        reason=reason,
        canonical_target=target,
        destination_project_id=dest_id,
        destination_project_name=dest_name,
        destination_root=dest_root or (target if os.path.isdir(target) else os.path.dirname(target)),
        requires_consent=True,
    )


def validate_worktree_placement(scope: SessionScope, worktree_path: str | os.PathLike[str]) -> Optional[str]:
    """Enforce that any Git worktree created inside a scoped chat lives inside its owning repository."""
    if scope.mode != "project" or not scope.allowed_roots:
        return "Worktree placement requires an active project scope."
    target = canonical_path(worktree_path)
    roots = scope.normalized_roots()
    for root in roots:
        worktrees_root = canonical_path(os.path.join(root, ".worktrees"))
        claude_wt = canonical_path(os.path.join(root, ".claude", "worktrees"))
        if path_within_root(target, worktrees_root) or path_within_root(target, claude_wt):
            return None
        if path_within_root(target, root) and target != root:
            return None
    return (
        "Git worktree placement rejected: target path lies outside the session's owning project repository."
    )


def allowed_context_roots_for_scope(scope: Optional[SessionScope], fallback_cwd: str) -> tuple[str, ...]:
    """Directories from which project context files (AGENTS.md / CLAUDE.md) may be loaded."""
    if scope is None:
        return (canonical_path(fallback_cwd),) if fallback_cwd else ()
    if scope.mode == "project":
        return scope.normalized_roots()
    # Unscoped / Quick Chat must never load project context from ~/.hermes or launch cwd.
    return ()
