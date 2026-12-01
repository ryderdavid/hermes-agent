"""Per-task worker selection for ``delegate_task``: the Antigravity external runtime and explicit effort.

Three core task fields (all in ``RESERVED_TASK_PARAMETERS``):

- ``worker_runtime`` — enum ``["antigravity"]``, offered only when the runtime is enabled and an
  ACP-capable ``agy`` is installed. Such a task runs as a direct ``agy acp`` worker and never consults
  the delegation provider, ``delegation.model`` or a fallback chain.
- ``worker_model`` — free string, valid only with ``worker_runtime``; matched exactly against the
  models the ACP session advertises.
- ``reasoning_effort`` — free string, shared: a native child's explicit effort (agent/task_effort.py)
  or an Antigravity worker's thinking level (agent/transports/antigravity_acp_options.py). Either way it
  is checked, never clamped, and refused before the task is prompted.
"""

from __future__ import annotations

import logging
from dataclasses import replace
from typing import Any, Mapping, Optional

logger = logging.getLogger(__name__)

WORKER_RUNTIME_GUIDANCE = (
    "Use worker_runtime=\"antigravity\" only when the user explicitly asks for an Antigravity, agy or "
    "Gemini-via-Antigravity worker; it runs the user's own Antigravity CLI as the worker."
)
_EFFORT_DESCRIPTION = (
    "Optional reasoning effort for this task only (e.g. low, medium, high). Overrides the route default; "
    "an unsupported value is refused, never downgraded. Omit to keep the default."
)


def worker_schema_extension(config: Mapping[str, Any]) -> tuple[dict[str, dict[str, Any]], str]:
    """``(extra task properties, description sentence)``: ``reasoning_effort`` always, the runtime
    fields only while Antigravity is available. Deterministic for the same config and install."""
    props: dict[str, dict[str, Any]] = {"reasoning_effort": {"type": "string", "description": _EFFORT_DESCRIPTION}}
    from tools.external_worker_runtime import antigravity_offered
    if not antigravity_offered(config):
        return props, ""
    from agent.antigravity_worker import reap_orphans_once
    reap_orphans_once()  # session start: a crashed process's recorded agy workers go before new ones start
    props["worker_runtime"] = {
        "type": "string", "enum": ["antigravity"],
        "description": "Run this task as a direct Antigravity CLI worker (explicit user request only).",
    }
    props["worker_model"] = {
        "type": "string",
        "description": ("Antigravity model for this task, e.g. Gemini Neon or gemini-4-neon. "
                        "Pass thinking level separately as reasoning_effort only if requested; do not add a suffix."),
    }
    return props, WORKER_RUNTIME_GUIDANCE


def wants_external_runtime(task: Mapping[str, Any]) -> bool:
    return task.get("worker_runtime") is not None or task.get("worker_model") is not None


def external_task_route(index: int, task: Mapping[str, Any], config: Mapping[str, Any]) -> Any:
    """The route of a task that names ``worker_runtime`` (or a stray ``worker_model``): an Antigravity
    route, or a refusal naming the cause. Never a provider, model or fallback route."""
    from agent.delegation_provider import DelegationRouteError
    from tools.delegate_tool_routes import TaskRoute
    from tools.external_worker_runtime import antigravity_settings, probe_antigravity
    runtime = task.get("worker_runtime")
    if runtime is None:
        raise DelegationRouteError(f"Task {index}: worker_model is valid only together with worker_runtime.")
    if runtime != "antigravity":
        raise DelegationRouteError(f"Task {index}: worker_runtime must be 'antigravity' (got {runtime!r}).")
    settings = antigravity_settings(config)
    availability = probe_antigravity(settings)
    if not availability.ok:
        raise DelegationRouteError(f"Task {index}: the Antigravity worker runtime is unavailable. {availability.error}")
    model = _requested(task.get("worker_model"), settings.default_model)
    effort = _requested(task.get("reasoning_effort"), settings.default_effort)
    creds = {"model": None, "provider": "antigravity-acp", "base_url": None, "api_key": "no-key-required",
             "api_mode": "antigravity_acp", "request_overrides": {}}
    external = {"runtime": "antigravity", "settings": settings, "executable": availability.path,
                "agent_version": availability.version, "model": model, "effort": effort}
    return TaskRoute(creds, {"fallback_providers": []}, None, None, "antigravity", "antigravity", None,
                     external=external)


