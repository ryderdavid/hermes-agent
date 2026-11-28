"""``ui_ask`` (docs/ui-surfaces.md §7a): the forms that are waiting for an answer, and the wait.

A waiting form is a surface with status ``waiting`` and a tool call parked on it. The parked call lives in
this process only, so this registry, not the stored status, says which asks are open: a ``waiting``
surface with no entry here was left behind by a gateway that stopped, and takes no answer.

One ask per conversation at a time. Settling is first come, first served under one lock: an answer that
arrives as the wait times out is either the answer or too late, never both.
"""

from __future__ import annotations

import threading
import time
from dataclasses import dataclass, field
from typing import Callable

DEFAULT_TIMEOUT_SECONDS = 900
MAX_TIMEOUT_SECONDS = 3600
# How often a parked call looks for a stopped turn or a closed session.
POLL_SECONDS = 0.25


class AskPending(Exception):
    """The conversation already has a form waiting. ``surface_id`` is that form's, once it is stored."""

    def __init__(self, surface_id: str | None) -> None:
        self.surface_id = surface_id
        super().__init__(surface_id)


@dataclass
class Ask:
    conversation: str
    session_id: str
    surface_id: str | None = None  # set once the surface is stored
    answer: dict | None = None  # {"action", "context"} once answered
    outcome: str | None = None  # "answered" | "timeout" | "interrupted" once settled
    event: threading.Event = field(default_factory=threading.Event)


_lock = threading.Lock()
_open: dict[str, Ask] = {}


def begin(conversation: str, session_id: str) -> Ask:
    """Take the conversation's one waiting slot, or :class:`AskPending`."""
    with _lock:
        if (other := _open.get(conversation)) is not None:
            raise AskPending(other.surface_id)
        ask = _open[conversation] = Ask(conversation, session_id)
        return ask


def find(conversation: str, surface_id: str | None = None) -> Ask | None:
    """The conversation's open ask; with *surface_id*, only when it is (or may yet be) that surface's."""
    with _lock:
        ask = _open.get(conversation)
    if ask is None or (surface_id is not None and ask.surface_id not in (None, surface_id)):
        return None
    return ask


def settle(ask: Ask, outcome: str, answer: dict | None = None) -> bool:
    """End *ask* with *outcome* unless it has ended already; ``True`` for the call that ended it."""
    with _lock:
        if ask.outcome is not None:
            return False
        ask.outcome, ask.answer = outcome, answer
        if _open.get(ask.conversation) is ask:
            del _open[ask.conversation]
    ask.event.set()
    return True


def timeout_seconds(raw) -> float | None:
    """The wait a ``timeout_seconds`` argument asks for, capped at the maximum; ``None`` when it is not a
    positive number."""
    if raw in (None, ""):
        return float(DEFAULT_TIMEOUT_SECONDS)
    if isinstance(raw, str):
        try:
            raw = float(raw.strip())
        except ValueError:
            return None
    if isinstance(raw, bool) or not isinstance(raw, (int, float)) or not raw > 0:
        return None
    return min(float(raw), float(MAX_TIMEOUT_SECONDS))


def wait(ask: Ask, seconds: float, *, stopped: Callable[[], bool], tick: Callable[[], None] = lambda: None) -> str:
    """Park the calling thread until *ask* is answered, *seconds* pass, or *stopped* says the turn or the
    session is gone, looking every :data:`POLL_SECONDS`. Returns ``"answered"``, ``"timeout"`` or
    ``"interrupted"``; the caller settles the ask with it."""
    deadline = time.monotonic() + seconds
    while True:
        if ask.event.is_set():
            return "answered"
        if stopped():
            return "interrupted"
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return "timeout"
        if ask.event.wait(timeout=min(POLL_SECONDS, remaining)):
            return "answered"
        tick()
