"""Public, plugin-safe lifecycle API for delegated Hermes subagents: immutable contracts, not ``AIAgent``
objects. Plugins obtain it via ``PluginContext.subagent_lifecycle``."""

from __future__ import annotations

import contextvars
import dataclasses
import enum
import hashlib
import hmac
import json
import logging
import math
import secrets
import threading
import time
import contextlib
import weakref
from contextlib import contextmanager
from concurrent.futures import Future, TimeoutError
from typing import Any, Callable, Mapping, Optional

from agent.interrupt_compat import request_hard_interrupt

logger = logging.getLogger(__name__)

PUBLIC_CONTRACT_VERSION = 1
_MAX_GOAL_CHARS = 16_000
_MAX_CONTEXT_CHARS = 32_000
_MAX_METADATA_BYTES = 8_192
_MAX_RESULT_CHARS = 32_000
_TERMINAL_RETENTION_SECONDS = 3_600


class SubagentLifecycleError(ValueError):
    """A request cannot be safely accepted by the public lifecycle API."""


class SubagentState(str, enum.Enum):
    PENDING = "PENDING"
    STARTING = "STARTING"
    RUNNING = "RUNNING"
    SUCCEEDED = "SUCCEEDED"
    FAILED = "FAILED"
    INTERRUPTED = "INTERRUPTED"
    CANCEL_REQUESTED = "CANCEL_REQUESTED"
    CANCELLED = "CANCELLED"
    # Terminal: the launch deadline expired and the child has actually stopped (its run returned).
    EXPIRED = "EXPIRED"
    UNKNOWN = "UNKNOWN"


@dataclasses.dataclass(frozen=True)
class SubagentLaunchRequest:
    goal: str
    context: Optional[str] = None
    role: str = "leaf"
    model: Optional[str] = None
    provider: Optional[str] = None
    allowed_toolsets: Optional[tuple[str, ...]] = None
    blocked_tools: tuple[str, ...] = ()
    working_directory: Optional[str] = None
    parent_session_id: Optional[str] = None
    correlation_id: Optional[str] = None
    metadata: Mapping[str, Any] = dataclasses.field(default_factory=dict)
    timeout_seconds: Optional[float] = None
    # Trusted job data from the launching host/plugin (never from model tool arguments):
    # ``{"root", "revision", "required": [...], "optional": [...]}``. See ``_handoff_spec``.
    handoff_verification: Optional[Mapping[str, Any]] = None
    # Trusted job data: execution budget in seconds from launch. At expiry no new step starts; the
    # running child is stopped cooperatively at its next safe boundary. Unset means no deadline.
    deadline_seconds: Optional[float] = None


@dataclasses.dataclass(frozen=True)
class SubagentHandle:
    contract_version: int
    subagent_id: str
    parent_session_id: Optional[str]
    correlation_id: Optional[str]
    created_at: float
    provider: Optional[str]
    model: Optional[str]
    role: str
    depth: int
    capability: str

    def to_dict(self) -> dict[str, Any]:
        return dataclasses.asdict(self)

    @classmethod
    def from_dict(cls, value: Mapping[str, Any]) -> SubagentHandle:
        try:
            return cls(**dict(value))
        except (TypeError, ValueError) as exc:
            raise SubagentLifecycleError("Malformed subagent handle.") from exc


@dataclasses.dataclass(frozen=True)
class SubagentStatus:
    handle: SubagentHandle
    state: SubagentState
    updated_at: float
    diagnostic: Optional[str] = None


@dataclasses.dataclass(frozen=True)
class SubagentTerminalState:
    handle: SubagentHandle
    state: SubagentState
    completed: bool
    timed_out: bool = False
    diagnostic: Optional[str] = None


@dataclasses.dataclass(frozen=True)
class SubagentCancelResult:
    accepted: bool
    already_terminal: bool = False
    unknown_handle: bool = False
    unsupported: bool = False
    state: SubagentState = SubagentState.UNKNOWN