def _requested(task_value: Any, route_default: Optional[str]) -> Any:
    from agent.transports.antigravity_acp_options import Requested
    if task_value not in (None, ""):
        return Requested(str(task_value), "explicit")
    if route_default:
        return Requested(route_default, "route_default")
    return Requested(None)


def apply_task_effort(route: Any, index: int, task: Mapping[str, Any], parent_agent: Any) -> Any:
    """A native route with the task's explicit ``reasoning_effort`` checked and bound (else unchanged,
    with default provenance). A refused effort becomes this task's route error."""
    requested = task.get("reasoning_effort")
    if requested in (None, ""):
        return route
    from agent.task_effort import TaskEffortError, resolve_task_effort
    from tools.delegate_tool_config import ResolvedReasoning
    provider, model, api_mode = _route_identity(route, parent_agent)
    try:
        config, provenance = resolve_task_effort(requested, provider=provider, model=model, api_mode=api_mode)
    except TaskEffortError as exc:
        return replace(route, error=f"Task {index}: {exc}")
    return replace(route, reasoning_effort=ResolvedReasoning(config), effort_provenance=provenance)


def _route_identity(route: Any, parent_agent: Any) -> tuple[Optional[str], Optional[str], Optional[str]]:
    """``(provider, model, api_mode)`` the child will run on (the rules ``_resolve_child_runtime`` applies)."""
    creds = route.creds or {}
    parent_provider = getattr(parent_agent, "provider", None)
    provider = creds.get("provider") or parent_provider
    model = creds.get("model") or getattr(parent_agent, "model", None)
    api_mode = creds.get("api_mode")
    if api_mode is None:
        if provider == parent_provider:
            api_mode = getattr(parent_agent, "api_mode", None)
        else:
            try:
                from providers import get_provider_profile
                profile = get_provider_profile(provider or "")
                api_mode = (profile.api_mode_for_model(model or "") or profile.api_mode) if profile else None
            except Exception:  # unknown/broken profile: leave api_mode unresolved
                logger.debug("delegate: no api_mode for provider %r", provider, exc_info=True)
                api_mode = None
    return provider, model, api_mode


def attach_external_worker(child: Any, route: Any, task: Mapping[str, Any], parent_agent: Any) -> None:
    """Bind an :class:`AntigravityWorker` to a child built on an Antigravity route."""
    import os

    from agent.antigravity_worker import AntigravityWorker, task_prompt
    from hermes_constants import get_hermes_home
    from tools.approval_context import get_current_session_key
    from tools.delegate_tool_progress import _resolve_workspace_hint
    ext = route.external
    child._antigravity_worker = AntigravityWorker(
        settings=ext["settings"], executable=ext["executable"], agent_version=ext["agent_version"],
        cwd=_resolve_workspace_hint(parent_agent) or os.getcwd(), model=ext["model"], effort=ext["effort"],
        first_prompt=task_prompt(task.get("goal") or "", task.get("context")),
        owner_home=str(get_hermes_home()), subagent_id=getattr(child, "_subagent_id", None),
        goal=" ".join(str(task.get("goal") or "").split())[:200],
        owner_session_key=get_current_session_key(default="") or None,
    )
    child._antigravity_worker.child = child
    from agent.antigravity_worker import mark_thread
    mark_thread(child._antigravity_worker.subagent_id)
    # Durable twin of the cache marker: the child's session row (and every compression continuation, which
    # copies model_config) names its runtime, so a follow-up never replays it natively once the cache is gone.
    if isinstance(getattr(child, "_session_init_model_config", None), dict):
        from tools.delegate_tool_sessions import EXTERNAL_RUNTIME_KEY
        child._session_init_model_config[EXTERNAL_RUNTIME_KEY] = "antigravity"
        child._session_init_model_config["reasoning_config"] = None
    # No guessed model or inherited effort while starting: the server reports both after selection
    # (tools/delegate_tool_worker_rows.publish_runtime_identity).
    child.model = child.reasoning_config = None
