"""Attempt binding for Kanban terminal writes.

Every write that ends, charges, stops or releases an attempt names the attempt it is for (the
``task_runs`` id plus the claim it held) and compares both in its own write transaction, so a late
write from an earlier attempt does nothing (beads-epic-runner, durability decision 1).

Two checks, one per shape of write:

* :func:`attempt_is_live` — the attempt still holds the card. Used by writes that end a live
  attempt: iteration exhaustion, spawn failure, cancellation, and the run step's own writes.
* :func:`attempt_is_latest_released` — the attempt was already released by the caller's earlier
  transaction and nothing has claimed the card since. Used by the charge that follows a crash,
  timeout or stale-claim release in its own transaction.

:func:`bound_attempt_txn` is the hook point for callers outside this package (the epic runner's
run step): it opens the write transaction and reports whether the attempt still owns the card.
"""

from __future__ import annotations

import contextlib
import os
import sqlite3
from dataclasses import dataclass
from typing import Iterator, Optional


@dataclass(frozen=True)
class AttemptBinding:
    """One attempt's identity: its run row and the claim it was granted. ``claim_lock`` is
    compared with SQL ``IS``, so ``None`` asserts the attempt held no claim (orphaned rows)."""

    run_id: int
    claim_lock: Optional[str]

    @classmethod
    def from_task_row(cls, row) -> Optional[AttemptBinding]:
        """The attempt a ``tasks`` row (``current_run_id`` + ``claim_lock``) names; None when no run is open."""
        run_id = row["current_run_id"]
        return cls(int(run_id), row["claim_lock"]) if run_id is not None else None


def binding_from_worker_env(task_id: str) -> Optional[AttemptBinding]:
    """The attempt the dispatcher pinned into this worker's env (``HERMES_KANBAN_RUN_ID`` +
    ``HERMES_KANBAN_CLAIM_LOCK``), only when the worker is scoped to ``task_id``. None when either
    is missing or malformed: an unbound worker cannot prove which attempt it is, so its terminal
    writes fail closed (the same rule ``tools/kanban_tools`` applies to lifecycle tools)."""
    if (os.environ.get("HERMES_KANBAN_TASK") or "").strip() != task_id:
        return None
    raw_run = (os.environ.get("HERMES_KANBAN_RUN_ID") or "").strip()
    claim = (os.environ.get("HERMES_KANBAN_CLAIM_LOCK") or "").strip()
    if not raw_run or not claim:
        return None
    try:
        return AttemptBinding(int(raw_run), claim)
    except ValueError:
        return None


def attempt_is_live(conn: sqlite3.Connection, task_id: str, attempt: AttemptBinding) -> bool:
    """True when ``attempt`` still holds the card (its run is the open run, under the same
    claim). Call inside the write transaction that performs the terminal write."""
    row = conn.execute(
        "SELECT 1 FROM tasks WHERE id = ? AND current_run_id = ? AND claim_lock IS ?",
        (task_id, int(attempt.run_id), attempt.claim_lock),
    ).fetchone()
    return row is not None


def attempt_is_latest_released(conn: sqlite3.Connection, task_id: str, attempt: AttemptBinding) -> bool:
    """True when ``attempt``'s run has ended under the same claim, no run is open, and no later
    run exists: the release the caller committed is still the card's latest event of ownership.
    A charge that follows a release in its own transaction must check this, or it lands on
    whichever attempt claimed the card in between. Call inside the charging transaction."""
    row = conn.execute(
        "SELECT 1 FROM tasks t JOIN task_runs r ON r.id = ? AND r.task_id = t.id "
        "WHERE t.id = ? AND t.current_run_id IS NULL AND t.claim_lock IS NULL "
        "  AND r.ended_at IS NOT NULL AND r.claim_lock IS ? "
        "  AND NOT EXISTS (SELECT 1 FROM task_runs n WHERE n.task_id = t.id AND n.id > r.id)",
        (int(attempt.run_id), task_id, attempt.claim_lock),
    ).fetchone()
    return row is not None


@contextlib.contextmanager
def bound_attempt_txn(conn: sqlite3.Connection, task_id: str, attempt: AttemptBinding) -> Iterator[bool]:
    """Open a write transaction and yield whether ``attempt`` still holds the card. On False the
    caller writes nothing: the attempt was superseded and its write must have no effect."""
    from hermes_cli.kanban_db_connect import write_txn

    with write_txn(conn):
        yield attempt_is_live(conn, task_id, attempt)