@dataclasses.dataclass(frozen=True)
class SubagentResult:
    handle: SubagentHandle
    terminal_state: SubagentState
    ready: bool
    summary: Optional[str] = None
    structured_payload: Optional[Mapping[str, Any]] = None
    started_at: Optional[float] = None
    completed_at: Optional[float] = None
    error_classification: Optional[str] = None
    error_message: Optional[str] = None
    usage_metadata: Mapping[str, Any] = dataclasses.field(default_factory=dict)
    tool_execution_summary: Mapping[str, Any] = dataclasses.field(default_factory=dict)
    # Set only when the launch named ``handoff_verification``: ``status`` is VERIFIED or UNVERIFIED.
    handoff: Optional[Mapping[str, Any]] = None
    # Set only when the launch named ``deadline_seconds``; see ``_deadline_payload``.
    deadline: Optional[Mapping[str, Any]] = None
    result_hash: Optional[str] = None


@dataclasses.dataclass(frozen=True)
class SubagentReconnectResult:
    connected: bool
    state: SubagentState
    diagnostic: Optional[str] = None


@dataclasses.dataclass
class _Record:
    handle: SubagentHandle
    state: SubagentState
    updated_at: float
    agent: Any = None
    future: Optional[Future] = None
    started_at: Optional[float] = None
    completed_at: Optional[float] = None
    result: Optional[SubagentResult] = None
    handoff_spec: Optional[tuple[str, Any, float]] = None
    deadline_seconds: Optional[float] = None
    deadline_at: Optional[float] = None
    deadline_expired_at: Optional[float] = None
    deadline_timer: Optional[threading.Timer] = None


@dataclasses.dataclass
class _Registry:
    """Thread-safe terminal-retention registry; never returns live records."""

    lock: threading.RLock = dataclasses.field(default_factory=threading.RLock)
    records: dict[str, _Record] = dataclasses.field(default_factory=dict)
    correlations: dict[tuple[Optional[str], str], str] = dataclasses.field(default_factory=dict)


_REGISTRY = _Registry()
from tools.daemon_pool import DaemonThreadPoolExecutor as _DaemonExecutor  # daemon: a wedged child never blocks exit
_EXECUTOR = _DaemonExecutor(max_workers=8, thread_name_prefix="hermes-lifecycle")
_SECRET = secrets.token_bytes(32)
_ACTIVE_PARENT_AGENT: contextvars.ContextVar[Any] = contextvars.ContextVar("hermes_subagent_lifecycle_parent", default=None)


@contextmanager
def bind_subagent_parent(parent_agent: Any):
    """Bind the host-owned parent for the current agent turn.

    Stored as a weakref: every asyncio Handle/Future scheduled from the turn
    (LSP reader loops, kernel pipes, ...) snapshots the Context, and those
    snapshots outlive the turn. A strong ref there pinned finished delegate
    children — each of which binds itself here for its own turn — in the
    parent process heap for the life of the background loop.
    """
    try:
        ref = weakref.ref(parent_agent)
    except TypeError:
        ref = lambda: parent_agent
    token = _ACTIVE_PARENT_AGENT.set(ref)
    try:
        yield
    finally:
        _ACTIVE_PARENT_AGENT.reset(token)


def get_active_subagent_parent() -> Any:
    """Return the parent bound to this execution context, if any."""
    ref = _ACTIVE_PARENT_AGENT.get()
    return ref() if ref is not None else None


def _opt_str(value: Any) -> bool:
    return value is None or isinstance(value, str)


def _session_id_of(agent: Any) -> Optional[str]:
    return str(getattr(agent, "session_id", "") or "") or None


def _clip(value: Any) -> Optional[str]:
    return str(value)[:_MAX_RESULT_CHARS] if value is not None else None


# Per-field shape check applied to a (possibly deserialized) handle before trusting it.
_HANDLE_FIELD_CHECKS: tuple[tuple[str, Callable[[Any], bool]], ...] = (
    ("contract_version", lambda v: type(v) is int and v == PUBLIC_CONTRACT_VERSION),
    ("subagent_id", lambda v: isinstance(v, str) and bool(v)),
    ("parent_session_id", _opt_str),
    ("correlation_id", _opt_str),
    ("created_at", lambda v: not isinstance(v, bool) and isinstance(v, (int, float)) and math.isfinite(v)),
    ("provider", _opt_str),
    ("model", _opt_str),
    ("role", lambda v: isinstance(v, str)),
    ("depth", lambda v: type(v) is int),
    ("capability", lambda v: isinstance(v, str)),
)

