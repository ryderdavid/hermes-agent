"""Keep a watching user told what the agent is doing during a long run of tool calls (hermes-agent-1ag.1).

Models rarely write interim text between tool calls, so a phone user sees a silent flurry. When a client
is watching interim text (``interim_assistant_callback`` set) and the model has made ``NUDGE_AFTER_CALLS``
tool calls, or ``NUDGE_AFTER_SECONDS`` have passed, since its last interim text this turn, one short note
rides the next tool result asking for one sentence on the current step. It goes through the plugin-note
queue (``agent.plugin_live_notes``): appended to a new row before it is flushed, so no cached byte moves
and the system prompt stays the same. One note per silence: interim text resets the count.

Headless runs (cron, Kanban workers, API calls) have no interim callback, so they never see the note.
"""

from __future__ import annotations

import time
from typing import Any, Callable

from agent.plugin_live_notes import queue_plugin_notice

NUDGE_AFTER_CALLS = 6
NUDGE_AFTER_SECONDS = 90.0
NOTE_KEY = "hermes:step-narration"
NOTE = ("[note from Hermes: the user is watching and has had no update for {wait}. Before your next tool "
        "call, write one sentence (20 words or fewer) on what you are doing now and why. Do not repeat it "
        "for each call.]")

_STATE = "_step_narration_state"


def begin_turn(agent: Any, now: Callable[[], float] = time.monotonic) -> None:
    """Start the silence clock with the turn: the user's message is the last thing they saw answered."""
    setattr(agent, _STATE, {"calls": 0, "since": now(), "nudged": False})


def note_interim(agent: Any, now: Callable[[], float] = time.monotonic) -> None:
    """The model told the user something: the silence ends here."""
    setattr(agent, _STATE, {"calls": 0, "since": now(), "nudged": False})


def _wait_text(seconds: float) -> str:
    minutes = int(seconds // 60)
    return f"{minutes} min" if minutes >= 1 else f"{int(seconds)} s"


def before_tool_result(agent: Any, now: Callable[[], float] = time.monotonic) -> bool:
    """Count one finished tool call and queue the note when the silence is long enough. True when queued."""
    if getattr(agent, "interim_assistant_callback", None) is None:
        return False
    state = getattr(agent, _STATE, None)
    if not isinstance(state, dict):
        state = {"calls": 0, "since": now(), "nudged": False}
    state["calls"] = int(state.get("calls", 0)) + 1
    setattr(agent, _STATE, state)
    if state.get("nudged"):
        return False
    waited = now() - float(state.get("since", now()))
    if state["calls"] < NUDGE_AFTER_CALLS and waited < NUDGE_AFTER_SECONDS:
        return False
    state["nudged"] = True
    queue_plugin_notice(agent, NOTE_KEY, NOTE.format(wait=_wait_text(max(waited, 1.0))))
    return True
