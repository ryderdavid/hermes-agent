"""One "current step" line for clients: ``status.update`` with ``kind="step"`` (hermes-agent-1ag.1).

The model's own interim text is the best answer to "what is it doing?", so it wins: its first sentence is
sent as the step at once. Tool purpose labels fill the gaps: a purpose becomes the step only when the
model has said nothing for ``INTERIM_HOLD_SECONDS``, so a sentence the model wrote is not replaced by the
next tool's label a second later. The same text is never sent twice in a row.

State lives on the session record, so it resets with the session and costs nothing to the model.
"""

from __future__ import annotations

import re
import time
from typing import Any, Callable, Optional

INTERIM_HOLD_SECONDS = 90.0
MAX_CHARS = 140
_KEY = "step_status"
_SENTENCE_END = re.compile(r"(?<=[.!?])\s+")


def step_line(text: Any) -> str:
    """The first sentence of ``text`` on one line, at most ``MAX_CHARS`` characters."""
    flat = " ".join(str(text or "").split())
    if not flat:
        return ""
    first = _SENTENCE_END.split(flat, maxsplit=1)[0]
    return first if len(first) <= MAX_CHARS else first[: MAX_CHARS - 1].rstrip() + "…"


def _send(session: Optional[dict], emit: Callable[[dict], Any], line: str, source: str, now: float) -> bool:
    if session is None or not line:
        return False
    state = session.get(_KEY) if isinstance(session.get(_KEY), dict) else {}
    if state.get("text") == line:
        return False
    session[_KEY] = {**state, "text": line, "source": source, "sent_at": now,
                     **({"interim_at": now} if source == "interim" else {})}
    emit({"kind": "step", "text": line})
    return True


def on_interim(session: Optional[dict], emit: Callable[[dict], Any], text: Any,
               now: Callable[[], float] = time.monotonic) -> bool:
    """The model wrote interim text: its first sentence is the step."""
    return _send(session, emit, step_line(text), "interim", now())


def on_purpose(session: Optional[dict], emit: Callable[[dict], Any], purpose: Any,
               now: Callable[[], float] = time.monotonic) -> bool:
    """A tool's purpose label: the step only while the model has been quiet for a while."""
    if session is None:
        return False
    t = now()
    state = session.get(_KEY) if isinstance(session.get(_KEY), dict) else {}
    interim_at = state.get("interim_at")
    if isinstance(interim_at, (int, float)) and t - interim_at < INTERIM_HOLD_SECONDS:
        return False
    return _send(session, emit, step_line(purpose), "purpose", t)


def end_turn(session: Optional[dict]) -> None:
    """Forget the last step so the next turn's first step is always sent."""
    if session is not None:
        session.pop(_KEY, None)