# Launch-request rejections in check order: (predicate, error). The type check leads so later predicates may
# dereference request fields.
_REQUEST_REJECTIONS: tuple[tuple[Callable[[Any], bool], str], ...] = (
    (lambda r: not isinstance(r, SubagentLaunchRequest) or not isinstance(r.goal, str) or not r.goal.strip() or len(r.goal) > _MAX_GOAL_CHARS,
     "goal must be a non-empty string of at most 16000 characters."),
    (lambda r: r.context is not None and (not isinstance(r.context, str) or len(r.context) > _MAX_CONTEXT_CHARS),
     "context must be a string of at most 32000 characters."),
    (lambda r: r.role not in {"leaf", "orchestrator"}, "role must be 'leaf' or 'orchestrator'."),
    (lambda r: r.provider is not None and (not isinstance(r.provider, str) or not r.provider.strip() or len(r.provider) > 64),
     "provider must be a non-empty string of at most 64 characters."),
    (lambda r: r.timeout_seconds is not None, "Per-launch timeout is not supported; configure delegation timeout explicitly."),
    (lambda r: r.working_directory is not None,
     "working_directory is not supported because Hermes delegates use isolated task environments."),
    (lambda r: bool(r.blocked_tools),
     "Per-tool blocking is not supported; use allowed_toolsets. Hermes always blocks unsafe child tools."),
)


_MAX_DEADLINE_SECONDS = 86_400.0
_DEADLINE_STOPPING = "DEADLINE_EXPIRED: stop requested; termination not yet confirmed"


def _deadline_seconds(value: Any) -> Optional[float]:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not 0 < value <= _MAX_DEADLINE_SECONDS:
        raise SubagentLifecycleError("deadline_seconds must be in (0, 86400].")
    return float(value)


def _deadline_payload(record: _Record, stopped_at: float) -> Optional[dict[str, Any]]:
    """Truthful deadline outcome: ``expired`` only once the deadline fired; ``stopped_at`` is when the run returned."""
    if record.deadline_seconds is None:
        return None
    return {"deadline_seconds": record.deadline_seconds, "deadline_at": record.deadline_at,
            "expired": record.deadline_expired_at is not None, "expired_at": record.deadline_expired_at,
            "stopped_at": stopped_at if record.deadline_expired_at is not None else None}


_HANDOFF_KEYS = frozenset({"root", "revision", "required", "optional", "check_timeout_seconds"})
_HANDOFF_CHECK_TIMEOUT = 300.0  # per required check; a wedged check fails the gate instead of stalling delivery


def _project_stop_reason(agent: Any, reason: str) -> None:
    """Attached Threads projection of a pending stop: stamp the child (its later roster row and
    ``subagent.complete`` read it) and its live roster row, if registered. ``status`` is untouched: the
    row stays ``running`` until the child's run actually returns."""
    if agent is None:
        return
    with contextlib.suppress(Exception):
        agent._lifecycle_stop_reason = reason
    with contextlib.suppress(Exception):
        from tools.delegate_tool_registry import _mark_subagent_stop_reason
        _mark_subagent_stop_reason(agent, reason)


def _check_names(value: Any, field: str, *, required: bool) -> tuple[str, ...]:
    if value is None and not required:
        return ()
    if isinstance(value, str) or not isinstance(value, (list, tuple)) or not all(isinstance(c, str) and c.strip() for c in value):
        raise SubagentLifecycleError(f"handoff_verification.{field} must be a list of non-empty command strings.")
    if required and not value:
        raise SubagentLifecycleError("handoff_verification.required must name at least one check.")
    return tuple(value)


