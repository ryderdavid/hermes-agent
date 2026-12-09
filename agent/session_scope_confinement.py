"""Execution-backend confinement and guarded owner-only scope consent.

This module implements two load-bearing security boundaries:
1. **Backend-enforced confinement** (``EXECUTION_BACKEND_CONFINEMENT``):
   - macOS ``local`` backend: Seatbelt (``sandbox-exec``) profile built from ``os.path.realpath``
     denying access to user home / sibling repositories / ``HERMES_HOME`` while allowing only
     authorized project roots, session-private scratch, and system runtime paths.
   - ``docker`` backend: mount allowlist restricted to canonical authorized roots + scratch.
   - Remote/unverified backends (``ssh``, ``modal``, ``daytona``, ``vercel_sandbox``, etc.):
     marked ``confined=False`` and withheld for unrestricted execution in scoped chats.
2. **Owner-only guarded consent** (``ScopeConsentManager``):
   - Blocking server→client decision request persisted in memory with opaque ``request_id``,
     ``session_id``, ``stored_session_id``, ``revision``, ``owner_user_id``, ``actor``,
     ``operation``, ``access_mode``, ``target_path``, and ``expires_at``.
   - First valid explicit response wins across concurrent clients; replays return the
     existing outcome; disconnect pauses without releasing; expiry/denial/stale revision
     release nothing; YOLO / smart approval / allowlists have ZERO authority here.
   - ``allow_once`` issues a single-use grant bound to the exact operation, canonical target,
     access mode, actor, and revision, and is refused for unbounded shell/worker execution.
"""

from __future__ import annotations

import dataclasses
import os
import platform
import secrets
import shlex
import shutil
import threading
import time
from pathlib import Path
from typing import Any, Callable, Iterable, Optional

from hermes_constants import get_hermes_home
from agent.session_scope_toolchains import ToolchainAccess, resolve_toolchain_access

from agent.session_scope import (
    SCOPE_DECISIONS,
    ScopeDeniedError,
    ScopeError,
    ScopeUnconfinedBackendError,
    ScopeViolationError,
    SessionScope,
    canonical_path,
    is_scope_revision_current,
)


# ── Execution backend confinement inventory ───────────────────────────────────────────────────

@dataclasses.dataclass(frozen=True)
class BackendConfinementSpec:
    backend: str
    confined: bool
    mechanism: str
    notes: str


def _has_macos_seatbelt() -> bool:
    return platform.system() == "Darwin" and bool(shutil.which("sandbox-exec"))


def _has_linux_bwrap() -> bool:
    return platform.system() == "Linux" and bool(shutil.which("bwrap"))


def inventory_execution_backends() -> dict[str, BackendConfinementSpec]:
    """Runtime inventory of supported execution backends and their verifiable isolation status."""
    macos_sb = _has_macos_seatbelt()
    linux_bwrap = _has_linux_bwrap()
    if macos_sb:
        local_spec = BackendConfinementSpec(
            backend="local",
            confined=True,
            mechanism="macos_seatbelt_sandbox_exec",
            notes="Kernel Seatbelt profile using canonical realpath roots; blocks foreign repos and HERMES_HOME.",
        )
    elif linux_bwrap:
        local_spec = BackendConfinementSpec(
            backend="local",
            confined=True,
            mechanism="linux_bubblewrap",
            notes="Mount-namespace confinement binding only authorized project roots and session scratch.",
        )
    else:
        local_spec = BackendConfinementSpec(
            backend="local",
            confined=False,
            mechanism="none",
            notes="No verified OS-level process confinement primitive available on this host.",
        )
    return {
        "local": local_spec,
        "docker": BackendConfinementSpec(
            backend="docker",
            confined=True,
            mechanism="container_mount_allowlist",
            notes="Container mounts restricted strictly to authorized project roots and session scratch.",
        ),
        "ssh": BackendConfinementSpec(
            backend="ssh",
            confined=False,
            mechanism="unverified_remote_host",
            notes="Remote SSH host cannot attest filesystem confinement; arbitrary execution withheld in scoped chats.",
        ),
        "modal": BackendConfinementSpec(
            backend="modal",
            confined=False,
            mechanism="unverified_remote_sandbox",
            notes="Remote sandbox mount boundary unverified for per-session scope; withheld in scoped chats.",
        ),
        "daytona": BackendConfinementSpec(
            backend="daytona",
            confined=False,
            mechanism="unverified_remote_sandbox",
            notes="Remote sandbox mount boundary unverified for per-session scope; withheld in scoped chats.",
        ),
        "vercel_sandbox": BackendConfinementSpec(
            backend="vercel_sandbox",
            confined=False,
            mechanism="unverified_remote_sandbox",
            notes="Remote sandbox mount boundary unverified for per-session scope; withheld in scoped chats.",
        ),
    }


