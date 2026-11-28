"""Prompt text the gateway itself composed out of untrusted data.

A UI surface action reaches the agent as a hidden user turn whose text the gateway builds from what a
client sent (an action name, its context, element labels). That text is DATA for the model to read. It must
never be treated as something the user typed into the composer: no ``@file:`` / ``@url:`` / ``@folder:`` /
``@git:`` / ``@diff`` reference in it may be expanded, it is not cleaned of paste artifacts, it is not merged
into a typed prompt waiting in the queue (the merged text would be preprocessed as typed), and a crashed
turn of it is not re-submitted from the crash marker.

The type is the flag: every place on the submit path that acts on the content of user text checks for it,
and a compute-host frame carries it as ``gateway_text`` because a string loses its type on the wire.
"""

from __future__ import annotations

from typing import Any


class GatewayText(str):
    """A prompt composed by the gateway: passed to the model verbatim, never preprocessed.

    It may name the turn it will run as: ``turn_id`` becomes the id that turn's ``message.start`` /
    ``message.delta`` frames carry, and ``origin`` rides on its ``message.start``, so the client that caused
    the turn can tell its reply from any other turn's. Both travel with the string through the prompt queue."""

    turn_id: str | None = None
    origin: dict | None = None


def gateway_text(text: str, *, turn_id: str | None = None, origin: dict | None = None) -> GatewayText:
    marked = GatewayText(text)
    marked.turn_id, marked.origin = turn_id, origin
    return marked


def is_gateway_text(text: Any) -> bool:
    return isinstance(text, GatewayText)


def to_frame(text: Any) -> dict | None:
    """What a compute-host frame carries for a gateway text (a string loses its type on the wire)."""
    return {"turn_id": text.turn_id, "origin": text.origin} if isinstance(text, GatewayText) else None


def from_frame(text: Any, wire: Any) -> Any:
    """The inverse of :func:`to_frame`, in the worker."""
    if not isinstance(text, str) or not isinstance(wire, dict):
        return text
    return gateway_text(text, turn_id=wire.get("turn_id"), origin=wire.get("origin"))