def _handoff_spec(value: Any) -> Optional[tuple[str, Any, float]]:
    """``(root, HandoffContract, check_timeout)`` for a launch's trusted verification contract, or ``None`` when absent.

    The contract is job data supplied by the host or plugin that launches the worker; the model-facing
    ``delegate_task`` schema has no such field, so a model or chat user cannot inject check commands here.
    """
    if value is None:
        return None
    if not isinstance(value, Mapping):
        raise SubagentLifecycleError("handoff_verification must be a mapping.")
    unknown = set(value) - _HANDOFF_KEYS
    if unknown:
        raise SubagentLifecycleError(f"Unknown handoff_verification fields: {', '.join(sorted(map(str, unknown)))}.")
    root, revision = value.get("root"), value.get("revision")
    import os
    if not isinstance(root, str) or not os.path.isdir(root):
        raise SubagentLifecycleError("handoff_verification.root must be an existing directory.")
    if not isinstance(revision, str) or not revision.strip():
        raise SubagentLifecycleError("handoff_verification.revision must name the exact source revision.")
    timeout = value.get("check_timeout_seconds", _HANDOFF_CHECK_TIMEOUT)
    if isinstance(timeout, bool) or not isinstance(timeout, (int, float)) or not 0 < timeout <= 600:
        raise SubagentLifecycleError("handoff_verification.check_timeout_seconds must be in (0, 600].")
    from agent.verify.handoff import HandoffContract
    return root, HandoffContract(
        revision=revision.strip(), required=_check_names(value.get("required"), "required", required=True),
        optional=_check_names(value.get("optional"), "optional", required=False),
    ), float(timeout)


def _gate_worker_handoff(spec: tuple[str, Any, float], worker_status: str, session_id: Optional[str]) -> dict[str, Any]:
    """VERIFIED only when the worker completed and every required check passed at the exact revision.

    Optional checks are reported pending and never run or awaited; a gate error reports UNVERIFIED rather
    than raising, so the worker's own result is always delivered.
    """
    root, contract, check_timeout = spec
    payload: dict[str, Any] = {"revision": contract.revision, "required": list(contract.required),
                               "pending_optional": list(contract.optional)}
    if worker_status != "completed":
        return {**payload, "status": "UNVERIFIED", "reason": f"worker did not complete (status: {worker_status})"}
    try:
        from agent.verify.handoff import gate_handoff
        decision = gate_handoff(root, contract, session_id=session_id, phase_timeout=check_timeout)
    except Exception as exc:  # the gate must never hide the worker result
        logger.debug("Attached worker handoff gate failed", exc_info=True)
        return {**payload, "status": "UNVERIFIED", "reason": f"handoff gate error: {type(exc).__name__}: {exc}"}
    return {**payload, "status": "VERIFIED" if decision.allowed else "UNVERIFIED", "reason": _clip(decision.reason),
            "verified_revision": decision.revision if decision.allowed else None}


def _handle_is_well_formed(handle: Any) -> bool:
    return isinstance(handle, SubagentHandle) and all(check(getattr(handle, field)) for field, check in _HANDLE_FIELD_CHECKS)


def _coerce_request(request: Any) -> SubagentLaunchRequest:
    if isinstance(request, SubagentLaunchRequest):
        return request
    if not isinstance(request, Mapping):
        raise SubagentLifecycleError("request must be a SubagentLaunchRequest or a mapping of its fields.")
    values = dict(request)
    unknown = set(values) - {field.name for field in dataclasses.fields(SubagentLaunchRequest)}
    if unknown:
        raise SubagentLifecycleError(f"Unknown request fields: {', '.join(sorted(map(str, unknown)))}.")
    for name in ("allowed_toolsets", "blocked_tools"):
        if isinstance(values.get(name), list):
            values[name] = tuple(values[name])
    try:
        return SubagentLaunchRequest(**values)
    except TypeError as exc:
        raise SubagentLifecycleError(f"Malformed subagent launch request: {exc}") from exc


def _coerce_handle(handle: Any) -> Optional[SubagentHandle]:
    if isinstance(handle, SubagentHandle):
        return handle
    if isinstance(handle, Mapping):
        try:
            return SubagentHandle.from_dict(handle)
        except SubagentLifecycleError:
            return None
    return None


