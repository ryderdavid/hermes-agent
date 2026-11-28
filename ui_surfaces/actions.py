"""``ui.surface.action`` (docs/ui-surfaces.md §5): the checks an action must pass and the hidden turn a
follow-up becomes. An action never runs a tool: it reaches the agent as labelled, untrusted user input."""

from __future__ import annotations

import json
from typing import Any

from .envelope import NOT_ACTIONABLE, Surface
from .limits import MAX_ACTION_CONTEXT_BYTES

# reason -> JSON-RPC error code. Clients switch on ``error.data.reason``; the code only groups them.
REFUSAL_CODES = {"unknown_surface": 4004, "unknown_action": 4005, "too_large": 4013, "stale_revision": 4090,
                 "not_actionable": 4091, "busy": 4092}
_MESSAGES = {
    "unknown_surface": "no such surface in this session",
    "unknown_action": "the surface does not define that action",
    "too_large": "the action context is too large",
    "stale_revision": "the surface changed; refresh it and try again",
    "not_actionable": "the surface no longer takes actions",
    "busy": "the session could not take the follow-up",
}


class ActionRefused(Exception):
    """A refusal: ``reason`` is one of the contract's reasons, ``data`` is the whole ``error.data``."""

    def __init__(self, reason: str, **extra: Any) -> None:
        self.reason, self.code, self.message = reason, REFUSAL_CODES[reason], _MESSAGES[reason]
        self.data = {"reason": reason, **extra}
        super().__init__(reason)


def context_bytes(context: dict) -> int:
    return len(json.dumps(context, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))


def check_action(surface: Surface | None, *, revision: int, action: str, context: dict) -> Surface:
    """The surface an action may run on, or :class:`ActionRefused`. A surface of another conversation
    arrives here as ``None``, exactly like one that never existed."""
    if surface is None:
        raise ActionRefused("unknown_surface")
    if context_bytes(context) > MAX_ACTION_CONTEXT_BYTES:
        raise ActionRefused("too_large", limit=MAX_ACTION_CONTEXT_BYTES)
    if revision != surface.revision:
        raise ActionRefused("stale_revision", revision=surface.revision)
    if surface.status in NOT_ACTIONABLE:
        raise ActionRefused("not_actionable", status=surface.status)
    if action not in surface.actions:
        raise ActionRefused("unknown_action")
    return surface


def follow_up_text(surface: Surface, action: str, context: dict) -> str:
    """The hidden turn's text: a labelled block, so the agent reads it as input from the surface."""
    compact = json.dumps(context, ensure_ascii=False, separators=(",", ":"), sort_keys=True)
    return (f"[surface action]\nsurface: {surface.name} ({surface.surface_id}, revision {surface.revision})\n"
            f"action: {action}\ncontext: {compact}")
