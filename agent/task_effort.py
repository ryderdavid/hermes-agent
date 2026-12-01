"""Explicit per-task ``reasoning_effort`` for native delegated workers (design D6).

A task's own effort beats the route's and is checked against what the selected route and adapter can
send exactly. Unknown, unsupported or unresolvable values are refused before the child is prompted;
they are never clamped (route- and config-level efforts keep their existing clamp). The provenance
records the requested value and the value the adapter sends: a value sent is not proof of internal
reasoning behaviour, so the state is ``sent``, never "applied".
"""

from __future__ import annotations

import logging
import re
from typing import Any, Optional


logger = logging.getLogger(__name__)

class TaskEffortError(ValueError):
    """The task's explicit effort cannot be honoured on its route."""


def _anthropic_exact(model: str) -> tuple[str, ...]:
    """Levels the Anthropic adapter sends verbatim for ``model`` (no alias, no downgrade)."""
    from agent import anthropic_adapter as aa
    if aa._is_pre_thinking_haiku(model):
        return ()
    levels: tuple[str, ...]
    if aa._supports_adaptive_thinking(model):
        levels = ("low", "medium", "high", "max") + (("xhigh",) if aa._supports_xhigh_effort(model) else ())
    else:
        levels = tuple(aa.THINKING_BUDGET)
    return levels + (("none",) if aa._accepts_thinking_disable(model) else ())


def _declared(provider: Optional[str], model: Optional[str]) -> Optional[tuple[str, ...]]:
    try:
        from providers import get_provider_profile
        profile = get_provider_profile(provider or "")
    except Exception:  # an unloadable profile plugin falls back to the adapter mapping
        logger.debug("task effort: provider profile %r unavailable", provider, exc_info=True)
        return None
    if profile is None:
        return None
    try:
        return profile.supported_reasoning_efforts(model)
    except Exception:  # a broken profile hook falls back to the adapter mapping
        logger.debug("task effort: %r declared no efforts for %r", provider, model, exc_info=True)
        return None


def supported_task_efforts(provider: Optional[str], model: Optional[str], api_mode: Optional[str]) -> tuple[str, ...]:
    """The levels an explicit task effort may name on this route: the provider profile's declared
    vocabulary, else the Anthropic adapter's exact mapping, else ``route_supported_efforts``."""
    declared = _declared(provider, model)
    if declared is not None:
        return tuple(declared)
    if api_mode == "anthropic_messages":
        return _anthropic_exact(model or "")
    from agent.reasoning_effort import route_supported_efforts
    return tuple(route_supported_efforts(provider, model, api_mode))


def resolve_task_effort(requested: Any, *, provider: Optional[str], model: Optional[str],
                        api_mode: Optional[str]) -> tuple[dict, dict]:
    """``(reasoning_config, provenance)`` for an explicit task effort, or :class:`TaskEffortError`."""
    from hermes_constants import VALID_REASONING_EFFORTS, parse_reasoning_effort
    text = str(requested).strip()
    words = re.sub(r"[\s_-]+", " ", text.casefold())
    level_name = {"extra high": "xhigh", "very high": "xhigh", "maximum": "max"}.get(words, text)
    parsed = parse_reasoning_effort(level_name) if isinstance(requested, str) else None
    if parsed is None:
        raise TaskEffortError(
            f"unknown reasoning_effort {requested!r}. Use none or one of: {', '.join(VALID_REASONING_EFFORTS)}.")
    level = "none" if parsed.get("enabled") is False else str(parsed["effort"])
    supported = supported_task_efforts(provider, model, api_mode)
    if level not in supported:
        where = f"{model or 'the default model'} ({provider or 'inherited provider'}, {api_mode or 'auto'} wire)"
        offered = ", ".join(supported) if supported else "none (this model takes no reasoning effort)"
        raise TaskEffortError(
            f"reasoning_effort {text!r} is not supported by {where}. Supported here: {offered}. "
            f"It was not clamped or replaced; resend with a supported value or omit it.")
    provenance = {"requested": text, "value": level, "source": "explicit", "state": "sent"}
    return parsed, provenance
