"""A context-window cap for one route (endpoint + model), set by whoever builds the agent for it.

``model.context_length`` describes only the configured default model, so it never reaches an epic
run's worker route (``kanban.run_routes``). The run worker and the route qualification suite
register the route's cap here before they build the agent; ``agent_init`` then treats it as the
explicit context length for an agent on that endpoint and model. It caps the Ollama ``num_ctx``
the agent requests, the LM Studio preload, and the compressor's budget.

The registry is process-wide: a run worker's process serves one attempt, and the qualification
suite registers the cap only while its harness runs (:func:`route_context_scope`).
"""

from __future__ import annotations

import contextlib
import threading
from typing import Any, Iterator, Mapping, Optional

_LOCK = threading.Lock()
_CAPS: dict[tuple[str, str], int] = {}


def _key(base_url: Any, model: Any) -> tuple[str, str]:
    from hermes_cli.route_identity import normalize_route_base_url
    return normalize_route_base_url(str(base_url or "").rstrip("/")), str(model or "").strip()


def set_route_context_length(base_url: str, model: str, context_length: Optional[int]) -> None:
    """Cap agents on ``base_url`` + ``model`` at ``context_length`` (None removes the cap)."""
    key = _key(base_url, model)
    with _LOCK:
        if context_length:
            _CAPS[key] = int(context_length)
        else:
            _CAPS.pop(key, None)


def clear_route_context_lengths() -> None:
    with _LOCK:
        _CAPS.clear()


def route_context_length(base_url: Any, model: Any) -> Optional[int]:
    """The cap registered for this endpoint and model, or None."""
    if not base_url or not model:
        return None
    key = _key(base_url, model)
    with _LOCK:
        return _CAPS.get(key)


def bind_route_context(route_context: Optional[Mapping]) -> None:
    """Replace the registry with one route's cap: ``{"endpoint", "model", "context_length"}``
    from a run worker's frozen Kanban context (None: no cap)."""
    clear_route_context_lengths()
    if isinstance(route_context, Mapping) and route_context.get("context_length"):
        set_route_context_length(route_context.get("endpoint"), route_context.get("model"),
                                 int(route_context["context_length"]))


@contextlib.contextmanager
def route_context_scope(base_url: str, model: str, context_length: Optional[int]) -> Iterator[None]:
    """Register a cap for the duration of the block, then restore what was there."""
    key = _key(base_url, model)
    with _LOCK:
        previous = _CAPS.get(key)
    set_route_context_length(base_url, model, context_length)
    try:
        yield
    finally:
        set_route_context_length(base_url, model, previous)


__all__ = ["bind_route_context", "clear_route_context_lengths", "route_context_length",
           "route_context_scope", "set_route_context_length"]
