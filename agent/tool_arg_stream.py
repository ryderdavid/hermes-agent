"""Tool-call argument fragments as they stream (openspec surface-streaming, SS2).

A host that wants to read a tool call's arguments before the call is finished sets
``agent.tool_args_listener`` to an object with two methods:

- ``begin()``: a new model response is starting. A call whose fragments arrived earlier and that never
  ran belongs to a response that was dropped or retried.
- ``fragment(call_id, tool_name, text)``: the next piece of a call's raw argument JSON, in order.

The stream consumers (the chat-completions accumulator, the Anthropic Messages loop and the Codex
assembler) call these through the guarded helpers below: a listener that raises never disturbs the
stream, and the arguments the tool finally receives are assembled exactly as before.
"""

from __future__ import annotations

import logging
from typing import Any

logger = logging.getLogger(__name__)


def listener_of(agent: Any) -> Any:
    """The agent's argument listener, or ``None``."""
    return getattr(agent, "tool_args_listener", None)


def notify_begin(listener: Any) -> None:
    if listener is None:
        return
    try:
        listener.begin()
    except Exception:  # health: allow BLE001 -- a host listener must never break the provider stream
        logger.debug("tool argument listener begin() raised", exc_info=True)


def notify_fragment(listener: Any, call_id: Any, tool_name: Any, text: Any) -> None:
    if listener is None or not call_id or not tool_name or not text:
        return
    try:
        listener.fragment(str(call_id), str(tool_name), str(text))
    except Exception:  # health: allow BLE001 -- a host listener must never break the provider stream
        logger.debug("tool argument listener fragment() raised", exc_info=True)
