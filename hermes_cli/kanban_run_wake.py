"""Wake the dispatcher's run step when something a run waits on happens (hermes-agent-dkt.61).

The dispatcher ticks every ``kanban.dispatch_interval_seconds`` (60 s by default). Without a wake
every step of a run (reserve, run, accept) waited for the next tick, so most of a run's time was
spent idle. :func:`request_wake` asks for a prompt run step instead; the tick stays the safety net.

Two channels, both only a signal (no state rides on them):

* **In process.** The gateway's dispatcher watcher registers a listener with :func:`set_listener`;
  a wake from that process (an executor action recorded, a chat confirm, resume or answer) calls it
  directly.
* **Across processes.** Anywhere else (a CLI or dashboard process) replaces a small wake file next
  to the dispatcher's singleton lock. The watcher polls its signature (:func:`wake_file_signature`).

An owner unblocking a card of an unfinished run wakes it too (:func:`wake_for_run_card`, from
``kanban_db.unblock_task``; hermes-agent-dkt.71). A wake never runs anything itself, and a failure to signal is only logged:
the tick still comes.
"""

from __future__ import annotations

import logging
import os
import sqlite3
import threading
import time
from pathlib import Path
from typing import Callable, Optional

_log = logging.getLogger(__name__)

WAKE_FILE_NAME = ".run-wake"

_listener: Optional[Callable[[str], None]] = None
_listener_lock = threading.Lock()


def set_listener(listener: Optional[Callable[[str], None]]) -> None:
    """Register (or with None, clear) this process's wake listener: the dispatcher watcher."""
    global _listener
    with _listener_lock:
        _listener = listener


def wake_file_path() -> Path:
    """The cross-process wake file, beside ``.dispatcher.lock`` at the machine-global kanban root."""
    from hermes_cli import kanban_db as _kb
    return _kb.kanban_home() / "kanban" / WAKE_FILE_NAME


def wake_file_signature(path: Optional[Path] = None) -> Optional[tuple]:
    """What changes each time another process requests a wake; None while there is no file."""
    try:
        st = (path or wake_file_path()).stat()
    except OSError:
        return None
    return (st.st_ino, st.st_mtime_ns, st.st_size)


def request_wake(reason: str = "") -> None:
    """Ask the dispatcher for a prompt run step. Never raises."""
    with _listener_lock:
        listener = _listener
    try:
        if listener is not None:
            listener(reason)
            return
        path = wake_file_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        # Replace, not append: a new inode per wake, so the signature changes even within one
        # mtime tick, and the file never grows.
        tmp = path.with_name(f"{WAKE_FILE_NAME}.{os.getpid()}.{threading.get_ident()}")
        tmp.write_text(f"{time.time_ns()} {os.getpid()} {reason[:120]}\n", encoding="utf-8")
        os.replace(tmp, path)
    except Exception as exc:
        _log.debug("kanban run wake (%s) not signalled: %s", reason, exc)


def wake_for_run_card(conn: sqlite3.Connection, task_id: str, reason: str) -> bool:
    """Request a wake when ``task_id`` is a card of a run that has not ended (hermes-agent-dkt.71);
    True when one was requested. Call it only after the change is committed. Never raises."""
    try:
        row = conn.execute(
            "SELECT 1 FROM epic_run_requirements r JOIN epic_runs e ON e.id = r.run_id "
            "WHERE r.task_id = ? AND e.ended_at IS NULL LIMIT 1", (str(task_id),)).fetchone()
    except sqlite3.Error:
        return False  # a board without run tables has no run cards
    if row is None:
        return False
    request_wake(reason)
    return True
