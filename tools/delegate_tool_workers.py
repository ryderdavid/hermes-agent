"""Per-task worker selection for ``delegate_task``: the Antigravity external runtime and explicit effort.

Three core task fields (all in ``RESERVED_TASK_PARAMETERS``):

- ``worker_runtime`` — enum ``["antigravity"]``, offered only when the runtime is enabled and an
  ACP-capable ``agy`` is installed. Such a task runs as a direct ``agy acp`` worker and never consults
  the delegation provider, ``delegation.model`` or a fallback chain.
- ``worker_model`` — catalog ID or name on the selected route, never a provider switch.
- ``reasoning_effort`` — free string, shared: a native child's explicit effort (agent/task_effort.py)
  or an Antigravity worker's thinking level (agent/transports/antigravity_acp_options.py). Either way it
  is checked, never clamped, and refused before the task is prompted.
"""

from __future__ import annotations

import logging
import re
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
    """Model and effort are always selectable; ACP is selectable only when available."""
    props: dict[str, dict[str, Any]] = {
        "reasoning_effort": {"type": "string", "description": _EFFORT_DESCRIPTION},
        "worker_model": {"type": "string", "description": (
            "Requested model ID, catalog name or unambiguous alias on the selected worker route. "
            "It does not switch providers or override a model pinned by a named route. "
            "Pass reasoning_effort separately.")},
    }
    from tools.external_worker_runtime import antigravity_offered
    if not antigravity_offered(config):
        return props, ""
    from agent.antigravity_worker import reap_orphans_once
    reap_orphans_once()  # session start: a crashed process's recorded agy workers go before new ones start
    props["worker_runtime"] = {
        "type": "string", "enum": ["antigravity"],
        "description": "Run this task as a direct Antigravity CLI worker (explicit user request only).",
    }
    return props, WORKER_RUNTIME_GUIDANCE


def wants_external_runtime(task: Mapping[str, Any]) -> bool:
    return task.get("worker_runtime") is not None


_FORBIDDEN_TASK_ROUTE_FIELDS = ("base_url", "api_key", "api_mode")


def _model_words(value: str) -> str:
    return re.sub(r"[.\s_-]+", "-", value.strip().casefold())


def _base_model_words(value: str) -> str:
    return re.sub(r"\[[^\]]+\]$", "", _model_words(value))


def _reject_unapproved_route_fields(task: Mapping[str, Any]) -> None:
    forbidden = [key for key in _FORBIDDEN_TASK_ROUTE_FIELDS if task.get(key) is not None]
    if forbidden:
        raise ValueError(
            f"Per-task {', '.join(forbidden)} override is not allowed; "
            "select a matching configured route; no worker was started."
        )


def _requested_model(task: Mapping[str, Any]) -> Optional[str]:
    choices = [v for key in ("worker_model", "model") if (v := task.get(key)) is not None]
    if any(not isinstance(v, str) or not v.strip() for v in choices):
        raise ValueError("Worker model must be a non-empty model name or ID.")
    if len({_model_words(v) for v in choices}) > 1:
        raise ValueError("worker_model and model conflict; no worker was started.")
    return choices[0].strip() if choices else None


def _resolve_catalog_model(name: str, provider: str, current: str) -> str:
    from hermes_cli.models import cached_provider_model_ids, static_catalog
    from providers import get_provider_profile

    profile = get_provider_profile(provider)
    aliases = profile.model_aliases if profile is not None else {}
    raw = name.casefold()
    if raw == current.casefold():
        return current
    candidates = cached_provider_model_ids(provider, non_blocking=True)
    fallback = list(profile.fallback_models or ()) if profile is not None else []
    catalog = sorted((set(candidates or static_catalog(provider) or fallback) | {current}) - {""})
    exact = [model for model in catalog if model.casefold() == raw]
    alias = next((target for label, target in aliases.items() if label.casefold() == raw), None)
    if alias and not exact:
        return alias  # This is the selected provider's own alias, not a global endpoint alias.
    words = _model_words(name)
    matches = exact or [model for model in catalog if _model_words(model) == words]
    if not matches and not any(mark in words for mark in ("/", ":", "[", "]")):
        # Missing vendor prefix is fine; missing version/variant suffixes are not auto-filled.
        matches = [model for model in catalog if _model_words(model).endswith((f"-{words}", f"/{words}"))]
        if not matches:
            matches = [
                model for model in catalog
                if (base := _base_model_words(model)) == words or base.endswith((f"-{words}", f"/{words}"))
            ]
        if not matches and "-" not in words:
            matches = [model for model in catalog if words in re.split(r"[-/]", _base_model_words(model))]
    if len(matches) == 1:
        return matches[0]
    why = f"is ambiguous: {', '.join(matches)}" if matches else "was not found in the available catalog"
    raise ValueError(f"Worker model {name!r} {why} on {provider}; no other model was used.")


def apply_task_model(route: Any, task: Mapping[str, Any], parent_agent: Any) -> Any:
    """Bind an explicit native model without replacing the backend's provider/account."""
    _reject_unapproved_route_fields(task)
    name = _requested_model(task)
    requested_provider = task.get("provider")
    if name is None and requested_provider is None:
        return route
    from hermes_cli.models import normalize_provider
    provider, model, _ = _route_identity(route, parent_agent)
    if not provider or (requested_provider is not None and (
            not isinstance(requested_provider, str)
            or normalize_provider(requested_provider) != normalize_provider(provider))):
        raise ValueError(f"The selected worker route uses {provider!r}, not {requested_provider!r}. "
                         "Select a matching configured route; no worker was started.")
    if name is not None:
        from tools.delegate_tool_routes import delegated_profile_scope
        with delegated_profile_scope(route.profile_home):
            resolved = _resolve_catalog_model(name, provider, model or "")
        if (route.backend != "default" or route.profile_home is not None) and resolved != model:
            raise ValueError(f"This worker route pins {model!r}. Choose a configured route for {resolved!r}.")
        model = resolved
    return replace(route, creds={**route.creds, "model": model},
                   routing_cfg={**route.routing_cfg, "fallback_providers": []})


def external_task_route(index: int, task: Mapping[str, Any], config: Mapping[str, Any]) -> Any:
    """The route of a task that names ``worker_runtime``: an Antigravity
    route, or a refusal naming the cause. Never a provider, model or fallback route."""
    from agent.delegation_provider import DelegationRouteError
    from tools.delegate_tool_routes import TaskRoute
    from tools.external_worker_runtime import antigravity_settings, probe_antigravity
    runtime = task.get("worker_runtime")
    if runtime != "antigravity":
        raise DelegationRouteError(f"Task {index}: worker_runtime must be 'antigravity' (got {runtime!r}).")
    if task.get("provider") not in (None, "antigravity-acp"):
        raise DelegationRouteError(f"Task {index}: a direct Antigravity worker cannot use another provider.")
    try:
        _reject_unapproved_route_fields(task)
    except ValueError as exc:
        raise DelegationRouteError(f"Task {index}: {exc}") from exc
    settings = antigravity_settings(config)
    availability = probe_antigravity(settings)
    if not availability.ok:
        raise DelegationRouteError(f"Task {index}: the Antigravity worker runtime is unavailable. {availability.error}")
    model = _requested(_requested_model(task), settings.default_model)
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
    return replace(route, reasoning_effort=ResolvedReasoning(config), effort_provenance=provenance,
                   routing_cfg={**route.routing_cfg, "fallback_providers": []})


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
