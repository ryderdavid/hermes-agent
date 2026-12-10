"""Turn entry point for ``api_mode == "antigravity_acp"`` (parallel to ``codex_runtime.run_codex_app_server_turn``).

The child's whole turn runs in the user's unmodified ``agy acp``: Hermes sends the task text as the
prompt (no system prompt, no flattened history; Hermes' surface tools, and for a chat its Hermes tool set,
only through the surfaces MCP bridge, :mod:`agent.transports.surface_mcp_bridge`), projects the streamed updates into the
child's messages and progress callbacks, and returns the chat_completions result shape. A failure is a
terminal error naming its stage; nothing is retried on another model, backend, provider or credential.

A chat on provider ``antigravity`` (openspec gemini-chat-routes) runs here too: its worker is attached by
:func:`agent.antigravity_chat.ensure_chat_worker`, its ACP session stays open between turns and after an
interrupt agy honoured in time, and a fresh session is resumed (verified agy only) or re-seeded from the
chat's transcript. A chat never falls back to another model and refuses an API-key sign-in. Its turn maps per
GR5 (output-limit and model-switch warnings, refusal as an error, text only; agy's generated title names a chat
Hermes has not named, and its token usage and context in use feed the chat's usage and context ring), agy runs in
its ``default`` mode and asks through the chat's own approval card (GR6), and every failure is one named line with
Retry and Change model (GR11, :mod:`agent.antigravity_failures`).
"""

from __future__ import annotations

import logging
from contextlib import suppress
from typing import Any, Optional

from agent.antigravity_worker import AntigravityWorker, acquire_slot, close_worker, park_idle
from agent.transports.antigravity_acp import AntigravityWorkerError
from agent.transports.antigravity_acp_projector import AntigravityACPProjector, ProjectorCallbacks, steps_note

logger = logging.getLogger(__name__)


def _guarded(agent: Any, attr: str, *args: Any, **kwargs: Any) -> None:
    fn = getattr(agent, attr, None)
    if callable(fn):
        with suppress(Exception):
            fn(*args, **kwargs)


def _callbacks(agent: Any) -> ProjectorCallbacks:
    def started(call_id: str, name: str, args: dict, title: str) -> None:
        _guarded(agent, "tool_progress_callback", "tool.started", name, title, args)
        _guarded(agent, "tool_start_callback", call_id, name, args)

    def completed(call_id: str, name: str, args: dict, result: str, is_error: bool, duration: float) -> None:
        _guarded(agent, "tool_progress_callback", "tool.completed", name, None, None,
                 duration=duration, is_error=is_error, result=result)
        _guarded(agent, "tool_complete_callback", call_id, name, args, result)

    def plan(steps: list[dict[str, str]]) -> None:
        # The worker's latest reported plan: the roster row, the result entry and the completion annotation
        # carry it; the relay publishes it as a progress note with the structured steps (never as reasoning).
        worker = getattr(agent, "_antigravity_worker", None)
        if worker is not None:
            worker.plan = steps
        _guarded(agent, "tool_progress_callback", "_plan", None, steps_note(steps), None, plan=steps)

    return ProjectorCallbacks(
        on_text_delta=lambda text: _guarded(agent, "_fire_stream_delta", text),
        on_thought_delta=lambda text: _guarded(agent, "_fire_reasoning_delta", text),
        on_tool_started=started, on_tool_completed=completed,
        on_plan_steps=plan,
        on_activity=lambda what: _guarded(agent, "_touch_activity", what),
    )


