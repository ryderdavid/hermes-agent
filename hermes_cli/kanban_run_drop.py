"""Dropping a required issue stops its work (hermes-agent-dkt.72).

A drop (the owner's ``drop`` answer to an elapsed-cap, closed-elsewhere or verify-elsewhere
question; :func:`hermes_cli.kanban_run_delivery.drop_requirement`) makes the issue's requirement row
``dropped``. :func:`retire_issue` then retires everything of the issue, in the same run-step
transaction:

* every open handoff of its cards (requested, stamped or accepted) is superseded, and each commit,
  verify or integrate step reserved for one is withdrawn before the executor can claim it, so a
  handoff saved just before the drop is never committed;
* a running attempt gets the durable stop (``stop_requested``) now, and once the transaction commits
  it is stopped through the same cancellation ``/epic abandon`` and the dashboard's Terminate use
  (``kanban_db.reclaim_task``); the stopped card is then archived;
* a waiting or stamped card is archived, so no writer is admitted for the issue again;
* every question still pending about the issue (for example the elapsed-cap question of each of its
  other parked cards) is closed. Observation questions are left alone: they settle what staging
  showed.

As belt and braces, the handoff, verify and integrate phases refuse work for a card whose issue is
dropped (:func:`issue_dropped`), in case its worker finishes in the same step as the drop. A step
the executor already started is not cut off; its result is ignored for the dropped issue.
"""

from __future__ import annotations

import logging
import sqlite3
from typing import Optional

from hermes_cli import kanban_epic_runs as runs

_log = logging.getLogger(__name__)

DROPPED = "dropped"
STOP_REASON = "its issue was dropped from the run's scope"
QUESTION_CLOSED_EVENT = "question_closed"
_OPEN_HANDOFF = ("requested", "stamped", "accepted")
_HANDOFF_STEPS = ("commit", "verify", "integrate")
_RETIRABLE = ("triage", "todo", "ready", "blocked", "review")
_OBSERVATION_KIND = "observation"


def issue_dropped(conn: sqlite3.Connection, run_id: str, task_id: Optional[str]) -> bool:
    """True when ``task_id`` is a card (its own or a repair card) of an issue the run dropped."""
    if not task_id:
        return False
    row = conn.execute("SELECT COALESCE(repair_of, issue_id) AS root FROM epic_run_requirements "
                       "WHERE run_id = ? AND task_id = ? ORDER BY id DESC LIMIT 1", (run_id, task_id)).fetchone()
    return row is not None and conn.execute(
        "SELECT 1 FROM epic_run_requirements WHERE run_id = ? AND issue_id = ? AND repair_of IS NULL AND status = ?",
        (run_id, row["root"], DROPPED)).fetchone() is not None


def _cards(conn: sqlite3.Connection, run_id: str, issue_id: str) -> list[str]:
    return [r["task_id"] for r in conn.execute(
        "SELECT task_id FROM epic_run_requirements WHERE run_id = ? AND task_id IS NOT NULL AND "
        "((issue_id = ? AND repair_of IS NULL) OR repair_of = ?) ORDER BY id", (run_id, issue_id, issue_id))]


def _archive(conn: sqlite3.Connection, task_id: str) -> bool:
    from hermes_cli import kanban_db as kb
    if conn.execute(
            "UPDATE tasks SET status = 'archived', claim_lock = NULL, claim_expires = NULL WHERE id = ? "
            f"AND claim_lock IS NULL AND status IN ({','.join('?' * len(_RETIRABLE))})",
            (task_id, *_RETIRABLE)).rowcount != 1:
        return False
    kb._append_event(conn, task_id, "archived", {"reason": STOP_REASON})
    return True