def verify_backend_confinement(backend: str) -> BackendConfinementSpec:
    name = (backend or "local").strip().lower()
    inv = inventory_execution_backends()
    spec = inv.get(
        name,
        BackendConfinementSpec(
            backend=name,
            confined=False,
            mechanism="unknown_backend",
            notes=f"Execution backend '{name}' is not in the verified confinement inventory.",
        ),
    )
    if not spec.confined:
        raise ScopeUnconfinedBackendError(
            f"Execution route '{name}' cannot enforce project scope confinement ({spec.notes}).",
            details={"backend": name, "mechanism": spec.mechanism},
        )
    return spec


def _sb_escape(path: str) -> str:
    return path.replace("\\", "\\\\").replace('"', '\\"')


def _ancestor_literals(path: str) -> list[str]:
    """Every ancestor directory from '/' down to parent of *path* so stat/getcwd succeed."""
    real = canonical_path(path)
    out: list[str] = []
    cur = Path(real).parent
    while True:
        s = str(cur)
        if s not in out:
            out.append(s)
        if cur.parent == cur:
            break
        cur = cur.parent
    return out


def _toolchain_access(scope: SessionScope, extra_denied_roots: Iterable[str]) -> ToolchainAccess:
    return resolve_toolchain_access(
        scope,
        home_real=canonical_path(str(Path.home())),
        hermes_real=canonical_path(scope.profile_home or str(get_hermes_home())),
        extra_denied_roots=tuple(extra_denied_roots),
    )


def build_macos_seatbelt_profile(
    scope: SessionScope,
    *,
    extra_denied_roots: Iterable[str] = (),
    access: Optional[ToolchainAccess] = None,
) -> str:
    """Build a macOS Seatbelt (sandbox-exec) profile confining a child process to *scope*.

    Denies read/write under user home, ``HERMES_HOME``, and any configured discovery roots
    (``extra_denied_roots``), then allows canonical authorized project roots, the session's own
    private scratch and tool cache read-write, the declared toolchain roots read-only, and finally
    re-denies the credential floor so no allow can open it.
    """
    home_real = canonical_path(str(Path.home()))
    hermes_real = canonical_path(scope.profile_home or str(get_hermes_home()))
    if access is None:
        access = _toolchain_access(scope, extra_denied_roots)
    allowed_rw: list[str] = []
    for root in scope.normalized_roots():
        if root not in allowed_rw:
            allowed_rw.append(root)
    scratch_real = scope.normalized_scratch()
    if scratch_real and scratch_real not in allowed_rw:
        allowed_rw.append(scratch_real)
    if access.cache_dir and access.cache_dir not in allowed_rw:
        allowed_rw.append(access.cache_dir)

    denied_subpaths: list[str] = []
    for candidate in (home_real, hermes_real, *extra_denied_roots):
        if candidate:
            real = canonical_path(candidate)
            if real not in denied_subpaths:
                denied_subpaths.append(real)

    runtime_ro = [*access.read_only, *access.hermes_read_only]

    # Seatbelt applies LAST matching rule — deny broad trees first, then allow specific subpaths.
    lines = [
        "(version 1)",
        "(allow default)",
    ]
    for d in denied_subpaths:
        lines.append(f'(deny file-read* file-write* (subpath "{_sb_escape(d)}"))')

    # Allow stat/metadata on ancestors of allowed roots so realpath/getcwd/python imports work.
    ancestors: set[str] = set()
    for a in (*allowed_rw, *runtime_ro):
        ancestors.update(_ancestor_literals(a))
    # Each toolchain link and the directories above it (already real paths): Java's toRealPath
    # stats every component of a path that goes through the link, not just the link.
    for link, _target in access.links:
        ancestors.update(str(p) for p in (Path(link), *Path(link).parents))
    for anc in sorted(ancestors):
        lines.append(f'(allow file-read-metadata (literal "{_sb_escape(anc)}"))')

    for ro in runtime_ro:
        lines.append(f'(allow file-read* (subpath "{_sb_escape(ro)}"))')
    for rw in allowed_rw:
        lines.append(f'(allow file-read* file-write* (subpath "{_sb_escape(rw)}"))')
    for floor in access.credential_floor:
        lines.append(f'(deny file-read* file-write* (subpath "{_sb_escape(floor)}"))')

    return "\n".join(lines)


