"""One lock per conversation, per purpose.

Drawing a card, editing a canvas and taking an action each need "one at a time", but only within a
conversation: one chat compiling a large card, or one whose follow-up is being submitted, must not hold up
every other chat of the process. A lock lives as long as someone holds or waits on it.
"""

from __future__ import annotations

import threading
import weakref

_guard = threading.Lock()
_locks: weakref.WeakValueDictionary = weakref.WeakValueDictionary()  # (purpose, conversation) -> RLock


def conversation_lock(purpose: str, conversation: str):
    """The re-entrant lock for *purpose* in *conversation*. Keep the returned object while you use it."""
    with _guard:
        lock = _locks.get((purpose, conversation))
        if lock is None:
            lock = _locks[(purpose, conversation)] = threading.RLock()
        return lock
