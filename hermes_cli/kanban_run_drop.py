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

**A drop racing an integration** (hermes-agent-dkt.73). An ``integrate`` the executor has already
claimed cannot be withdrawn, and if it succeeds the integration ref has moved by compare-and-swap:
the run's head must follow it, so the dropped issue's change would be delivered. So an answer that
would retire an issue waits while an integrate of that issue (its own card's or a repair card's) is
running, finished but not yet judged, or unknown (:func:`answer_waits`): the answer stays
answered, the owner is told once that it waits, and the next run step offers it again. Waiting
blocks delivery (an answered question still blocks). Once the integrate settles:

* it did not move the ref (a conflict, failing checks, a hold, or it could not run): the drop
  applies as usual;
* it integrated: the change is on the integration branch and the run cannot take it back out, so
  the issue is not dropped. It stays in the required set and the owner is asked
  (:func:`ask_integrated`, question ``integrated_before_drop:``) before anything is delivered: answer
  to deliver the run with it, or end the run with ``/epic abandon``.

The closed-elsewhere ``verify`` answer retires the issue's run work the same way (its running attempt
is stopped through :func:`retire_issue`), and waits for an integration in flight the same way.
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
# An integrate in one of these states may still move (or already moved) the integration ref.
_INTEGRATE_IN_FLIGHT = ("running", "finished", "unknown")
INTEGRATED_BEFORE_DROP_PREFIX = "integrated_before_drop:"
ANSWER_WAITS_EVENT = "answer_waits_for_integration"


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


def _archive(conn: sqlite3.Connection, task_id: str, reason: str = STOP_REASON) -> bool:
    from hermes_cli import kanban_db as kb
    if conn.execute(
            "UPDATE tasks SET status = 'archived', claim_lock = NULL, claim_expires = NULL WHERE id = ? "
            f"AND claim_lock IS NULL AND status IN ({','.join('?' * len(_RETIRABLE))})",
            (task_id, *_RETIRABLE)).rowcount != 1:
        return False
    kb._append_event(conn, task_id, "archived", {"reason": reason})
    return True


def _withdraw_steps(ctx: runs.RunStepContext, handoff_ids: set[str], reason: str) -> None:
    """Withdraw each commit, verify or integrate step still only reserved for a retired handoff."""
    for action in ctx.conn.execute(
            f"SELECT * FROM epic_run_actions WHERE run_id = ? AND status = 'reserved' AND kind IN "
            f"({','.join('?' * len(_HANDOFF_STEPS))}) ORDER BY id", (ctx.run_id, *_HANDOFF_STEPS)).fetchall():
        if str(runs.action_inputs(action).get("handoff_id") or "") not in handoff_ids:
            continue
        if ctx.conn.execute("UPDATE epic_run_actions SET status = 'rejected', reason = ?, settled_at = ? "
                            "WHERE id = ? AND status = 'reserved'", (reason, ctx.now, action["id"])).rowcount:
            ctx.event("action_rejected", {"kind": action["kind"], "reason": reason, "withdrawn": True},
                      action_id=action["id"])
            ctx.result.rejected.append(action["id"])


def _stop_after_commit(conn: sqlite3.Connection, task_id: str, attempt, reason: str) -> None:
    """Once the drop has committed: stop the attempt (durable stop, then the worker is signalled,
    then the claim is released) and archive the stopped card."""
    from hermes_cli import kanban_db as kb
    try:
        kb.reclaim_task(conn, task_id, reason=reason, attempt=attempt)
    finally:
        with kb.write_txn(conn):
            _archive(conn, task_id, reason)


def _close_questions(ctx: runs.RunStepContext, issue_id: str, task_ids: list[str], note: str,
                     reason: str) -> list[int]:
    marks = ",".join("?" * len(task_ids)) or "NULL"
    closed = []
    for q in ctx.conn.execute(
            f"SELECT id, question_key FROM epic_run_questions WHERE run_id = ? AND status = 'pending' AND kind != ? "
            f"AND (issue_id = ? OR task_id IN ({marks})) ORDER BY id",
            (ctx.run_id, _OBSERVATION_KIND, issue_id, *task_ids)).fetchall():
        if ctx.conn.execute(
                "UPDATE epic_run_questions SET status = 'consumed', answer = ?, consumed_at = ? "
                "WHERE id = ? AND status = 'pending'",
                (f"(closed: {note})", ctx.now, q["id"])).rowcount:
            ctx.event(QUESTION_CLOSED_EVENT, {"question_id": int(q["id"]), "question_key": q["question_key"],
                                              "issue_id": issue_id, "reason": reason})
            closed.append(int(q["id"]))
    return closed