class SubagentLifecycleService:
    """Stable public service behind :attr:`PluginContext.subagent_lifecycle`. Children run in-process only;
    completed results stay until process exit; ``reconnect`` reports that a serialized handle cannot
    reconnect after a restart instead of launching work again."""

    def __init__(self, parent_agent_resolver: Callable[[], Any]) -> None:
        self._parent_agent_resolver = parent_agent_resolver

    def launch(self, request: SubagentLaunchRequest | Mapping[str, Any]) -> SubagentHandle:
        parent = self._parent_agent_resolver()
        if parent is None:
            raise SubagentLifecycleError("No active Hermes parent session is available.")
        request = _coerce_request(request)
        self._validate_request(request, parent)
        handoff_spec = _handoff_spec(request.handoff_verification)
        deadline_seconds = _deadline_seconds(request.deadline_seconds)
        parent_session_id = _session_id_of(parent)
        if request.parent_session_id and request.parent_session_id != parent_session_id:
            raise SubagentLifecycleError("parent_session_id does not match the active session.")
        correlation_key = (parent_session_id, request.correlation_id or "")
        with _REGISTRY.lock:
            self._cleanup_locked()
            if request.correlation_id and correlation_key in _REGISTRY.correlations:
                raise SubagentLifecycleError("Duplicate correlation_id for this parent session.")
        # Lazy: delegate construction stays internal, plugins never import private delegation helpers.
        from tools.delegate_tool import (
            _build_child_preserving_parent_tools, _credential_overrides, _load_config, _resolve_delegation_credentials,
            DEFAULT_MAX_ITERATIONS,
        )
        # Routing precedence: request.provider > delegation config > parent.
        routing_cfg = {"provider": request.provider, "model": request.model or ""} if request.provider is not None else _load_config()
        try:
            creds = _resolve_delegation_credentials(routing_cfg, parent)
        except ValueError as exc:
            raise SubagentLifecycleError(str(exc)) from exc
        child = _build_child_preserving_parent_tools(
            task_index=0, goal=request.goal, context=request.context,
            toolsets=list(request.allowed_toolsets) if request.allowed_toolsets else None,
            model=request.model or creds["model"], max_iterations=DEFAULT_MAX_ITERATIONS,
            task_count=1, parent_agent=parent, role=request.role, **_credential_overrides(creds, routing_cfg),
        )
        subagent_id = str(getattr(child, "_subagent_id", "") or "")
        if not subagent_id:
            raise SubagentLifecycleError("Hermes failed to assign a child identity.")
        created = time.time()
        handle = SubagentHandle(
            PUBLIC_CONTRACT_VERSION, subagent_id, parent_session_id, request.correlation_id, created,
            getattr(child, "provider", None), getattr(child, "model", None), getattr(child, "_delegate_role", request.role),
            int(getattr(child, "_delegate_depth", 1) or 1), self._capability(subagent_id, parent_session_id, created),
        )
        record = _Record(handle, SubagentState.PENDING, created, agent=child, handoff_spec=handoff_spec)
        with _REGISTRY.lock:
            _REGISTRY.records[subagent_id] = record
            if request.correlation_id:
                _REGISTRY.correlations[correlation_key] = subagent_id
        if deadline_seconds is not None:
            # The budget covers queueing too: a launch still waiting for a pool slot at expiry never starts.
            record.deadline_seconds, record.deadline_at = deadline_seconds, created + deadline_seconds
            timer = threading.Timer(deadline_seconds, self._expire, args=(record,))
            timer.daemon = True
            record.deadline_timer = timer
            timer.start()
        record.future = _EXECUTOR.submit(self._run, record, request.goal, parent)
        return handle

    def status(self, handle: SubagentHandle | Mapping[str, Any]) -> SubagentStatus:
        record = self._record(handle)
        if record is None:
            return SubagentStatus(handle, SubagentState.UNKNOWN, time.time(), "UNKNOWN_HANDLE")
        with _REGISTRY.lock:
            stopping = record.deadline_expired_at is not None and record.result is None
            return SubagentStatus(record.handle, record.state, record.updated_at, _DEADLINE_STOPPING if stopping else None)

    def wait(self, handle: SubagentHandle | Mapping[str, Any], *, timeout_seconds: Optional[float] = None) -> SubagentTerminalState:
        record = self._record(handle)
        if record is None:
            return SubagentTerminalState(handle, SubagentState.UNKNOWN, True, diagnostic="UNKNOWN_HANDLE")
        try:
            if record.future is not None:
                record.future.result(timeout=timeout_seconds)
        except TimeoutError:
            return SubagentTerminalState(record.handle, record.state, False, True)
        except Exception:
            pass
        with _REGISTRY.lock:
            return SubagentTerminalState(record.handle, record.state, record.result is not None)

    def cancel(self, handle: SubagentHandle | Mapping[str, Any], *, reason: str) -> SubagentCancelResult:
        record = self._record(handle)
        if record is None:
            return SubagentCancelResult(False, unknown_handle=True)
        with _REGISTRY.lock:
            if record.result is not None:
                return SubagentCancelResult(False, already_terminal=True, state=record.state)
            agent = record.agent
            record.state = SubagentState.CANCEL_REQUESTED
            record.updated_at = time.time()
            expired = record.deadline_expired_at is not None
        if not expired:
            _project_stop_reason(agent, "cancel_requested")
        accepted = False
        if agent is not None:
            with contextlib.suppress(Exception):
                accepted = request_hard_interrupt(
                    agent, f"Lifecycle cancellation requested: {reason[:500]}", tool_reason="subagent cancellation requested",
                )
        return SubagentCancelResult(bool(accepted), unsupported=not accepted, state=SubagentState.CANCEL_REQUESTED)

    def result(self, handle: SubagentHandle | Mapping[str, Any]) -> SubagentResult:
        record = self._record(handle)
        if record is None:
            return SubagentResult(handle, SubagentState.UNKNOWN, False, error_classification="UNKNOWN_HANDLE")
        with _REGISTRY.lock:
            return record.result or SubagentResult(record.handle, record.state, False, error_classification="NOT_READY")

    def reconnect(self, handle: SubagentHandle | Mapping[str, Any]) -> SubagentReconnectResult:
        record = self._record(handle)
        if record is None:
            return SubagentReconnectResult(False, SubagentState.UNKNOWN, "RECONNECT_UNAVAILABLE")
        with _REGISTRY.lock:
            return SubagentReconnectResult(True, record.state)

    def steer(self, handle: SubagentHandle | Mapping[str, Any], text: str) -> bool:
        """Queue text for the child's next iteration boundary while it accepts steering."""
        record = self._record(handle)
        if record is None or not isinstance(text, str) or not text.strip():
            return False
        with _REGISTRY.lock:
            if record.result is not None:
                return False
        from tools.delegate_tool_registry import steer_subagent
        return steer_subagent(record.handle.subagent_id, text.strip())

    def _record(self, handle: SubagentHandle | Mapping[str, Any]) -> Optional[_Record]:
        """Registry record for a well-formed, capability-verified handle owned by the active parent."""
        handle = _coerce_handle(handle)
        if not _handle_is_well_formed(handle):
            return None
        expected = self._capability(handle.subagent_id, handle.parent_session_id, handle.created_at)
        if not hmac.compare_digest(handle.capability, expected):
            return None
        if _session_id_of(self._parent_agent_resolver()) != handle.parent_session_id:
            return None
        with _REGISTRY.lock:
            return _REGISTRY.records.get(handle.subagent_id)

    @staticmethod
    def _cleanup_locked() -> None:
        """Retain terminal snapshots for a bounded period, never live work."""
        cutoff = time.time() - _TERMINAL_RETENTION_SECONDS
        expired = [
            sid for sid, record in _REGISTRY.records.items()
            if record.result is not None and record.completed_at is not None and record.completed_at < cutoff
        ]
        for subagent_id in expired:
            handle = _REGISTRY.records.pop(subagent_id).handle
            if handle.correlation_id:
                _REGISTRY.correlations.pop((handle.parent_session_id, handle.correlation_id), None)

    @staticmethod
    def _expire(record: _Record) -> None:
        """Deadline fired: block new steps and request a cooperative stop through the existing cancellation path.

        The state becomes CANCEL_REQUESTED (stopping), never a terminal state: termination is confirmed only when
        the child's run actually returns. No process is killed here and no global limit is touched.
        """
        with _REGISTRY.lock:
            if record.result is not None or record.deadline_expired_at is not None:
                return
            record.deadline_expired_at = record.updated_at = time.time()
            record.state = SubagentState.CANCEL_REQUESTED
            agent = record.agent
        # Expiry outranks a prior cancel request, exactly as ``_run`` classifies the terminal state.
        _project_stop_reason(agent, "deadline_expired")
        if agent is not None:
            with contextlib.suppress(Exception):
                request_hard_interrupt(agent, "Lifecycle deadline expired; stop at the next safe boundary.",
                                       tool_reason="subagent deadline expired")

    def _run(self, record: _Record, goal: str, parent: Any) -> None:
        with _REGISTRY.lock:
            expired_before_start = record.deadline_expired_at is not None
            if record.state is not SubagentState.CANCEL_REQUESTED:
                record.state = SubagentState.RUNNING
            record.started_at = record.updated_at = time.time()
        if expired_before_start:
            self._finish(record, SubagentState.EXPIRED, dict(
                error_classification="DEADLINE_EXPIRED", error_message="Deadline expired before the worker started."))
            return
        try:
            from tools.delegate_tool import _run_child_lifecycle
            raw = _run_child_lifecycle(0, goal, record.agent, parent)
            is_dict = isinstance(raw, dict)
            raw = raw if is_dict else {}
            status = str(raw.get("status", "error"))
            with _REGISTRY.lock:
                expired = record.deadline_expired_at is not None
            if status == "interrupted" and expired:
                state = SubagentState.EXPIRED
            elif status == "interrupted":
                state = SubagentState.CANCELLED if record.state == SubagentState.CANCEL_REQUESTED else SubagentState.INTERRUPTED
            else:
                state = SubagentState.SUCCEEDED if status == "completed" else SubagentState.FAILED
            fields: dict[str, Any] = dict(
                # Partial work is preserved: the child's last summary rides through expiry unchanged.
                summary=_clip(raw.get("summary")), error_message=_clip(raw.get("error") or None),
                error_classification=None if state == SubagentState.SUCCEEDED
                else "DEADLINE_EXPIRED" if state == SubagentState.EXPIRED else status.upper(),
                usage_metadata={"api_calls": raw.get("api_calls", 0)} if is_dict else {},
                tool_execution_summary={"duration_seconds": raw.get("duration_seconds", 0)} if is_dict else {},
            )
        except Exception as exc:
            state = SubagentState.FAILED
            fields = dict(error_classification=type(exc).__name__, error_message=_clip(exc))
        self._finish(record, state, fields)

    @staticmethod
    def _finish(record: _Record, state: SubagentState, fields: dict[str, Any]) -> None:
        if record.deadline_timer is not None:
            record.deadline_timer.cancel()
        completed_at = time.time()
        with _REGISTRY.lock:
            deadline = _deadline_payload(record, completed_at)
        if deadline is not None:
            fields["deadline"] = deadline
        if record.handoff_spec is not None:
            # The worker's terminal state and summary stand; the handoff verdict rides beside them.
            fields["handoff"] = _gate_worker_handoff(
                record.handoff_spec, "completed" if state == SubagentState.SUCCEEDED else state.value.lower(),
                record.handle.parent_session_id,
            )
        result = SubagentResult(record.handle, state, True, started_at=record.started_at, completed_at=completed_at, **fields)
        payload = dataclasses.asdict(result)
        payload.pop("result_hash", None)
        result = dataclasses.replace(result, result_hash=hashlib.sha256(json.dumps(payload, sort_keys=True, default=str).encode()).hexdigest())
        with _REGISTRY.lock:
            record.agent, record.result, record.state = None, result, result.terminal_state
            record.completed_at = record.updated_at = result.completed_at

    @staticmethod
    def _capability(subagent_id: str, parent_session_id: Optional[str], created_at: float) -> str:
        value = f"{subagent_id}|{parent_session_id or ''}|{created_at:.6f}".encode()
        return hmac.new(_SECRET, value, hashlib.sha256).hexdigest()

    @staticmethod
    def _validate_request(request: SubagentLaunchRequest, parent: Any) -> None:
        for rejected, message in _REQUEST_REJECTIONS:
            if rejected(request):
                raise SubagentLifecycleError(message)
        try:
            metadata_bytes = len(json.dumps(dict(request.metadata), sort_keys=True).encode())
        except (TypeError, ValueError) as exc:
            raise SubagentLifecycleError("metadata must be JSON-serializable.") from exc
        if metadata_bytes > _MAX_METADATA_BYTES:
            raise SubagentLifecycleError("metadata exceeds 8192 bytes.")
        if not request.allowed_toolsets:
            return
        # Plugin and registry-alias toolsets count as known, as they do for delegate_task.
        from toolsets import validate_toolset
        unknown = {name for name in request.allowed_toolsets if not validate_toolset(name)}
        if unknown:
            raise SubagentLifecycleError(f"Unknown toolsets: {', '.join(sorted(unknown))}.")
        enabled = getattr(parent, "enabled_toolsets", None)
        if enabled is not None and not set(request.allowed_toolsets).issubset(set(enabled)):
            raise SubagentLifecycleError("Requested toolsets would broaden parent permissions.")