def _withdraw_steps(ctx: runs.RunStepContext, handoff_ids: set[str]) -> None:
    """Withdraw each commit, verify or integrate step still only reserved for a retired handoff."""
    for action in ctx.conn.execute(
            f"SELECT * FROM epic_run_actions WHERE run_id = ? AND status = 'reserved' AND kind IN "
            f"({','.join('?' * len(_HANDOFF_STEPS))}) ORDER BY id", (ctx.run_id, *_HANDOFF_STEPS)).fetchall():
        if str(runs.action_inputs(action).get("handoff_id") or "") not in handoff_ids:
            continue
        if ctx.conn.execute("UPDATE epic_run_actions SET status = 'rejected', reason = ?, settled_at = ? "
                            "WHERE id = ? AND status = 'reserved'", (STOP_REASON, ctx.now, action["id"])).rowcount:
            ctx.event("action_rejected", {"kind": action["kind"], "reason": STOP_REASON, "withdrawn": True},
                      action_id=action["id"])
            ctx.result.rejected.append(action["id"])


def _stop_after_commit(conn: sqlite3.Connection, task_id: str, attempt) -> None:
    """Once the drop has committed: stop the attempt (durable stop, then the worker is signalled,
    then the claim is released) and archive the stopped card."""
    from hermes_cli import kanban_db as kb
    try:
        kb.reclaim_task(conn, task_id, reason=STOP_REASON, attempt=attempt)
    finally:
        with kb.write_txn(conn):
            _archive(conn, task_id)


def _close_questions(ctx: runs.RunStepContext, issue_id: str, task_ids: list[str]) -> list[int]:
    marks = ",".join("?" * len(task_ids)) or "NULL"
    closed = []
    for q in ctx.conn.execute(
            f"SELECT id, question_key FROM epic_run_questions WHERE run_id = ? AND status = 'pending' AND kind != ? "
            f"AND (issue_id = ? OR task_id IN ({marks})) ORDER BY id",
            (ctx.run_id, _OBSERVATION_KIND, issue_id, *task_ids)).fetchall():
        if ctx.conn.execute(
                "UPDATE epic_run_questions SET status = 'consumed', answer = ?, consumed_at = ? "
                "WHERE id = ? AND status = 'pending'",
                (f"(closed: {issue_id} was dropped from the run's scope)", ctx.now, q["id"])).rowcount:
            ctx.event(QUESTION_CLOSED_EVENT, {"question_id": int(q["id"]), "question_key": q["question_key"],
                                              "issue_id": issue_id, "reason": STOP_REASON})
            closed.append(int(q["id"]))
    return closed


def retire_issue(ctx: runs.RunStepContext, issue_id: str) -> dict:
    """Retire everything of ``issue_id``, whose row was just made ``dropped`` (see the module doc).
    Returns the cards being stopped and the questions closed."""
    from hermes_cli import kanban_run_handoff as handoff
    from hermes_cli.kanban_attempt import AttemptBinding, attempt_is_live
    from hermes_cli.kanban_interruptions import append_stop
    conn = ctx.conn
    task_ids = _cards(conn, ctx.run_id, issue_id)
    retired: set[str] = set()
    stopped = []
    for task_id in task_ids:
        for req in conn.execute(
                f"SELECT * FROM epic_run_handoffs WHERE run_id = ? AND task_id = ? AND status IN "
                f"({','.join('?' * len(_OPEN_HANDOFF))}) ORDER BY requested_at", (ctx.run_id, task_id, *_OPEN_HANDOFF)
        ).fetchall():
            handoff.supersede_dropped_in_txn(conn, req)
            retired.add(str(req["handoff_id"]))
        task = conn.execute("SELECT status, claim_lock, current_run_id FROM tasks WHERE id = ?", (task_id,)).fetchone()
        if task is None:
            continue
        if task["status"] == "running" or task["claim_lock"] is not None:
            attempt = (AttemptBinding(int(task["current_run_id"]), task["claim_lock"])
                       if task["current_run_id"] is not None else None)
            if attempt is not None and attempt_is_live(conn, task_id, attempt):
                append_stop(conn, task_id, attempt.run_id, STOP_REASON)  # durable with the drop itself
            ctx.after_commit(lambda t=task_id, a=attempt: _stop_after_commit(conn, t, a))
            stopped.append(task_id)
        else:
            _archive(conn, task_id)
    _withdraw_steps(ctx, retired)
    return {"stopped": stopped, "closed_questions": _close_questions(ctx, issue_id, task_ids)}


__all__ = ["DROPPED", "QUESTION_CLOSED_EVENT", "STOP_REASON", "issue_dropped", "retire_issue"]