def _scratch_env(scope: SessionScope) -> list[tuple[str, str]]:
    """Temp-dir variables pointing at the session's private scratch (hermes-agent-1hi).

    The inherited TMPDIR may be Hermes' own ``cache/scratch`` (denied inside the sandbox) or an OS
    temp dir the prompt never names; the session scratch is the one place the prompt, the file
    tools and the shell all agree on."""
    scratch = scope.normalized_scratch()
    if not scratch:
        return []
    from hermes_constants import SCRATCH_DIR_MARKER_ENV, SCRATCH_TMP_ENV_VARS
    return [(var, scratch) for var in (*SCRATCH_TMP_ENV_VARS, SCRATCH_DIR_MARKER_ENV)]


def wrap_local_command_for_scope(
    command: str,
    scope: SessionScope,
    *,
    shell: str = "/bin/sh",
    extra_denied_roots: Iterable[str] = (),
) -> tuple[list[str], str]:
    """Return ``(argv, mechanism)`` confining *command* on the local host, or raise fail-closed."""
    spec = verify_backend_confinement("local")
    access = _toolchain_access(scope, extra_denied_roots)
    env_pairs = [*access.env, *_scratch_env(scope)]
    cache_env = [f"{var}={path}" for var, path in env_pairs]
    if spec.mechanism == "macos_seatbelt_sandbox_exec":
        profile = build_macos_seatbelt_profile(scope, extra_denied_roots=extra_denied_roots, access=access)
        return ["sandbox-exec", "-p", profile, "/usr/bin/env", *cache_env, shell, "-c", command], spec.mechanism
    if spec.mechanism == "linux_bubblewrap":
        argv = [
            "bwrap",
            "--ro-bind", "/usr", "/usr",
            "--ro-bind", "/bin", "/bin",
            "--ro-bind", "/lib", "/lib",
            "--proc", "/proc",
            "--dev", "/dev",
            "--tmpfs", os.path.join(os.sep, "tmp"),
        ]
        if os.path.isdir("/lib64"):
            argv.extend(["--ro-bind", "/lib64", "/lib64"])
        for root in scope.normalized_roots():
            argv.extend(["--bind", root, root])
        if scope.normalized_scratch():
            s = scope.normalized_scratch()
            assert s is not None
            argv.extend(["--bind", s, s])
        for ro in (*access.read_only, *access.hermes_read_only):
            argv.extend(["--ro-bind", ro, ro])
        for link, target in access.links:
            argv.extend(["--symlink", target, link])
        if access.cache_dir:
            argv.extend(["--bind", access.cache_dir, access.cache_dir])
        for var, path in env_pairs:
            argv.extend(["--setenv", var, path])
        argv.extend(["--", shell, "-c", command])
        return argv, spec.mechanism
    raise ScopeUnconfinedBackendError(
        f"Unsupported confinement mechanism: {spec.mechanism}",
        details={"backend": "local", "mechanism": spec.mechanism},
    )


