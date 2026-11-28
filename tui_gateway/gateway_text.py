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
    """A prompt composed by the gateway: passed to the model verbatim, never preprocessed."""

    __slots__ = ()


def is_gateway_text(text: Any) -> bool:
    return isinstance(text, GatewayText)
