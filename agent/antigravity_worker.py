"""Antigravity worker state shared by the turn runtime, delegation and the Threads controls.

An :class:`AntigravityWorker` is attached to a delegated child (``child._antigravity_worker``) whose
``api_mode`` is ``antigravity_acp``, or to a chat agent on provider ``antigravity`` (``chat_session_key`` set,
no ``subagent_id``: openspec gemini-chat-routes GR2/GR3). It holds the resolved settings, the requested model and
effort, and the live :class:`AntigravitySession`. This module also owns the per-process bookkeeping every worker
goes through: the live-worker cap (threads) and the chat cap counted apart from it, the bounded idle maps that
keep a finished worker's ACP session open for a follow-up (by ``subagent_id``) or for the chat's next turn (by
session key), and the one ``close_worker`` path used by stop, session close, idle expiry and shutdown.
"""

from __future__ import annotations

import contextlib
import threading
import time
from dataclasses import dataclass, field
from typing import Any, Optional

from agent.transports.antigravity_acp import AntigravityWorkerError
from agent.transports.antigravity_acp_options import Requested


@dataclass
class AntigravityWorker:
    settings: Any
    executable: str
    agent_version: Optional[str]
    cwd: str
    model: Requested
    effort: Requested
    first_prompt: str
    owner_home: Optional[str] = None
    subagent_id: Optional[str] = None
    goal: str = ""
    owner_session_key: Optional[str] = None
    session: Any = None
    child: Any = field(default=None, repr=False)  # the delegated child this worker serves (registry identity)
    prompted: bool = False
    state: str = "starting"
    # The latest plan the ACP session reported (``[{"status", "text"}]``, as reported); None until it reports one.
    plan: Optional[list[dict[str, str]]] = None
    # The surfaces MCP bridge its ACP session was offered (agent/transports/surface_mcp_bridge.py), or None.
    surface_bridge: Any = None
    # A chat's own worker (gemini-chat-routes): the Hermes session key it serves; None for a thread.
    chat_session_key: Optional[str] = None
    # Chat only: the re-seed text the next new session's first prompt starts with (GR4), or None.
    seed: Optional[str] = None
    # Chat only: ``providers.antigravity.max_chat_sessions`` when it was attached.
    chat_cap: int = 3
    _lock: threading.Lock = field(default_factory=threading.Lock, repr=False)

    @property
    def is_chat(self) -> bool:
        return bool(self.chat_session_key) and not self.subagent_id

    def next_prompt(self, user_message: Any) -> str:
        """A thread's first turn sends the task (goal + context), a follow-up the user's text. A chat sends the
        user's text, after the re-seed history when a fresh session starts with one."""
        if self.is_chat:
            text, seed, self.seed = _plain_text(user_message), self.seed, None
            self.prompted = True
            return f"{seed}\n\n{text}" if seed else text
        if not self.prompted:
            self.prompted = True
            return self.first_prompt
        return _plain_text(user_message)

    def provenance(self) -> dict[str, Any]:
        if self.session is not None:
            return self.session.provenance()
        return {"kind": "external", "agent": "antigravity", "agent_version": self.agent_version,
                "protocol_version": None, "acp_session_id": None}

    @property
    def worker_state(self) -> str:
        return self.session.state if self.session is not None else self.state

    @property
    def accepting_steer(self) -> bool:
        return bool(self.session is not None and self.session.accepting_steer)


def _plain_text(message: Any) -> str:
    if isinstance(message, str):
        return message
    if isinstance(message, list):  # multimodal parts: only text reaches the worker
        return "\n".join(str(p.get("text") or "") for p in message if isinstance(p, dict) and p.get("type") == "text")
    return str(message or "")


def task_prompt(goal: str, context: Optional[str]) -> str:
    """The worker's first prompt: the task goal and its supplied context, nothing else."""
    goal = str(goal or "").strip()
    context = str(context or "").strip()
    return f"{goal}\n\nContext:\n{context}" if context else goal