def filter_docker_mounts_for_scope(mounts: Iterable[str], scope: SessionScope) -> list[str]:
    """Keep only Docker host bind-mounts whose source lies inside authorized roots or session scratch."""
    allowed: list[str] = list(scope.normalized_roots())
    if scope.normalized_scratch():
        allowed.append(scope.normalized_scratch() or "")
    out: list[str] = []
    for mount in mounts:
        host_src = str(mount).split(":", 1)[0]
        if not host_src:
            continue
        real_src = canonical_path(host_src)
        if any(
            real_src == a or real_src.startswith(a.rstrip(os.sep) + os.sep)
            for a in allowed
            if a
        ):
            out.append(mount)
    return out


# ── Single-use grants & Owner-only blocking consent manager ───────────────────────────────────

@dataclasses.dataclass
class ScopeGrant:
    grant_id: str
    session_id: str
    revision: int
    actor: str
    operation: str
    canonical_target: str
    access_mode: str
    issued_at: float
    expires_at: float
    consumed: bool = False


@dataclasses.dataclass
class PendingScopeDecision:
    request_id: str
    session_id: str
    stored_session_id: str
    profile_home: Optional[str]
    revision: int
    owner_user_id: Optional[str]
    current_mode: str
    current_project_id: Optional[str]
    current_project_name: Optional[str]
    destination_project_id: Optional[str]
    destination_project_name: Optional[str]
    destination_root: Optional[str]
    actor: str  # "parent" | "subagent"
    subagent_id: Optional[str]
    subagent_goal: Optional[str]
    operation: str
    access_mode: str
    target_path: str
    effect_summary: str
    allowed_decisions: tuple[str, ...]
    created_at: float
    expires_at: float
    status: str = "pending"  # "pending" | "resolved" | "expired" | "cancelled"
    outcome: Optional[dict[str, Any]] = None
    event: threading.Event = dataclasses.field(default_factory=threading.Event, repr=False)

    def to_wire(self, *, runtime_session_id: Optional[str] = None) -> dict[str, Any]:
        return {
            "session_id": runtime_session_id or self.session_id,
            "request_id": self.request_id,
            "stored_session_id": self.stored_session_id,
            "revision": self.revision,
            "current_scope": {
                "mode": self.current_mode,
                "project_id": self.current_project_id,
                "project_name": self.current_project_name,
            },
            "destination": {
                "project_id": self.destination_project_id,
                "project_name": self.destination_project_name,
                "root": self.destination_root,
            },
            "actor": self.actor,
            "subagent_id": self.subagent_id,
            "subagent_goal": self.subagent_goal,
            "operation": self.operation,
            "access_mode": self.access_mode,
            "target_path": self.target_path,
            "effect_summary": self.effect_summary,
            "allowed_decisions": list(self.allowed_decisions),
            "expires_at": self.expires_at,
        }


# Operations that are unbounded and therefore CANNOT receive a single-operation "allow_once" grant.
UNBOUNDED_OPERATIONS = frozenset({
    "terminal",
    "execute_code",
    "shell",
    "delegate_task",
    "desktop_project",
    "project_switch",
    "project_create",
})


