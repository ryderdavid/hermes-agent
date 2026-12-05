"""A worker thread's live activity, for clients that show a worker the way they show a main chat
(hermes-agent-1ag.13 / .14 / .15).

Every delegate child gets one ``WorkerActivity`` (``attach_worker_activity``, from ``_build_child_agent``). It
hooks the child's stable-id tool callbacks:

- ``tool_start_callback`` records the call as running, with its step (``agent.step_narration.current_step``)
  and its present-tense ``purpose``;
- ``tool_result_metadata_callback`` gives the tool row ``display_metadata.tool_step``, exactly as
  ``tui_gateway.tool_progress._prepare_tool_result_metadata`` does for a main session, so history projection
  (``_history_to_messages``) shows the worker's rows with ``purpose``, ``purpose_done`` and ``step``;
- ``tool_complete_callback`` (fired after the row is stored) drops the running call.

It also collects the model runs the worker's tool results report (``agent.model_runs``, hermes-agent-1ag.27):
the requested and the served model of each ``model_cli.py run``, for the thread's ``model_runs``.

It also holds the worker's model-generated ``title`` once the title thread has stored it (the child's
``_on_session_title``, which ``agent.title_generator.maybe_title_subagent`` calls). Display only:
nothing here reaches the child's model context, and a failure never reaches its run.
"""

from __future__ import annotations

import logging
import threading
import time
import weakref
from typing import Any, Callable, Optional

logger = logging.getLogger(__name__)

ATTR = "_worker_activity"


def _context(name: str, args: Any) -> str:
    try:
        from agent.display import build_tool_preview
        return build_tool_preview(name, args if isinstance(args, dict) else {}, max_len=80) or ""
    except Exception:
        return ""


class WorkerActivity:
    """One child's running calls, current step and generated title."""

    def __init__(self, agent: Any) -> None:
        try:
            ref = weakref.ref(agent)
            self._agent: Callable[[], Any] = ref
        except TypeError:  # test doubles that cannot be weakly referenced
            self._agent = lambda: agent
        self._lock = threading.Lock()
        self._running: dict[str, dict[str, Any]] = {}
        self._step_at: dict[str, float] = {}
        self._model_runs: list[dict[str, Any]] = []
        self.title: Optional[str] = None

    def step(self) -> Optional[dict]:
        from agent.step_narration import current_step
        return current_step(self._agent())

    def on_start(self, tool_call_id: Any, name: Any, args: Any) -> None:
        from agent.tool_activity import activity_fields
        name = str(name or "")
        entry: dict[str, Any] = {"tool_id": str(tool_call_id or ""), "name": name, "context": _context(name, args)}
        if isinstance(args, dict) and args:
            entry["args"] = dict(args)
        purpose = activity_fields(name, args).get("purpose")
        if purpose:
            entry["purpose"] = purpose
        if (step := self.step()) is not None:
            entry["step"] = step
        with self._lock:
            self._running[entry["tool_id"]] = entry
            if step is not None:
                self._step_at.setdefault(str(step.get("id")), time.time())

    def on_complete(self, tool_call_id: Any, *_: Any) -> None:
        with self._lock:
            self._running.pop(str(tool_call_id or ""), None)

    def result_metadata(self, tool_call_id: Any, *_: Any) -> dict:
        """``{"tool_step": step}`` for the call's stored row: the step it started in, else the current one."""
        with self._lock:
            entry = self._running.get(str(tool_call_id or ""))
        step = (entry or {}).get("step") or self.step()
        return {"tool_step": dict(step)} if step else {}

    def on_result(self, result: Any) -> None:
        """Keep the model runs a tool result reports (``model_cli.py run`` reports), once each."""
        from agent.model_runs import merge, runs_in_result
        if not isinstance(result, str) or "model_cli.run" not in result:
            return
        runs = runs_in_result(result)
        if runs:
            with self._lock:
                merge(self._model_runs, runs)

    def add_model_runs(self, runs: list[dict[str, Any]]) -> None:
        """Model runs reported outside tool results (an Antigravity ACP worker's own turns)."""
        from agent.model_runs import coerce_runs, merge
        if rows := coerce_runs(runs):
            with self._lock:
                merge(self._model_runs, rows)

    def model_runs(self) -> list[dict[str, Any]]:
        with self._lock:
            return [dict(r, **({"served": list(r["served"])} if r.get("served") else {})) for r in self._model_runs]

    def running_tools(self) -> list[dict[str, Any]]:
        """Calls started whose result is not stored yet, oldest first (copies)."""
        with self._lock:
            entries = list(self._running.values())
        return [{**e, **({"args": dict(e["args"])} if "args" in e else {}),
                 **({"step": dict(e["step"])} if "step" in e else {})} for e in entries]

    def on_title(self, title: Any, _source: Any = None) -> None:
        """The title thread stored the worker's model title: keep it here and on its registry record."""
        if not isinstance(title, str) or not title.strip():
            return
        self.title = title
        agent = self._agent()
        subagent_id = getattr(agent, "_subagent_id", None)
        if not subagent_id:
            return
        from tools.delegate_tool_registry import _active_subagents, _active_subagents_lock
        with _active_subagents_lock:
            record = _active_subagents.get(subagent_id)
            if record is not None and record.get("agent") is agent:
                record["title"] = title

    def live_fields(self, *, running: bool = True) -> dict[str, Any]:
        """``title`` and ``model_runs`` always (once there are any); ``step`` and ``running_purpose`` only while
        ``running``."""
        out: dict[str, Any] = {"title": self.title} if self.title else {}
        if runs := self.model_runs():
            out["model_runs"] = runs
        if running:
            if (step := self.step()) is not None:
                # ``at``: when the step's first call started (Unix seconds), so a client can tell a
                # stale sentence from a fresh one and show the running call's purpose instead (1ag.20).
                with self._lock:
                    at = self._step_at.get(str(step.get("id")))
                out["step"] = {**step, **({"at": at} if at is not None else {})}
            if purpose := self.running_purpose():
                out["running_purpose"] = purpose
        return out

    def running_purpose(self) -> Optional[str]:
        """Purpose of the newest running call that has one; None between calls."""
        with self._lock:
            entries = list(self._running.values())
        return next((e["purpose"] for e in reversed(entries) if e.get("purpose")), None)


