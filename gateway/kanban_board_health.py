"""Kanban board health in gateway health, and board outages (hermes-agent-dkt.9, task 1.8).

Durability Decision 7 of ``beads-epic-runner``: a board outage is detected from gateway health and
recorded after recovery.

The embedded dispatcher reports every board tick here (:meth:`BoardHealth.unreadable`,
:meth:`BoardHealth.readable`). The first tick that cannot read a board opens an outage with one ID
(:func:`hermes_cli.kanban_run_store_outage.new_outage_id`) and publishes it in gateway health
(``kanban_boards`` in the runtime status: status, outage ID and start; never paths or error text).
A quarantined board stays in the same outage. The board cannot hold the record while it is down, so
gateway health does; a restarted gateway picks an open outage back up from the last published
status.

The first tick that reads the board again records the outage on the board
(:func:`hermes_cli.kanban_run_store_outage.record_board_outage`): a ``board_outage`` event on each
run, and the reconciliation of actions whose results could not be written, before the tick's run
step acts. Only then is the board published ``ok``.
"""

from __future__ import annotations

import logging
import sqlite3
import threading
import time
from typing import Any, Callable, Iterable, Optional

logger = logging.getLogger(__name__)

_BUSY_MARKERS = ("database is locked", "database is busy", "database table is locked")


def is_board_unreadable_error(exc: BaseException) -> bool:
    """A board read failure that is an outage: corrupt, missing or unreadable, not a passing lock."""
    try:
        from hermes_cli.kanban_db_connect import KanbanDbCorruptError
        if isinstance(exc, KanbanDbCorruptError):
            return True
    except Exception:  # pragma: no cover - import guard
        pass
    if not isinstance(exc, sqlite3.DatabaseError):
        return False
    return not any(marker in str(exc).lower() for marker in _BUSY_MARKERS)


def _published_boards() -> dict[str, dict]:
    try:
        from gateway.status import read_runtime_status
        boards = (read_runtime_status() or {}).get("kanban_boards")
    except Exception:
        return {}
    return boards if isinstance(boards, dict) else {}


def _publish(boards: dict[str, dict]) -> None:
    try:
        from gateway.status import publish_runtime_status
        publish_runtime_status(kanban_boards=boards)
    except Exception:
        pass  # Runtime health is diagnostic only; dispatch must not depend on it.


class BoardHealth:
    """Per-board outage state for one gateway. Thread-safe."""

    def __init__(
        self, *, publish: Callable[[dict], None] = _publish,
        published: Optional[Callable[[], dict]] = _published_boards,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self._publish = publish
        self._clock = clock
        self._lock = threading.Lock()
        self._boards: dict[str, dict[str, Any]] = {}
        for slug, entry in ((published() if published else None) or {}).items():
            if isinstance(entry, dict) and entry.get("status") == "unavailable" and entry.get("outage_id"):
                self._boards[str(slug)] = {"status": "unavailable", "outage_id": str(entry["outage_id"]),
                                           "since": entry.get("since"), "detail": None}

    def snapshot(self) -> dict[str, dict]:
        """What gateway health shows for each board."""
        with self._lock:
            return {slug: {k: v for k, v in entry.items() if k != "detail" and v is not None}
                    for slug, entry in self._boards.items()}

    def outage(self, slug: str) -> Optional[dict]:
        """The board's open outage (``outage_id``, ``board``, ``started_at``, ``detail``), or None."""
        with self._lock:
            entry = self._boards.get(slug)
            if not entry or entry.get("status") != "unavailable":
                return None
            return {"outage_id": entry["outage_id"], "board": slug, "started_at": entry.get("since"),
                    "detail": entry.get("detail")}

    def unreadable(self, slug: str, detail: str) -> str:
        """The dispatcher could not read ``slug``. Returns the (possibly new) outage ID."""
        from hermes_cli.kanban_run_store_outage import new_outage_id
        with self._lock:
            entry = self._boards.get(slug)
            if entry and entry.get("status") == "unavailable":
                entry["detail"] = entry.get("detail") or detail
                return entry["outage_id"]
            outage_id = new_outage_id("board")
            self._boards[slug] = {"status": "unavailable", "outage_id": outage_id,
                                  "since": int(self._clock()), "detail": detail}
        logger.error("kanban board %s is unreadable (outage %s): %s; no run card is admitted there "
                     "until it reads again", slug, outage_id, detail)
        self._publish(self.snapshot())
        return outage_id

    def readable(
        self, slug: str, conn: sqlite3.Connection, *, executor_id: Optional[str] = None,
        inflight: Callable[[], Iterable[int]] = lambda: (),
    ) -> Optional[str]:
        """The dispatcher reads ``slug`` again on ``conn``. Records an open outage on the board and
        reconciles it, then marks the board ``ok``. Returns the recorded outage ID, or None. If the
        record cannot be written the outage stays open and the next readable tick tries again."""
        outage = self.outage(slug)
        if outage is None:
            with self._lock:
                known = slug in self._boards
                self._boards[slug] = {"status": "ok"}
            if not known:
                self._publish(self.snapshot())
            return None
        from hermes_cli import kanban_epic_runs as runs
        from hermes_cli.kanban_run_store_outage import record_board_outage
        record_board_outage(conn, outage, executor_id=executor_id or runs.EXECUTOR_INSTANCE_ID,
                            inflight=list(inflight()))
        with self._lock:
            current = self._boards.get(slug) or {}
            if current.get("outage_id") == outage["outage_id"]:
                self._boards[slug] = {"status": "ok"}
        logger.info("kanban board %s reads again; outage %s recorded and reconciled", slug, outage["outage_id"])
        self._publish(self.snapshot())
        return outage["outage_id"]


__all__ = ["BoardHealth", "is_board_unreadable_error"]