# -- live cap -----------------------------------------------------------------------------------------

_live: set[int] = set()
_live_lock = threading.Lock()


_orphans_reaped = False


def reap_orphans_once() -> None:
    """Reap crash-orphaned ``agy acp`` processes recorded by a previous Hermes process (once per process)."""
    global _orphans_reaped
    if _orphans_reaped:
        return
    _orphans_reaped = True
    from agent.transports.antigravity_acp_session import reap_orphan_records
    with contextlib.suppress(Exception):
        reap_orphan_records()


def acquire_slot(worker: AntigravityWorker, chat_cap: Optional[int] = None) -> None:
    """Count ``worker`` against ``max_workers`` (a chat: against the chat cap); refuse (no process started)
    when the cap is reached."""
    reap_orphans_once()
    if worker.is_chat:
        _acquire_chat_slot(worker, int(chat_cap or worker.chat_cap or 3))
        return
    cap = int(worker.settings.max_workers)
    with _live_lock:
        if id(worker) in _live:
            return
        if len(_live) >= cap:
            raise AntigravityWorkerError("availability", (
                f"The Antigravity worker cap is reached ({len(_live)} of max_workers={cap} live). Wait for a "
                f"worker to finish, or raise delegation.external_workers.antigravity.max_workers."))
        _live.add(id(worker))


def release_slot(worker: AntigravityWorker) -> None:
    with _live_lock:
        _live.discard(id(worker))
    with _chat_lock:
        _chat_live.discard(id(worker))
        if worker.chat_session_key and _chats.get(worker.chat_session_key) is worker:
            _chats.pop(worker.chat_session_key, None)
            _chat_idle_since.pop(worker.chat_session_key, None)


def live_worker_count() -> int:
    with _live_lock:
        return len(_live)


# -- idle map (same-session follow-up) ----------------------------------------------------------------

@dataclass
class _Idle:
    worker: AntigravityWorker
    expires_at: float


_idle: dict[str, _Idle] = {}
_idle_lock = threading.Lock()
_ended: dict[str, str] = {}  # subagent_id -> why its session ended (bounded)
_MAX_ENDED = 256


def close_worker(worker: AntigravityWorker, reason: str) -> None:
    """The one teardown path: stop, session close or reset, idle expiry and shutdown all end here."""
    if worker.is_chat:
        with _chat_lock:
            _chat_ended[worker.chat_session_key] = reason
            while len(_chat_ended) > _MAX_ENDED:
                _chat_ended.pop(next(iter(_chat_ended)))
    with _idle_lock:
        if worker.subagent_id and _idle.get(worker.subagent_id, _Idle(worker, 0)).worker is worker:
            _idle.pop(worker.subagent_id, None)
        if worker.subagent_id:
            _ended[worker.subagent_id] = reason
            while len(_ended) > _MAX_ENDED:
                _ended.pop(next(iter(_ended)))
    if worker.session is not None:
        with contextlib.suppress(Exception):
            worker.session.close(reason)
    if worker.surface_bridge is not None:
        with contextlib.suppress(Exception):
            worker.surface_bridge.close()
        worker.surface_bridge = None
    worker.state = "terminal"
    release_slot(worker)
    if worker.subagent_id and worker.child is not None:
        from tools.delegate_tool_registry import drop_idle_record
        drop_idle_record(worker.subagent_id, worker.child)


def park_idle(worker: AntigravityWorker) -> None:
    """Keep a finished worker's session open for ``idle_timeout_seconds`` so a follow-up reaches it. A chat's
    worker stays under its session key, its idle clock started at the end of this turn."""
    if worker.is_chat:
        with _chat_lock:
            if _chats.get(worker.chat_session_key) is worker:
                _chat_idle_since[worker.chat_session_key] = time.monotonic()
        worker.state = "idle"
        _ensure_reaper()
        return
    if not worker.subagent_id:
        close_worker(worker, "finished")
        return
    with _idle_lock:
        _idle[worker.subagent_id] = _Idle(worker, time.monotonic() + float(worker.settings.idle_timeout_seconds))
    _ensure_reaper()