def activity_of(agent: Any) -> Optional[WorkerActivity]:
    found = getattr(agent, ATTR, None) if agent is not None else None
    return found if isinstance(found, WorkerActivity) else None


def _chain(first: Callable[..., Any], then: Optional[Callable[..., Any]]) -> Callable[..., Any]:
    def call(*args: Any) -> Any:
        try:
            first(*args)
        except Exception:
            logger.debug("worker activity hook failed", exc_info=True)
        return then(*args) if then is not None else None
    return call


def attach_worker_activity(agent: Any) -> WorkerActivity:
    """Give ``agent`` (a delegate child) its ``WorkerActivity``; callbacks already set keep running after it."""
    existing = activity_of(agent)
    if existing is not None:
        return existing
    activity = WorkerActivity(agent)
    agent.tool_start_callback = _chain(activity.on_start, getattr(agent, "tool_start_callback", None))
    agent.tool_complete_callback = _chain(activity.on_complete, getattr(agent, "tool_complete_callback", None))
    previous = getattr(agent, "tool_result_metadata_callback", None)

    def result_metadata(tool_call_id: Any, name: Any, args: Any, result: Any) -> dict:
        merged = dict(previous(tool_call_id, name, args, result) or {}) if previous is not None else {}
        try:
            merged.update(activity.result_metadata(tool_call_id))
        except Exception:
            logger.debug("worker tool_step metadata failed", exc_info=True)
        try:
            activity.on_result(result)
        except Exception:
            logger.debug("worker model run scan failed", exc_info=True)
        return merged

    agent.tool_result_metadata_callback = result_metadata
    agent._on_session_title = _chain(activity.on_title, getattr(agent, "_on_session_title", None))
    setattr(agent, ATTR, activity)
    return activity
