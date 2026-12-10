"""Keep a watching user told what the agent is doing during a long run of tool calls (hermes-agent-1ag.1).

Models rarely write interim text between tool calls, so a phone user sees a silent flurry. When a client
is watching interim text (``interim_assistant_callback`` set) and the model has made ``NUDGE_AFTER_CALLS``
tool calls, or ``NUDGE_AFTER_SECONDS`` have passed, since its last interim text this turn, one short note
rides the next tool result asking for one sentence on the current step. It goes through the plugin-note
queue (``agent.plugin_live_notes``): appended to a new row before it is flushed, so no cached byte moves
and the system prompt stays the same. One note per silence: interim text resets the count. A turn whose first tool call went out with no
sentence at all gets the note on that first call's result (``OPENING_NOTE``), so the user hears what the
agent is doing for them before the second call, not 6 calls later.

Headless runs (cron, Kanban workers, API calls) have no interim callback, so they never see the note.

Steps (``current_step``): clients show one live card per step. A step opens with the model's interim
sentence and keeps every tool call until the next sentence; a batch the model sent without a new sentence
joins the step it is in. Each call's ``tool.start`` carries the step it belongs to.
"""

from __future__ import annotations

import re
import time
from typing import Any, Callable, Optional

from agent.plugin_live_notes import queue_plugin_notice

NUDGE_AFTER_CALLS = 6
NUDGE_AFTER_SECONDS = 90.0
NOTE_KEY = "hermes:step-narration"
NOTE = ("[note from Hermes: the user is watching and has had no update for {wait}. Before your next tool "
        "call, write one sentence (20 words or fewer) on what you are doing now and why. Do not repeat it "
        "for each call.]")
OPENING_NOTE = ("[note from Hermes: the user is watching and has seen nothing since their message. Before your "
                "next tool call, write one sentence (20 words or fewer) telling them what you are doing for them. "
                "Do not repeat it for each call.]")

_STATE = "_step_narration_state"
_STEP = "_step_narration_step"
STEP_TEXT_MAX_CHARS = 140
_SENTENCE_END = re.compile(r"(?<=[.!?])\s+")


def step_line(text: Any) -> str:
    """The first sentence of ``text`` on one line, at most ``STEP_TEXT_MAX_CHARS`` characters."""
    flat = " ".join(str(text or "").split())
    if not flat:
        return ""
    first = _SENTENCE_END.split(flat, maxsplit=1)[0]
    if len(first) <= STEP_TEXT_MAX_CHARS:
        return first
    return first[: STEP_TEXT_MAX_CHARS - 1].rstrip() + "\u2026"



def result_line(text: Any) -> str:
    """A finished worker's one-line outcome: ``step_line`` of its summary without ``MEDIA:`` lines, which name
    files for the client to attach and read as a raw path on a thread row (hermes-agent-1ag.20)."""
    kept = [ln for ln in str(text or "").splitlines() if not ln.strip().startswith("MEDIA:")]
    return step_line("\n".join(kept))

_LATER = re.compile(
    r"^(then|next|after that|afterwards?|later|finally|once\b|this (should|will|may)|that (should|will)|"
    r"it (should|will|may))\b",
    re.IGNORECASE,
)


def step_sentence(text: Any) -> str:
    """The sentence of an interim message that names the coming step, as ``step_line`` formats it.

    Models put context first and the action last ("Run 1 wrote nothing because a shell call was denied.
    Re-running with write_file only."), so the step is the last sentence that is not about later ("Then
    I'll fix it.", "This should take a minute."); the first sentence would show a stale explanation as
    what the worker is doing now (hermes-agent-1ag.20). One sentence is itself."""
    flat = " ".join(str(text or "").split())
    sentences = [s for s in _SENTENCE_END.split(flat) if s]
    now = [s for s in sentences if not _LATER.match(s)]
    return step_line(now[-1] if now else flat)


def begin_turn(agent: Any, now: Callable[[], float] = time.monotonic) -> None:
    """Start the silence clock with the turn: the user's message is the last thing they saw answered."""
    setattr(agent, _STATE, {"calls": 0, "since": now(), "nudged": False, "spoke": False})
    setattr(agent, _STEP, {"seq": 0, "current": None, "pending": None})


def note_interim(agent: Any, text: Any = None, now: Callable[[], float] = time.monotonic) -> None:
    """The model told the user something: the silence ends here, and the sentence naming its action
    (``step_sentence``) names the next step (the batch it is about to send)."""
    setattr(agent, _STATE, {"calls": 0, "since": now(), "nudged": False, "spoke": True})
    line = step_sentence(text)
    if line:
        steps = _steps(agent)
        steps["pending"] = line


def _steps(agent: Any) -> dict:
    steps = getattr(agent, _STEP, None)
    if not isinstance(steps, dict):
        steps = {"seq": 0, "current": None, "pending": None}
        setattr(agent, _STEP, steps)
    return steps


def begin_batch(agent: Any, calls: int) -> Optional[dict]:
    """A batch of ``calls`` tool calls is about to run: open a step when the model wrote a new sentence
    (or this is the turn's first batch), else add the calls to the step it is in. Returns the step."""
    steps = _steps(agent)
    calls = max(int(calls or 0), 0)
    current = steps.get("current")
    pending = steps.get("pending")
    if current is None or pending:
        steps["seq"] = int(steps.get("seq", 0)) + 1
        current = {"id": str(steps["seq"]), "text": pending or None, "calls": calls}
    else:
        current = {**current, "calls": int(current.get("calls", 0)) + calls}
    steps["current"], steps["pending"] = current, None
    return dict(current)


def current_step(agent: Any) -> Optional[dict]:
    """The step the running batch belongs to: ``{"id", "text", "calls"}`` (``text`` None when the model
    wrote no sentence for it), or None before the turn's first batch."""
    current = _steps(agent).get("current") if agent is not None else None
    return dict(current) if isinstance(current, dict) else None


def _wait_text(seconds: float) -> str:
    minutes = int(seconds // 60)
    return f"{minutes} min" if minutes >= 1 else f"{int(seconds)} s"


def before_tool_result(agent: Any, now: Callable[[], float] = time.monotonic) -> bool:
    """Count one finished tool call and queue the note when the silence is long enough. True when queued."""
    if getattr(agent, "interim_assistant_callback", None) is None:
        return False
    state = getattr(agent, _STATE, None)
    if not isinstance(state, dict):
        state = {"calls": 0, "since": now(), "nudged": False, "spoke": True}
    state["calls"] = int(state.get("calls", 0)) + 1
    setattr(agent, _STATE, state)
    if state.get("nudged"):
        return False
    waited = now() - float(state.get("since", now()))
    if not state.get("spoke", True):
        state["nudged"] = True
        queue_plugin_notice(agent, NOTE_KEY, OPENING_NOTE)
        return True
    if state["calls"] < NUDGE_AFTER_CALLS and waited < NUDGE_AFTER_SECONDS:
        return False
    state["nudged"] = True
    queue_plugin_notice(agent, NOTE_KEY, NOTE.format(wait=_wait_text(max(waited, 1.0))))
    return True