def retire_issue(ctx: runs.RunStepContext, issue_id: str, *, reason: str = STOP_REASON,
                 note: Optional[str] = None) -> dict:
    """Retire everything of ``issue_id``, whose row was just made ``dropped`` (or ``verify_elsewhere``:
    its run work is no longer wanted), see the module doc. ``reason`` is recorded on the stop and the
    withdrawn steps, ``note`` on the questions closed. Returns the cards being stopped and the
    questions closed."""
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
            handoff.supersede_dropped_in_txn(conn, req, reason=reason)
            retired.add(str(req["handoff_id"]))
        task = conn.execute("SELECT status, claim_lock, current_run_id FROM tasks WHERE id = ?", (task_id,)).fetchone()
        if task is None:
            continue
        if task["status"] == "running" or task["claim_lock"] is not None:
            attempt = (AttemptBinding(int(task["current_run_id"]), task["claim_lock"])
                       if task["current_run_id"] is not None else None)
            if attempt is not None and attempt_is_live(conn, task_id, attempt):
                append_stop(conn, task_id, attempt.run_id, reason)  # durable with the drop itself
            ctx.after_commit(lambda t=task_id, a=attempt: _stop_after_commit(conn, t, a, reason))
            stopped.append(task_id)
        else:
            _archive(conn, task_id, reason)
    _withdraw_steps(ctx, retired, reason)
    note = note or f"{issue_id} was dropped from the run's scope"
    return {"stopped": stopped, "closed_questions": _close_questions(ctx, issue_id, task_ids, note, reason)}


# --------------------------------------------------------------------------
# A drop racing an integration (hermes-agent-dkt.73)
# --------------------------------------------------------------------------

def integrate_in_flight(conn: sqlite3.Connection, run_id: str, issue_id: str) -> Optional[sqlite3.Row]:
    """An ``integrate`` of ``issue_id`` (its own card's or a repair card's: the action names the root
    issue) that the executor already claimed and whose result is not yet judged. A reserved one is
    not in flight: :func:`retire_issue` withdraws it before the executor can claim it."""
    for action in conn.execute(
            f"SELECT * FROM epic_run_actions WHERE run_id = ? AND kind = 'integrate' AND status IN "
            f"({','.join('?' * len(_INTEGRATE_IN_FLIGHT))}) ORDER BY id", (run_id, *_INTEGRATE_IN_FLIGHT)):
        if runs.action_inputs(action).get("issue_id") == issue_id:
            return action
    return None


def answer_waits(ctx: runs.RunStepContext, issue_id: str, question: sqlite3.Row, choice: str) -> bool:
    """True when the owner's ``choice`` (``drop`` or ``verify``) about ``issue_id`` must wait for an
    integration of it already in flight; the owner is told once. The caller returns
    :data:`~hermes_cli.kanban_epic_run_chat.DEFER`, so the answer is offered again next step."""
    action = integrate_in_flight(ctx.conn, ctx.run_id, issue_id)
    if action is None:
        return False
    _, created = runs.record_message(ctx.conn, ctx.run_id, f"answer_waits:{question['id']}", (
        f"Run {ctx.run_id}: your answer {choice} to question #{question['id']} waits. An integration of "
        f"{issue_id} is already running and may still land on the integration branch; your answer is "
        "applied once it settles. Nothing is delivered meanwhile."), kind="notice")
    if created:
        ctx.event(ANSWER_WAITS_EVENT, {"issue_id": issue_id, "question_id": int(question["id"]), "choice": choice},
                  action_id=action["id"])
    return True


def ask_integrated(ctx: runs.RunStepContext, issue_id: str, question: sqlite3.Row, sha: str) -> None:
    """The owner answered drop for ``issue_id``, but it is integrated: its change is on the
    integration branch (at or before ``sha``) and cannot be taken back out. It stays in the required
    set, and the owner is asked before anything is delivered (the question blocks the issue)."""
    runs.record_question(ctx.conn, ctx.run_id, f"{INTEGRATED_BEFORE_DROP_PREFIX}{issue_id}:{question['id']}", (
        f"You answered drop to question #{question['id']}, but {issue_id} was integrated (commit {sha[:12]}) "
        "before the drop could apply, so its change is on the integration branch. The run cannot take an "
        f"integrated change back out, so {issue_id} stays in the required set and nothing is delivered until "
        f"you answer. Answer to deliver the run with it, or end the run instead with /epic abandon {ctx.run_id} "
        "confirm."), issue_id=issue_id)
    ctx.event("drop_refused_integrated", {"issue_id": issue_id, "question_id": int(question["id"]),
                                          "integrated_sha": sha})


def consume_integrated_before_drop(ctx: runs.RunStepContext, question: sqlite3.Row) -> None:
    """Answer consumer for ``integrated_before_drop:`` questions: any answer lets delivery go on with
    the issue in the required set (ending the run is ``/epic abandon``, not an answer)."""
    runs.record_message(ctx.conn, ctx.run_id, f"integrated_before_drop_answer:{question['id']}", (
        f"Run {ctx.run_id}: {question['issue_id']} stays in the required set and is delivered with the run."),
        kind="notice")


__all__ = ["ANSWER_WAITS_EVENT", "DROPPED", "INTEGRATED_BEFORE_DROP_PREFIX", "QUESTION_CLOSED_EVENT",
           "STOP_REASON", "answer_waits", "ask_integrated", "consume_integrated_before_drop",
           "integrate_in_flight", "issue_dropped", "retire_issue"]
