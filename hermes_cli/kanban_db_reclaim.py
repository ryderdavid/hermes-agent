"""Operator reclaim and run-card cancellation (``kanban_db.reclaim_task``).

Split out of the :mod:`hermes_cli.kanban_db` facade, which re-exports :func:`reclaim_task`;
facade helpers are late-imported so patches on ``kanban_db`` apply.

On an ordinary card a reclaim is "retry now": release the claim, restore the source phase,
reset the failure counter. On an epic run's card it is a cancellation (beads-epic-runner,
durability decision 2): a durable stop is written on the attempt's run before its worker is
signalled or its claim released, the card parks ``blocked`` behind a sticky ``stopped`` marker,
and the failure count is kept. Any sweep that ends the attempt in between reads the same stop
(``kanban_interruptions.classify_attempt_end``), so a cancellation that coincides with a
restart or crash still leaves the card stopped.
"""

from __future__ import annotations

import sqlite3
from typing import Optional

from hermes_cli.kanban_attempt import AttemptBinding, attempt_is_latest_released, attempt_is_live
from hermes_cli.kanban_interruptions import (
    CANCELLED, EndCause, append_stop, is_run_card, record_hold, stop_released_attempt,
)


def reclaim_task(
    conn: sqlite3.Connection, task_id: str, *, reason: Optional[str] = None, signal_fn=None,
    attempt: Optional[AttemptBinding] = None,
) -> bool:
    """Operator reclaim regardless of TTL: release the claim, restore the source
    phase, reset the failure counter. False when not running.

    The reclaim is bound to one attempt (run id + claim): ``attempt`` when the
    caller aimed at a specific run (the dashboard's Terminate), else the attempt
    read here. A different attempt holding the card returns False before any
    worker is signalled, and the release re-checks the binding in its txn.

    A run card is cancelled instead (module docstring). A cancellation aimed at
    an attempt that already ended, with nothing claimed since, still stops it."""
    from hermes_cli import kanban_db as kb
    row = conn.execute(
        "SELECT status, claim_lock, worker_pid, worker_started_at, current_run_id FROM tasks WHERE id = ?",
        (task_id,),
    ).fetchone()
    if not row:
        return False
    run_card = is_run_card(conn, task_id)
    if row["status"] != "running" and row["claim_lock"] is None:
        # Nothing to reclaim — already ready / blocked / done.
        return run_card and attempt is not None and stop_released_attempt(conn, task_id, attempt, reason)
    if attempt is not None and AttemptBinding.from_task_row(row) != attempt:
        # Aimed at an earlier attempt: its successor keeps running, worker included.
        return False
    prev_lock, prev_run_id = row["claim_lock"], row["current_run_id"]
    prev_attempt = AttemptBinding(int(prev_run_id), prev_lock) if prev_run_id is not None else None
    stop = EndCause(CANCELLED, detail=reason or "cancelled") if run_card else None
    if stop is not None and prev_attempt is not None and not _write_stop(conn, task_id, prev_attempt, reason):
        # A sweep released the attempt between the read above and the stop.
        return stop_released_attempt(conn, task_id, prev_attempt, reason)
    termination = kb._terminate_reclaimed_worker(
        row["worker_pid"], prev_lock, signal_fn=signal_fn, started_at=row["worker_started_at"])
    with kb.write_txn(conn):
        retry_status = kb._retry_status_for_run(conn, task_id)
        cur = conn.execute(
            "UPDATE tasks SET status = ?, claim_lock = NULL, "
            "claim_expires = NULL, worker_pid = NULL, worker_started_at = NULL "
            "WHERE id = ? AND status IN ('running', 'ready', 'blocked') "
            "AND claim_lock IS ? AND current_run_id IS ?",
            ("blocked" if stop is not None else retry_status, task_id, prev_lock, prev_run_id),
        )
        if cur.rowcount != 1:
            # A sweep ended the attempt after the stop was written; it read the stop and parked
            # the card stopped, which is this cancellation's effect.
            return (stop is not None and prev_attempt is not None
                    and attempt_is_latest_released(conn, task_id, prev_attempt)
                    and kb._task_status(conn, task_id) == "blocked")
        run_id = kb._record_reclaim(
            conn, task_id, {**termination, **({"end_cause": stop.as_metadata()} if stop else {})},
            error=f"manual_reclaim: {reason}" if reason else f"manual_reclaim lock={prev_lock}",
            payload={"manual": True, "reason": reason, "prev_lock": prev_lock, "retry_status": retry_status},
            expected_run_id=prev_run_id,
        )
        if stop is not None:
            record_hold(conn, task_id, stop, run_id)
    if stop is not None:
        return True  # a cancellation keeps the failure count
    # Operator intervention = fresh retry budget (own txn, runs after commit),
    # bound to the attempt just released so a successor's count is untouched.
    kb._clear_failure_counter(conn, task_id, attempt=prev_attempt)
    return True


def _write_stop(conn: sqlite3.Connection, task_id: str, attempt: AttemptBinding, reason: Optional[str]) -> bool:
    """The durable stop, committed before the worker is signalled; False when ``attempt`` no
    longer holds the card."""
    from hermes_cli import kanban_db as kb
    with kb.write_txn(conn):
        if not attempt_is_live(conn, task_id, attempt):
            return False
        append_stop(conn, task_id, attempt.run_id, reason)
    return True