class ScopeConsentManager:
    """Authoritative owner-only decision gate for cross-project and unscoped repository access.

    Smart approval, YOLO, allowlists, model text, and model-generated UI have NO authority here.
    """

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._pending: dict[str, PendingScopeDecision] = {}
        self._grants: dict[str, ScopeGrant] = {}
        self._emitter: Optional[Callable[[PendingScopeDecision], Optional[dict[str, Any]]]] = None
        self._transition_handler: Optional[Callable[[PendingScopeDecision, str, Optional[str]], dict[str, Any]]] = None
        self._decision_listener: Optional[Callable[[PendingScopeDecision, dict[str, Any]], None]] = None

    def set_emitter(
        self,
        emitter: Optional[Callable[[PendingScopeDecision], Optional[dict[str, Any]]]],
    ) -> None:
        """Install transport delivery hook.

        If *emitter* returns a response dict synchronously (e.g. from ``server_requests.send``),
        it is validated through ``respond``; if it returns None, ``request_decision`` waits on
        ``pending.event`` until another caller/device invokes ``respond`` or it expires.
        """
        self._emitter = emitter

    def set_transition_handler(
        self,
        handler: Optional[Callable[[PendingScopeDecision, str, Optional[str]], dict[str, Any]]],
    ) -> None:
        """Install atomic bind/switch commit handler ``(req, decision, chosen_project_id) -> scope_dict``."""
        self._transition_handler = handler

    def set_decision_listener(
        self,
        listener: Optional[Callable[[PendingScopeDecision, dict[str, Any]], None]],
    ) -> None:
        """Install an observer ``(req, outcome)`` told once per request when ``request_decision`` returns,
        however the request settled (answered, refused, expired, cancelled). It cannot change the outcome."""
        self._decision_listener = listener

    @staticmethod
    def allowed_decisions_for(scope: SessionScope, operation: str, *, allow_bind: bool = True) -> tuple[str, ...]:
        unbounded = operation in UNBOUNDED_OPERATIONS
        decisions: list[str] = []
        if scope.mode in ("unscoped", "quick_chat"):
            if allow_bind:
                decisions.append("bind")
            if not unbounded:
                decisions.append("allow_once")
        else:
            if not unbounded:
                decisions.append("allow_once")
            decisions.append("switch")
        decisions.append("deny")
        return tuple(decisions)

    def open_requests_for_session(self, stored_session_id: str) -> list[dict[str, Any]]:
        now = time.time()
        with self._lock:
            out: list[dict[str, Any]] = []
            for req in self._pending.values():
                if req.stored_session_id == stored_session_id and req.status == "pending" and req.expires_at > now:
                    out.append(req.to_wire())
            return out

    def get_request(self, request_id: str) -> Optional[PendingScopeDecision]:
        with self._lock:
            return self._pending.get(request_id)

    def cancel_for_session(self, stored_session_id: str, *, reason: str = "scope_changed") -> int:
        cancelled = 0
        with self._lock:
            for req in self._pending.values():
                if req.stored_session_id == stored_session_id and req.status == "pending":
                    req.status = "cancelled"
                    req.outcome = {"decision": "deny", "status": "cancelled", "reason": reason}
                    req.event.set()
                    cancelled += 1
            for grant in self._grants.values():
                if grant.session_id == stored_session_id and not grant.consumed:
                    grant.consumed = True
        return cancelled

    def consume_one_time_grant(
        self,
        *,
        session_id: str,
        revision: int,
        actor: str,
        operation: str,
        canonical_target: str,
        access_mode: str,
    ) -> Optional[ScopeGrant]:
        """Atomically consume a matching unused single-operation grant if still valid."""
        now = time.time()
        target_norm = canonical_path(canonical_target)
        with self._lock:
            for grant in self._grants.values():
                if grant.consumed or grant.expires_at <= now:
                    continue
                if (
                    grant.session_id == session_id
                    and grant.revision == revision
                    and grant.actor == actor
                    and grant.operation == operation
                    and grant.access_mode == access_mode
                    and canonical_path(grant.canonical_target) == target_norm
                ):
                    grant.consumed = True
                    return grant
        return None

    def _issue_grant_locked(self, req: PendingScopeDecision) -> ScopeGrant:
        grant = ScopeGrant(
            grant_id=f"sgr_{secrets.token_urlsafe(12)}",
            session_id=req.stored_session_id,
            revision=req.revision,
            actor=req.actor,
            operation=req.operation,
            canonical_target=canonical_path(req.target_path),
            access_mode=req.access_mode,
            issued_at=time.time(),
            expires_at=time.time() + 120.0,
        )
        self._grants[grant.grant_id] = grant
        return grant

    def create_request(
        self,
        scope: SessionScope,
        *,
        operation: str,
        access_mode: str,
        target_path: str,
        destination_project_id: Optional[str] = None,
        destination_project_name: Optional[str] = None,
        destination_root: Optional[str] = None,
        effect_summary: str = "",
        timeout_seconds: float = 300.0,
    ) -> PendingScopeDecision:
        if not is_scope_revision_current(scope):
            raise ScopeDeniedError(
                "Session project scope changed; stale request refused.",
                details={"reason": "stale_revision"},
            )
        actor = "subagent" if scope.is_child else "parent"
        allowed = self.allowed_decisions_for(scope, operation)
        now = time.time()
        req = PendingScopeDecision(
            request_id=f"scr_{secrets.token_urlsafe(16)}",
            session_id=scope.session_id,
            stored_session_id=scope.session_id,
            profile_home=scope.profile_home,
            revision=scope.revision,
            owner_user_id=scope.owner_user_id,
            current_mode=scope.mode,
            current_project_id=scope.project_id,
            current_project_name=scope.project_name,
            destination_project_id=destination_project_id,
            destination_project_name=destination_project_name,
            destination_root=destination_root,
            actor=actor,
            subagent_id=scope.subagent_id,
            subagent_goal=scope.subagent_goal,
            operation=operation,
            access_mode=access_mode,
            target_path=canonical_path(target_path),
            effect_summary=effect_summary or f"{actor} requested {access_mode} via {operation}",
            allowed_decisions=allowed,
            created_at=now,
            expires_at=now + max(0.05, float(timeout_seconds)),
        )
        with self._lock:
            self._pending[req.request_id] = req
        return req

    def respond(
        self,
        request_id: str,
        *,
        decision: str,
        session_id: Optional[str] = None,
        revision: Optional[int] = None,
        owner_user_id: Optional[str] = None,
        profile_home: Optional[str] = None,
        chosen_project_id: Optional[str] = None,
    ) -> dict[str, Any]:
        """Settle a pending scope decision with strict authentication and single-settlement semantics."""
        decision_norm = str(decision or "").strip().lower()
        if decision_norm not in SCOPE_DECISIONS:
            raise ScopeViolationError(f"Unsupported scope decision: {decision!r}")
        now = time.time()
        with self._lock:
            req = self._pending.get(request_id)
            if req is None:
                raise ScopeViolationError("Unknown scope decision request", details={"reason": "unknown_request"})
            if req.status != "pending":
                # Replay returns existing outcome without executing anything again.
                return {**(req.outcome or {"decision": "deny", "status": req.status}), "replayed": True}
            if req.expires_at <= now:
                req.status = "expired"
                req.outcome = {"decision": "deny", "status": "expired", "reason": "expired"}
                req.event.set()
                return {**req.outcome, "replayed": False}
            if session_id and session_id != req.stored_session_id and session_id != req.session_id:
                raise ScopeViolationError("Session mismatch on scope decision", details={"reason": "session_mismatch"})
            if profile_home and req.profile_home and canonical_path(profile_home) != canonical_path(req.profile_home):
                raise ScopeViolationError("Profile mismatch on scope decision", details={"reason": "profile_mismatch"})
            if req.owner_user_id and owner_user_id and owner_user_id != req.owner_user_id:
                raise ScopeViolationError("Owner mismatch on scope decision", details={"reason": "owner_mismatch"})
            if revision is not None and int(revision) != int(req.revision):
                raise ScopeViolationError(
                    "Stale scope revision on decision",
                    details={"reason": "stale_revision", "expected": req.revision, "got": revision},
                )
            if decision_norm not in req.allowed_decisions:
                raise ScopeViolationError(
                    f"Decision '{decision_norm}' is not allowed for operation '{req.operation}'",
                    details={"reason": "decision_not_allowed", "allowed": list(req.allowed_decisions)},
                )

            outcome: dict[str, Any] = {
                "request_id": req.request_id,
                "decision": decision_norm,
                "status": "resolved",
                "stored_session_id": req.stored_session_id,
                "revision": req.revision,
                "replayed": False,
            }
            if decision_norm == "allow_once":
                grant = self._issue_grant_locked(req)
                outcome["grant_id"] = grant.grant_id
            elif decision_norm in ("bind", "switch"):
                if self._transition_handler is not None:
                    transition = self._transition_handler(req, decision_norm, chosen_project_id)
                    outcome["scope"] = transition.get("scope")
                    outcome["transcript_event"] = transition.get("transcript_event")
                    if isinstance(transition.get("scope"), dict) and "revision" in transition["scope"]:
                        outcome["revision"] = transition["scope"]["revision"]
            req.status = "resolved"
            req.outcome = outcome
            req.event.set()
            return dict(outcome)

    def request_decision(
        self,
        scope: SessionScope,
        *,
        operation: str,
        access_mode: str,
        target_path: str,
        destination_project_id: Optional[str] = None,
        destination_project_name: Optional[str] = None,
        destination_root: Optional[str] = None,
        effect_summary: str = "",
        timeout_seconds: float = 300.0,
    ) -> dict[str, Any]:
        """Create and block on an owner consent request. Fail-closed when no owner UI is attached."""
        req = self.create_request(
            scope,
            operation=operation,
            access_mode=access_mode,
            target_path=target_path,
            destination_project_id=destination_project_id,
            destination_project_name=destination_project_name,
            destination_root=destination_root,
            effect_summary=effect_summary,
            timeout_seconds=timeout_seconds,
        )
        outcome = self._decide(req)
        if (listener := self._decision_listener) is not None:
            try:
                listener(req, dict(outcome))
            except Exception:  # health: allow BLE001 -- an observer never changes or blocks a decision
                pass
        return outcome

    def _decide(self, req: PendingScopeDecision) -> dict[str, Any]:
        """Deliver *req* and block until it settles; the outcome ``request_decision`` returns."""
        emitter = self._emitter
        if emitter is None:
            with self._lock:
                req.status = "cancelled"
                req.outcome = {"decision": "deny", "status": "no_owner_ui", "reason": "no_owner_ui"}
                req.event.set()
            return dict(req.outcome)

        try:
            immediate = emitter(req)
        except (OSError, RuntimeError, ValueError, ScopeError):
            with self._lock:
                req.status = "cancelled"
                req.outcome = {"decision": "deny", "status": "delivery_failed", "reason": "delivery_failed"}
                req.event.set()
            return dict(req.outcome)

        if isinstance(immediate, dict) and immediate.get("decision"):
            try:
                return self.respond(
                    req.request_id,
                    decision=str(immediate["decision"]),
                    session_id=immediate.get("session_id") or req.stored_session_id,
                    revision=immediate.get("revision", req.revision),
                    owner_user_id=immediate.get("owner_user_id"),
                    profile_home=immediate.get("profile_home"),
                    chosen_project_id=immediate.get("chosen_project_id"),
                )
            except ScopeError as exc:
                with self._lock:
                    if req.status == "pending":
                        req.status = "cancelled"
                        req.outcome = {"decision": "deny", "status": "rejected", "reason": exc.details.get("reason", exc.code)}
                        req.event.set()
                return dict(req.outcome or {"decision": "deny", "status": "rejected"})

        remaining = max(0.0, req.expires_at - time.time())
        settled = req.event.wait(timeout=remaining)
        with self._lock:
            if not settled and req.status == "pending":
                req.status = "expired"
                req.outcome = {"decision": "deny", "status": "expired", "reason": "expired"}
                req.event.set()
            return dict(req.outcome or {"decision": "deny", "status": "expired"})


_CONSENT_MANAGER = ScopeConsentManager()


def get_scope_consent_manager() -> ScopeConsentManager:
    return _CONSENT_MANAGER