def _ensure_session(agent: Any, worker: AntigravityWorker, projector_ref: dict,
                    history: Optional[list[dict]] = None) -> None:
    """Spawn, handshake and select once per worker; a follow-up reuses the live session."""
    if worker.session is not None:
        # A kept session projects into this turn's projector and reports to this turn's agent (a chat's agent
        # may have been rebuilt since): the callbacks bound at start-up would feed the first turn's.
        worker.session.on_update = lambda update: projector_ref["p"].feed(update)
        worker.session.on_state = lambda state: _guarded(agent, "_touch_activity", f"antigravity worker {state}")
        if worker.is_chat:
            from agent.antigravity_chat import sync_selection
            sync_selection(worker)
        return
    from agent.antigravity_permissions import ChatPermissionRouter, PermissionRouter
    from agent.transports.antigravity_acp_session import AntigravitySession
    if worker.is_chat and not worker.executable:
        from agent.antigravity_route import NOT_INSTALLED
        raise AntigravityWorkerError("availability", f"{NOT_INSTALLED}: no usable Antigravity CLI was found.")
    acquire_slot(worker)
    worker.surface_bridge = _surface_bridge(agent)
    # A chat answers agy's asks for its own bridge's tools without a card (GR6); everything else asks on the card.
    owner = (worker.owner_session_key, worker.subagent_id, worker.goal)
    router = ChatPermissionRouter(*owner, bridge=worker.surface_bridge) if worker.is_chat else PermissionRouter(*owner)
    worker.session = AntigravitySession(
        worker.settings, worker.executable, worker.agent_version, cwd=worker.cwd, owner_home=worker.owner_home,
        on_update=lambda update: projector_ref["p"].feed(update),
        on_permission=router.ask, on_permission_cancel=router.withdraw,
        on_state=lambda state: _guarded(agent, "_touch_activity", f"antigravity worker {state}"),
        mcp_servers=(worker.surface_bridge.relay_server(),) if worker.surface_bridge is not None else (),
        # A chat runs only on the subscription and in agy's default mode, and keeps its session through an
        # honoured interrupt and a turn error agy answered (the caller closes it unless it was a quota limit).
        require_subscription=worker.is_chat, keep_on_cancel=worker.is_chat,
        require_default_mode=worker.is_chat, keep_on_turn_error=worker.is_chat,
    )
    try:
        worker.session.start(resume_session_id=_resume_id(agent, worker))
        worker.session.select(worker.model, worker.effort)
    except AntigravityWorkerError as exc:
        close_worker(worker, "startup_failed")
        if worker.is_chat and exc.stage == "auth":
            from agent.antigravity_route import record_failure
            record_failure(worker.executable, worker.agent_version, exc)
        raise
    if worker.is_chat:
        _chat_session_started(agent, worker, history or [])


def _resume_id(agent: Any, worker: AntigravityWorker) -> Optional[str]:
    """The chat's last ACP session id, only for an agy version whose resume was verified (GR4)."""
    from agent.transports.antigravity_acp_session import VERIFIED_RESUME_VERSIONS
    if not worker.is_chat or worker.agent_version not in VERIFIED_RESUME_VERSIONS:
        return None
    from agent.antigravity_chat import stored_acp_session_id
    return stored_acp_session_id(agent)


def _chat_session_started(agent: Any, worker: AntigravityWorker, history: list[dict]) -> None:
    """Record the new ACP session id on the chat's row; a fresh (not resumed) session of a chat that already
    has messages starts from them, and the chat says so in one line."""
    from agent.antigravity_chat import FRESH_SESSION_NOTE, reseed_text, store_acp_session_id
    from agent.antigravity_route import record_session_models
    store_acp_session_id(agent, worker.session.session_id)
    record_session_models(worker.executable, worker.agent_version, worker.session.config_options)
    if worker.session.resumed:
        return
    worker.seed = reseed_text(history)
    if worker.seed:
        _guarded(agent, "_emit_status", FRESH_SESSION_NOTE)


def _surface_bridge(agent: Any) -> Any:
    """The surfaces MCP bridge this session is offered (openspec surface-mcp-bridge), started before agy, which
    drops an MCP server slow to start (agy 1.5.21 dropped one that took 16 s, hermes-agent-0ee.10; how long it
    waits is unverified: about 10 s was assumed, agy's changelog is said to name 60 s); ``None`` without one. A
    bridge that cannot start costs the session its cards, never the turn."""
    try:
        from agent.transports.surface_mcp_bridge import bridge_for
        # agy runs the whole turn with its own tools, so a chat is offered its Hermes tool set too (GR7).
        return bridge_for(agent, hermes_tools=True)
    except Exception:
        logger.warning("Antigravity: the surfaces bridge did not start; this session draws no cards", exc_info=True)
        return None