def claim_idle(subagent_id: str, owner_session_key: Optional[str]) -> AntigravityWorker:
    """Take an idle worker for a follow-up (owner-checked). Raises when its session has ended."""
    expire_idle()
    with _idle_lock:
        entry = _idle.get(subagent_id)
        if entry is None:
            reason = _ended.get(subagent_id, "not found")
            raise AntigravityWorkerError("turn", (
                f"The Antigravity worker session ended ({reason}); a follow-up cannot reach it and no new "
                "session or history replay was started. Delegate a new Antigravity task instead."))
        if entry.worker.owner_session_key and owner_session_key != entry.worker.owner_session_key:
            raise PermissionError("subagent is not owned by this session")
        _idle.pop(subagent_id)
    return entry.worker


def _thread_marker(subagent_id: str):
    from pathlib import Path

    from hermes_constants import get_hermes_home
    safe = "".join(c for c in subagent_id if c.isalnum() or c in "-_")[:80]
    return Path(get_hermes_home()) / "cache" / "external-workers" / "threads" / safe


def mark_thread(subagent_id: Optional[str]) -> None:
    """Record that ``subagent_id`` is an Antigravity thread, so a follow-up after a Hermes restart is refused
    instead of being replayed onto another route."""
    if not subagent_id:
        return
    marker = _thread_marker(subagent_id)
    with contextlib.suppress(OSError):
        marker.parent.mkdir(parents=True, exist_ok=True)
        marker.write_text("antigravity", encoding="utf-8")


def ended_reason(subagent_id: str) -> Optional[str]:
    """Why ``subagent_id``'s worker session ended (None: not an Antigravity thread)."""
    with _idle_lock:
        reason = _ended.get(subagent_id)
        idle = subagent_id in _idle
    if reason or idle:
        return reason
    return "Hermes restarted; ACP sessions are not resumed" if _thread_marker(subagent_id).exists() else None


def idle_worker(subagent_id: str) -> Optional[AntigravityWorker]:
    with _idle_lock:
        entry = _idle.get(subagent_id)
    return entry.worker if entry else None


def list_idle_workers() -> list[AntigravityWorker]:
    expire_idle()
    with _idle_lock:
        return [e.worker for e in _idle.values()]


def expire_idle(now: Optional[float] = None) -> list[str]:
    now = time.monotonic() if now is None else now
    with _idle_lock:
        expired = [(sid, e.worker) for sid, e in _idle.items() if e.expires_at <= now]
    with _chat_lock:
        expired += [(key, _chats[key]) for key, since in _chat_idle_since.items()
                    if key in _chats and since + float(_chats[key].settings.idle_timeout_seconds) <= now]
    for _sid, worker in expired:
        close_worker(worker, "idle_expired")
    return [sid for sid, _ in expired]


def close_owner_workers(owner_session_key: str, reason: str = "session_closed") -> int:
    with _idle_lock:
        owned = [e.worker for e in _idle.values() if e.worker.owner_session_key == owner_session_key]
    for worker in owned:
        close_worker(worker, reason)
    return len(owned)


def close_all_workers(reason: str = "shutdown") -> int:
    with _idle_lock:
        workers = [e.worker for e in _idle.values()]
    with _chat_lock:
        workers += list(_chats.values())
    for worker in workers:
        close_worker(worker, reason)
    return len(workers)


# -- chat holder (gemini-chat-routes GR3) ------------------------------------------------------------
# One worker per Hermes chat, keyed by session key, alive from the chat's first Antigravity turn until it
# idles past ``idle_timeout_seconds``, the chat closes or switches provider, the gateway stops, or the chat
# cap needs its slot. Only the end of a turn moves its idle clock (a reconnecting viewer does not).

