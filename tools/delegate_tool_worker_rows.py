"""Roster projection and controls for a thread's runtime (``worker_state`` / ``runtime`` on ``subagent.list``).

Read from the live child at list time, so the row follows observed runtime events: an external worker's
state comes from its ACP session (starting → active ⇄ waiting → idle → terminal), its ``model`` is the
server-reported id (absent while starting, never a placeholder), and ``accepting_steer`` is true only for
a verified agy version. A native child carries ``runtime.kind = "hermes"`` with its effort provenance.
No ACP code runs here; the gateway surfaces import only this module.
"""

from __future__ import annotations

from typing import Any, Optional


def external_worker_of(agent: Any) -> Optional[Any]:
    from agent.antigravity_worker import AntigravityWorker
    worker = getattr(agent, "_antigravity_worker", None) if agent is not None else None
    return worker if isinstance(worker, AntigravityWorker) else None


def _native_runtime(agent: Any) -> Optional[dict[str, Any]]:
    model = getattr(agent, "model", None)
    if not isinstance(model, str):
        return None
    explicit = getattr(agent, "_delegate_effort", None)
    if isinstance(explicit, dict):
        effort = dict(explicit)
    else:
        reasoning = getattr(agent, "reasoning_config", None)
        value = None
        if isinstance(reasoning, dict):
            value = reasoning.get("effort") if reasoning.get("enabled", True) else "none"
        # A default the runtime never reported is not a confirmed setting.
        effort = {"requested": None, "value": value if isinstance(value, str) else None,
                  "source": "route_default", "state": "default"}
    return {"kind": "hermes", "model": {"requested": None, "value": model, "source": "route", "confirmed": False},
            "effort": effort}


def worker_row_fields(record: dict[str, Any]) -> dict[str, Any]:
    """Overrides for one roster row: ``worker_state``, ``runtime``, ``model`` and ``accepting_steer`` for an
    external worker; ``runtime`` for a native child; ``{}`` when nothing is known."""
    agent = record.get("agent")
    worker = external_worker_of(agent)
    if worker is None:
        runtime = _native_runtime(agent) if agent is not None else None
        return {"runtime": runtime} if runtime else {}
    runtime = worker.provenance()
    state = worker.worker_state
    if record.get("status") in ("error", "failed", "timeout", "interrupted"):
        state = "terminal"
    return {"worker_state": state, "runtime": runtime, "model": (runtime.get("model") or {}).get("value"),
            "accepting_steer": worker.accepting_steer}


def publish_runtime_identity(agent: Any, worker: Any) -> None:
    """Publish the worker's server-reported model and thinking level once the ACP session holds them: the
    child's ``model`` / ``reasoning_config`` (result entry and route report), the ``model`` stamped on every
    relayed ``subagent.*`` event, the registry row, the live manifest and the child's stored session row
    (thread replay). Values come only from ``session/new`` / ``session/set_config_option`` replies; nothing
    requested or inherited is written, and an absent value clears the inherited one."""
    runtime = worker.provenance()
    model = (runtime.get("model") or {}).get("value")
    effort = (runtime.get("effort") or {}).get("value")
    reasoning = {"enabled": True, "effort": effort} if isinstance(effort, str) and effort else None
    agent.model = model if isinstance(model, str) and model else None
    agent.reasoning_config = reasoning
    init_config = getattr(agent, "_session_init_model_config", None)
    if isinstance(init_config, dict):
        init_config["reasoning_config"] = reasoning
    ref = getattr(agent, "_progress_identity_ref", None)
    if isinstance(ref, dict):
        ref["model"] = agent.model
    if worker.subagent_id:
        from tools.delegate_tool_registry import _active_subagents, _active_subagents_lock
        with _active_subagents_lock:
            record = _active_subagents.get(worker.subagent_id)
            if record is not None and record.get("agent") is agent:
                record["model"] = agent.model
    log_path = getattr(agent, "_live_transcript_path", None)
    if isinstance(log_path, str) and log_path:
        from tools.delegation_live_log import record_task_runtime
        record_task_runtime(log_path, agent.model, {k: runtime[k] for k in ("model", "effort") if k in runtime})
    _store_session_identity(agent, reasoning)


def _store_session_identity(agent: Any, reasoning: Optional[dict[str, Any]]) -> None:
    db, session_id = getattr(agent, "_session_db", None), getattr(agent, "session_id", None)
    if db is None or not isinstance(session_id, str) or not session_id or not hasattr(db, "update_session_model"):
        return  # no stored row (or a managed runtime store, whose row the owner writes)
    import logging
    try:
        if agent.model:
            db.update_session_model(session_id, agent.model)
        db.patch_session_model_config(session_id, {"reasoning_config": reasoning})
    except Exception:  # the live identity above is already published; replay keeps the older row
        logging.getLogger(__name__).warning("Could not store Antigravity identity on session %s", session_id,
                                            exc_info=True)


def deliver_steer(agent: Any, text: str) -> bool:
    """Steer a live child: an external worker only through its verified ACP steer, a native child as before."""
    worker = external_worker_of(agent)
    if worker is None:
        return bool(agent.steer(text))
    if not worker.accepting_steer:
        return False
    worker.session.steer(text)
    return True


def steer_refusal_reason(agent: Any) -> Optional[str]:
    worker = external_worker_of(agent)
    if worker is None or worker.accepting_steer:
        return None
    return (f"Steering is not verified for Antigravity CLI {worker.agent_version}; send a follow-up "
            "(subagent.continue) after this turn ends.")


def steer_owned_subagent(subagent_id: str, text: str, owner_id: Optional[str], transport: Any,
                         owner: Any) -> tuple[bool, dict[str, str]]:
    """``(queued, extra)`` for ``subagent.steer``: queue via ``steer_subagent`` under the owner's
    authority; a refusal by a worker the caller owns adds ``{"reason": ...}`` to the reply."""
    if transport is None or owner is None:
        return False, {}
    from tools.delegate_tool import steer_subagent
    if steer_subagent(subagent_id, text, owner_session_id=owner_id, owner_transport=transport,
                      owner_session_record=owner):
        return True, {}
    from tools.delegate_tool_registry import _active_subagents, _active_subagents_lock
    with _active_subagents_lock:
        record = _active_subagents.get(subagent_id)
    if record is None or record.get("owner_session_record") is not owner:
        return False, {}
    reason = steer_refusal_reason(record.get("agent"))
    return False, ({"reason": reason} if reason else {})


def stop_idle_worker(agent: Any) -> bool:
    """Close an idle external worker's session (Stop on an idle thread). False when not idle."""
    worker = external_worker_of(agent)
    if worker is None or worker.worker_state != "idle":
        return False
    from agent.antigravity_worker import close_worker
    close_worker(worker, "interrupted")
    return True


def result_runtime(child: Any, result: dict[str, Any]) -> Optional[dict[str, Any]]:
    """The ``runtime`` provenance a result entry carries: the external worker's (redacted: ids, versions
    and option values only), else a native child's model and effort provenance."""
    runtime = result.get("external_runtime")
    if isinstance(runtime, dict):
        from agent.redact import redact_sensitive_text
        out = dict(runtime)
        if isinstance(out.get("terminal_reason"), str):
            out["terminal_reason"] = redact_sensitive_text(out["terminal_reason"])
        return out
    return _native_runtime(child)