def _interrupted(agent: Any) -> bool:
    return bool(getattr(agent, "_interrupt_requested", False))


def _consume_interrupt(agent: Any) -> tuple[bool, Any]:
    interrupted = _interrupted(agent)
    message = getattr(agent, "_interrupt_message", None) if interrupted else None
    if interrupted:
        _guarded(agent, "clear_interrupt")
    return interrupted, message


def run_antigravity_acp_turn(agent: Any, *, user_message: Any, original_user_message: Any,
                             messages: list[dict[str, Any]], effective_task_id: str = "",
                             should_review_memory: bool = False, turn_id: Any = None) -> dict[str, Any]:
    """Run one turn in the worker's ACP session. ``messages`` already holds the user message."""
    from agent.message_metadata import append_message
    from agent.antigravity_chat import ensure_chat_worker
    worker: AntigravityWorker = ensure_chat_worker(agent) or agent._antigravity_worker
    projector_ref = {"p": AntigravityACPProjector(_callbacks(agent))}
    if worker.is_chat:
        from agent.antigravity_worker import begin_chat_turn
        begin_chat_turn(worker)
    try:
        _ensure_session(agent, worker, projector_ref, history=messages[:-1])
        if worker.surface_bridge is not None:  # bridge calls in this turn run as this turn's own (GR7)
            worker.surface_bridge.bind_turn(agent)
        # Every turn (a follow-up runs on a fresh child): the server-reported identity, never a placeholder.
        from tools.delegate_tool_worker_rows import publish_runtime_identity
        publish_runtime_identity(agent, worker)
        if worker.is_chat:
            from agent.antigravity_chat import chat_prompt_text
            user_message = chat_prompt_text(agent, user_message)
        outcome = worker.session.prompt(worker.next_prompt(user_message), interrupted=lambda: _interrupted(agent),
                                        timeout=worker.settings.turn_timeout_seconds)
    except AntigravityWorkerError as exc:
        agent._antigravity_last_error = {"stage": exc.stage, "message": str(exc)}
        if worker.is_chat and worker.session is not None and worker.session.state != "terminal":
            park_idle(worker)  # a refused re-selection: the session itself is still good
        elif worker.is_chat and worker.state != "terminal":
            close_worker(worker, f"{exc.stage}_failed")  # never started: the next turn starts afresh
        if worker.is_chat:
            from agent.antigravity_failures import startup_failure
            return _chat_failure(agent, worker, messages, startup_failure(exc, worker.settings.startup_timeout_seconds))
        return _result(agent, worker, messages, completed=False, error=str(exc), final_response=str(exc),
                       status="error")
    _publish_model_run(agent, worker)
    projector = projector_ref["p"]
    final_text = projector.finish()
    for message in projector.messages:
        append_message(messages, message)
    if getattr(agent, "_session_db", None) is not None:
        with suppress(Exception):
            agent._flush_messages_to_session_db(messages)
    failure = None
    usage: dict[str, Any] = {}
    if worker.is_chat:
        _chat_turn_warnings(agent, worker)
        usage = _chat_reports(agent, worker, outcome)
        if outcome.status in ("error", "timeout"):
            from agent.antigravity_failures import turn_failure
            failure = turn_failure(outcome, worker.session.turn_log_lines)
    alive = worker.session.state != "terminal"
    kept = worker.is_chat and alive and (
        outcome.status == "interrupted" or (failure is not None and failure.keeps_session))
    if outcome.status == "completed" or kept:
        park_idle(worker)
    else:
        close_worker(worker, outcome.status if outcome.status != "error" else f"{outcome.stage or 'turn'}_error")
    error = outcome.error if outcome.status in ("error", "timeout") else None
    if outcome.forced_termination and outcome.error:
        agent._antigravity_forced_note = outcome.error
    if failure is not None:
        agent._antigravity_last_error = {"stage": outcome.stage or "turn", "message": str(outcome.error or "")}
        return {**_chat_failure(agent, worker, messages, failure, partial=final_text,
                                tool_iterations=projector.tool_iterations), **usage}
    return {**_result(agent, worker, messages, completed=outcome.status == "completed", error=error,
                      final_response=final_text if outcome.status == "completed" else (final_text or error),
                      status=outcome.status, tool_iterations=projector.tool_iterations), **usage}