_chats: dict[str, AntigravityWorker] = {}
_chat_idle_since: dict[str, float] = {}  # session key -> when its last turn ended (absent: in a turn)
_chat_ended: dict[str, str] = {}  # session key -> why its last session ended (bounded)
_chat_lock = threading.Lock()
CHAT_SLOTS_BUSY = "All Antigravity chat slots are busy"


def chat_worker(session_key: str) -> Optional[AntigravityWorker]:
    """The chat's live worker (its session may still be starting), or None."""
    with _chat_lock:
        return _chats.get(session_key)


def chat_ended_reason(session_key: str) -> Optional[str]:
    with _chat_lock:
        return _chat_ended.get(session_key)


def register_chat(worker: AntigravityWorker) -> AntigravityWorker:
    """Hold ``worker`` for its chat; an existing live worker for the same chat wins (and is returned)."""
    with _chat_lock:
        held = _chats.get(worker.chat_session_key or "")
        if held is not None and held.state != "terminal":
            return held
        _chats[worker.chat_session_key] = worker
        _chat_idle_since[worker.chat_session_key] = time.monotonic()
    _ensure_reaper()
    return worker


def begin_chat_turn(worker: AntigravityWorker) -> None:
    """A turn started: the session is busy (never closed for the cap) and its idle clock stops."""
    with _chat_lock:
        if _chats.get(worker.chat_session_key or "") is worker:
            _chat_idle_since.pop(worker.chat_session_key, None)


def _chat_busy(worker: AntigravityWorker) -> bool:
    return worker.chat_session_key not in _chat_idle_since or (
        worker.session is not None and worker.session.state in ("active", "waiting"))


_chat_live: set[int] = set()


def _acquire_chat_slot(worker: AntigravityWorker, cap: int) -> None:
    """Count a chat's session against the chat cap; at the cap, close the session idle the longest (never one
    in a turn or waiting on an approval or form). Every slot busy: refuse, nothing queued."""
    while True:
        with _chat_lock:
            if id(worker) in _chat_live:
                return
            live = [w for w in _chats.values() if id(w) in _chat_live]
            if len(live) < cap:
                _chat_live.add(id(worker))
                return
            idle = sorted((w for w in live if w is not worker and not _chat_busy(w)),
                          key=lambda w: _chat_idle_since.get(w.chat_session_key or "", 0.0))
        if not idle:
            raise AntigravityWorkerError("availability", (
                f"{CHAT_SLOTS_BUSY} ({len(live)} of {cap} in use). Wait for one to finish, or raise "
                "providers.antigravity.max_chat_sessions."))
        close_worker(idle[0], "cap_evicted")


def close_chat(session_key: str, reason: str) -> bool:
    """Close the chat's session (chat closed or deleted, provider switch). False when it had none."""
    worker = chat_worker(session_key)
    if worker is None:
        return False
    close_worker(worker, reason)
    return True


def live_chat_count() -> int:
    with _chat_lock:
        return sum(1 for w in _chats.values() if id(w) in _chat_live)


_reaper: Optional[threading.Thread] = None


def _ensure_reaper() -> None:
    global _reaper
    if _reaper is not None and _reaper.is_alive():
        return

    def loop() -> None:
        while True:
            with _idle_lock:
                deadlines = [e.expires_at for e in _idle.values()]
            with _chat_lock:
                deadlines += [since + float(_chats[key].settings.idle_timeout_seconds)
                              for key, since in _chat_idle_since.items() if key in _chats]
            if not deadlines and not _chats:
                return
            soonest = min(deadlines) if deadlines else time.monotonic() + 5.0
            threading.Event().wait(max(0.05, min(5.0, soonest - time.monotonic())))
            expire_idle()
    _reaper = threading.Thread(target=loop, daemon=True, name="antigravity-idle-reaper")
    _reaper.start()
