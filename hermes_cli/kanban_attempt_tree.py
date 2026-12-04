"""One writer per worktree (beads-epic-runner Durability Decision 6; hermes-agent-dkt.8).

A silent worker's reservation of its card is kept until the worker and every process it started
are confirmed gone. The card's worktree goes with the card: a run card's attempt checkout and an
ordinary card's ``.worktrees/<task>`` belong to that one card, so holding the claim holds the
worktree, and no new attempt can start on either.

* **Record.** A worker runs in its own session, but the tools it calls start sessions of their
  own, and a process whose parent dies is re-parented, so a tree walk after the worker is gone
  finds nothing. Each dispatcher tick (:func:`tend`, before the reclaim sweeps) therefore records
  the descendants of every live, verified, host-local worker of a running card, by PID and create
  time, against its attempt (``task_runs.id``). A sweep about to signal a worker records its tree
  once more first (:func:`record`).
* **End.** A sweep that ends an attempt (stale claim, stale heartbeat, max runtime) ends the
  attempt's recorded processes after its worker (:func:`end`: SIGTERM, then SIGKILL, which also
  ends a stopped process). The tick also ends the recorded processes of a running card
  whose worker is already gone, unless its owner may still be running the attempt.
* **Hold.** The five sweeps that release a silent worker's claim (the dead-worker sweep, the
  stale-claim sweep, the stale-heartbeat sweep, the max-runtime sweep and the orphan reconciler)
  release it only when none of the attempt's recorded processes is alive (:func:`survivors`).
  Otherwise the card stays ``running`` under the same claim, a ``reclaim_deferred`` event names
  the live PIDs, and the next tick tries again. Identity is PID plus create time, so a recycled
  PID is gone, and a zombie counts as gone.

Ordinary cards follow the same rule as run cards: they keep one worktree across attempts, so a
surviving child of the previous attempt would write into the very worktree the next attempt uses.

Only workers with a verified spawn fingerprint are walked (never a legacy or unverified row, and
never this process), and only processes recorded here are ever signalled. Rows of an attempt are
forgotten once its run has ended.
"""

from __future__ import annotations

import os
import sqlite3
import time
from typing import Any, Optional

TABLE = "kanban_attempt_processes"
# psutil reports create time as a float; the same process always reads back the same value.
_CREATE_TIME_TOLERANCE = 0.01


def _descendants(pid: int) -> list[tuple[int, float]]:
    """``(pid, create_time)`` of ``pid``'s current descendants ([] when unreadable)."""
    from agent.transports.process_tree import snapshot_descendants
    found = []
    for child in snapshot_descendants(int(pid)):
        try:
            found.append((int(child.pid), float(child.create_time())))
        except Exception:
            continue  # exited during the walk
    return found


def _live_process(pid: int, create_time: float) -> Optional[Any]:
    """The psutil handle of the recorded process when it is still that process and not a zombie."""
    try:
        import psutil
        proc = psutil.Process(int(pid))
        if abs(proc.create_time() - float(create_time)) > _CREATE_TIME_TOLERANCE:
            return None  # the PID was recycled
        if proc.status() == psutil.STATUS_ZOMBIE:
            return None
        return proc
    except Exception:
        return None


def _rows(conn: sqlite3.Connection, run_id: Optional[int]) -> list[sqlite3.Row]:
    if run_id is None:
        return []
    try:
        return conn.execute(f"SELECT pid, create_time FROM {TABLE} WHERE run_id = ? ORDER BY pid",
                            (int(run_id),)).fetchall()
    except sqlite3.OperationalError:
        return []  # a board opened before the table existed