def _result(agent: Any, worker: AntigravityWorker, messages: list, *, completed: bool, error: Any,
            final_response: Any, status: str, tool_iterations: int = 0) -> dict[str, Any]:
    interrupted, message = _consume_interrupt(agent)
    if status == "interrupted":
        interrupted = True
    from agent.redact import redact_sensitive_text
    return {
        "final_response": redact_sensitive_text(final_response) if isinstance(final_response, str) else final_response,
        "messages": messages, "api_calls": 1 if worker.prompted else 0, "completed": completed,
        "partial": not completed, "interrupted": interrupted,
        **({"interrupt_message": message} if message else {}),
        "error": redact_sensitive_text(error) if isinstance(error, str) else error,
        "agent_persisted": getattr(agent, "_session_db", None) is not None,
        "external_runtime": worker.provenance(), "external_status": status,
        **({"external_plan": [dict(s) for s in worker.plan]} if worker.plan else {}),
        "tool_iterations": tool_iterations,
        **({"model_runs": [dict(worker.session.last_turn)]}
           if worker.session is not None and worker.session.last_turn else {}),
    }


def _chat_failure(agent: Any, worker: AntigravityWorker, messages: list, failure: Any, *,
                  partial: Optional[str] = None, tool_iterations: int = 0) -> dict[str, Any]:
    """A route-A chat turn that failed: the GR11 line as the turn's error, Retry and Change model on its row
    (``route_error`` -> ``error_surface``), the chat's model unchanged. Text agy streamed before it stays."""
    logger.info("Antigravity chat turn failed: %s", failure.code)
    result = _result(agent, worker, messages, completed=False, error=failure.message,
                     final_response=partial or failure.message, status="error", tool_iterations=tool_iterations)
    result["failure_reason"] = failure.failure_reason
    result["failure_retryable"] = True
    result["route_error"] = failure.route_error()
    return result


def _chat_reports(agent: Any, worker: AntigravityWorker, outcome: Any) -> dict[str, Any]:
    """What agy reported about the chat this turn: its generated title, and its token usage and context in use
    (the turn result's usage fields). A report never breaks the turn."""
    from agent.antigravity_chat import adopt_title, record_usage
    with suppress(Exception):
        adopt_title(agent, worker.session)
    try:
        return record_usage(agent, worker.session, getattr(outcome, "usage", None))
    except Exception:
        logger.debug("Antigravity usage report failed", exc_info=True)
        return {}


def _chat_turn_warnings(agent: Any, worker: AntigravityWorker) -> None:
    """GR5's turn warnings: agy moved the model or thinking level, or stopped at its output limit."""
    from agent.transports.antigravity_acp_session import OUTPUT_LIMIT_WARNING
    turn = worker.session.last_turn if worker.session is not None else None
    for warning in (turn or {}).get("warnings") or ():
        if warning == OUTPUT_LIMIT_WARNING or str(warning).startswith("Antigravity switched the "):
            _guarded(agent, "_emit_warning", warning)


def _publish_model_run(agent: Any, worker: AntigravityWorker) -> None:
    """This turn's requested vs served model (agy's conversation store) on the worker's live thread row."""
    turn = worker.session.last_turn if worker.session is not None else None
    activity = getattr(agent, "_worker_activity", None)
    if turn and activity is not None and callable(getattr(activity, "add_model_runs", None)):
        with suppress(Exception):
            activity.add_model_runs([dict(turn)])