def record(conn: sqlite3.Connection, task_id: str, run_id: Optional[int], pid: Optional[int],
           started_at: Any) -> int:
    """Record the live descendants of attempt ``run_id``'s worker; returns how many were new.
    Nothing is walked unless ``pid`` is a live worker whose spawn fingerprint still matches."""
    from hermes_cli import kanban_db as kb
    from hermes_cli import kanban_db_dispatch as kbd
    if run_id is None or not pid or int(pid) in (os.getpid(), os.getppid()):
        return 0
    if started_at is None or started_at == kbd.UNVERIFIED_WORKER_FINGERPRINT:
        return 0
    if not kbd._worker_alive(int(pid), started_at):
        return 0
    found = _descendants(int(pid))
    if not found:
        return 0
    now, new = int(time.time()), 0
    with kb.write_txn(conn):
        for child_pid, create_time in found:
            cur = conn.execute(
                f"INSERT OR IGNORE INTO {TABLE} (run_id, task_id, pid, create_time, recorded_at) "
                "VALUES (?, ?, ?, ?, ?)", (int(run_id), task_id, child_pid, create_time, now),
            )
            new += cur.rowcount
    return new


def survivors(conn: sqlite3.Connection, run_id: Optional[int]) -> list[int]:
    """PIDs of attempt ``run_id``'s recorded processes that are still alive. Read-only."""
    return [int(r["pid"]) for r in _rows(conn, run_id) if _live_process(r["pid"], r["create_time"])]


def end(conn: sqlite3.Connection, run_id: Optional[int], *, timeout: float = 1.0) -> list[int]:
    """Signal every recorded process of the attempt that is still alive (SIGTERM, then SIGKILL
    after ``timeout``); returns the PIDs still alive afterwards. Call outside a write transaction."""
    live = [p for p in (_live_process(r["pid"], r["create_time"]) for r in _rows(conn, run_id)) if p]
    if not live:
        return []
    from agent.transports.process_tree import reap_snapshotted
    reap_snapshotted(live, timeout=timeout)
    left = survivors(conn, run_id)
    for _ in range(10):  # a SIGKILLed process takes a moment to leave the table
        if not left:
            break
        time.sleep(0.1)
        left = survivors(conn, run_id)
    return left


def _forget_gone(conn: sqlite3.Connection, run_id: Optional[int]) -> None:
    """Drop the rows of a live attempt whose process has exited (its short-lived tool commands)."""
    from hermes_cli import kanban_db as kb
    gone = [(r["pid"], r["create_time"]) for r in _rows(conn, run_id)
            if not _live_process(r["pid"], r["create_time"])]
    if gone:
        with kb.write_txn(conn):
            conn.executemany(f"DELETE FROM {TABLE} WHERE run_id = ? AND pid = ? AND create_time = ?",
                             [(int(run_id), pid, ctime) for pid, ctime in gone])


def tend(conn: sqlite3.Connection) -> None:
    """One dispatcher tick, before the reclaim sweeps: record the trees of live workers, end the
    recorded processes of running cards whose worker is gone, and forget ended attempts."""
    from hermes_cli import kanban_db as kb
    from hermes_cli import kanban_db_dispatch as kbd
    from hermes_cli.kanban_owner_recovery import owner_reclaim_blocked
    host_prefix = kb._host_prefix()
    rows = conn.execute(
        "SELECT id, worker_pid, worker_started_at, claim_lock, current_run_id FROM tasks "
        "WHERE status = 'running' AND worker_pid IS NOT NULL AND current_run_id IS NOT NULL"
    ).fetchall()
    for row in rows:
        if not str(row["claim_lock"] or "").startswith(host_prefix):
            continue
        try:
            if kbd._worker_alive(row["worker_pid"], row["worker_started_at"]):
                _forget_gone(conn, row["current_run_id"])
                record(conn, row["id"], row["current_run_id"], row["worker_pid"], row["worker_started_at"])
            elif survivors(conn, row["current_run_id"]) and not owner_reclaim_blocked(conn, row["id"]):
                end(conn, row["current_run_id"])
        except Exception:
            kb._log.debug("kanban: attempt process tree upkeep failed for %s", row["id"], exc_info=True)
    try:
        if conn.execute(f"SELECT 1 FROM {TABLE} LIMIT 1").fetchone() is None:
            return
        with kb.write_txn(conn):
            conn.execute(f"DELETE FROM {TABLE} WHERE EXISTS (SELECT 1 FROM task_runs r "
                         f"WHERE r.id = {TABLE}.run_id AND r.ended_at IS NOT NULL)")
    except sqlite3.OperationalError:
        pass
