"""The owner abandons a run from its chat (hermes-agent-dkt.70).

Design Decision 9 holds a staging target "until delivery is complete or abandoned"; this is the
abandon path. ``/epic abandon`` is two steps, so a stray message never ends a run:

1. ``/epic abandon [run]`` records an ``abandon_requested`` event and replies with what would be
   stopped and what would remain. Nothing changes.
2. ``/epic abandon <run> confirm`` within :data:`CONFIRM_SECONDS` of that request abandons it.
   Without a recent request, ``confirm`` is refused.

Abandoning, in one transaction: the run gets status ``abandoned`` and ``ended_at`` (the board's
meaning of an end, as delivery does), every delivery or other step still only reserved is withdrawn
(``rejected``), and ``run_abandoned`` is recorded. Ending the run is what releases the staging hold
(:func:`~hermes_cli.kanban_run_delivery.staging_holder` counts unfinished runs only) and what makes
admission refuse every claim of its cards. Observations are not withdrawn: they settle the outcome
of a step that already ran, which is recorded whatever the run's state. Then each running card is stopped through the same
cancellation the dashboard's Terminate uses (``kanban_db.reclaim_task``: a durable stop, then the
worker is signalled). Nothing is published or deployed afterwards: an ended run runs no delivery
phase and the executor claims none of its reserved steps. A step already running is not cut off;
its outcome is still recorded. Published branches, the PR and whatever staging runs are left as they
are. dkt.66's end sweep then removes the attempt checkouts and ``wt/`` branches and reports.

A run that has already ended (delivered, or ended any other way) is refused.
"""

from __future__ import annotations

import sqlite3
import time
from typing import Any, Optional

from hermes_cli import kanban_epic_runs as runs

ABANDONED = "abandoned"
REQUEST_EVENT = "abandon_requested"
ABANDONED_EVENT = "run_abandoned"
STOPPED_EVENT = "run_abandon_stopped"
CONFIRM_SECONDS = 600
ABANDONABLE = (*runs.OPEN_RUN_STATUSES, runs.INCOMPLETE)
STOP_REASON = "run abandoned by the owner"
_IN_FLIGHT = ("running", "finished", "unknown")


def _now() -> int:
    return int(time.time())


def _ended(run: sqlite3.Row) -> str:
    return (f"Run {run['id']} has already ended ({run['status']}); there is nothing to abandon. "
            "Anything it published stays as it is.")


def _running_cards(conn: sqlite3.Connection, run_id: str) -> list[sqlite3.Row]:
    return conn.execute(
        "SELECT q.issue_id AS issue_id, t.id AS task_id FROM epic_run_requirements q JOIN tasks t ON t.id = q.task_id "
        "WHERE q.run_id = ? AND (t.status = 'running' OR t.claim_lock IS NOT NULL) ORDER BY q.id", (run_id,),
    ).fetchall()


def _accepted(conn: sqlite3.Connection, run_id: str, kind: str) -> Optional[sqlite3.Row]:
    return conn.execute(
        "SELECT * FROM epic_run_actions WHERE run_id = ? AND kind = ? AND status = 'accepted' AND outcome = 'succeeded' "
        "ORDER BY id DESC LIMIT 1", (run_id, kind)).fetchone()


def _remains(conn: sqlite3.Connection, run: sqlite3.Row) -> list[str]:
    """What abandoning leaves in place: published branches, staging, steps already under way."""
    from hermes_cli.kanban_run_delivery import _terms, staging_target
    out = []
    published = _accepted(conn, run["id"], "publish")
    if published is not None:
        result = runs.action_result(published)
        ref = result.get("published_ref") or runs.action_inputs(published).get("ref") or "the fork branch"
        out.append(f"the published branch {ref}" + (f" and its PR {result['pr_url']}" if result.get("pr_url") else "")
                   + " stay as they are")
    else:
        out.append("nothing was published")
    deployed = _accepted(conn, run["id"], "deploy")
    target = staging_target(run)
    if deployed is not None:
        revision = runs.action_result(deployed).get("deployed_revision") or runs.action_inputs(deployed).get("sha")
        out.append(f"staging target {target} still runs {str(revision)[:12]}; the run's hold on it is released")
    elif target and _terms(run).get("deploy_grant"):
        out.append(f"nothing was deployed to {target}")
    ref = _terms(run).get("integration_ref")
    if ref:
        out.append(f"the run's integration branch {ref} is left as it is")
    busy = conn.execute(
        f"SELECT kind FROM epic_run_actions WHERE run_id = ? AND kind NOT IN ('observe', 'closeout') AND status IN "
        f"({','.join('?' * len(_IN_FLIGHT))}) ORDER BY id", (run["id"], *_IN_FLIGHT)).fetchall()
    if busy:
        kinds = ", ".join(sorted({b["kind"] for b in busy}))
        out.append(f"a step already under way ({kinds}) is not cut off: its outcome is still recorded, "
                   "and nothing runs after it")
    return out


def _cards(rows: list) -> str:
    return ", ".join(f"{r['issue_id']} (card {r['task_id']})" for r in rows)


def request_abandon(conn: sqlite3.Connection, run_id: str) -> str:
    """Step 1: record the request and say what abandoning would do. Changes nothing else."""
    from hermes_cli.kanban_db import write_txn
    with write_txn(conn):
        run = runs.get_run(conn, run_id)
        if run is None or run["ended_at"] is not None:
            return _ended(run) if run is not None else f"No run {run_id}."
        if run["status"] not in ABANDONABLE:
            return f"Run {run_id} is {run['status']}; only an active, paused or incomplete run can be abandoned."
        runs._insert_event(conn, run_id, REQUEST_EVENT, {"by": "chat"})
        running = _running_cards(conn, run_id)
        remains = _remains(conn, run)
    lines = [f"Abandoning run {run_id} (epic {run['epic_id']}) ends it for good. It would:"]
    lines.append("  stop " + (_cards(running) if running else "no running card") + ";")
    lines.append("  release its staging hold and publish or deploy nothing more;")
    lines.append("  leave: " + "; ".join(remains) + ";")
    lines.append("  then remove its attempt checkouts and wt/ branches, and report.")
    lines.append(f"To abandon it, reply /epic abandon {run_id} confirm within {CONFIRM_SECONDS // 60} minutes. "
                 "Anything else leaves the run running.")
    return "\n".join(lines)


def _recent_request(conn: sqlite3.Connection, run_id: str, now: int) -> bool:
    row = conn.execute("SELECT created_at FROM epic_run_events WHERE run_id = ? AND kind = ? ORDER BY id DESC LIMIT 1",
                       (run_id, REQUEST_EVENT)).fetchone()
    return row is not None and now - int(row["created_at"]) <= CONFIRM_SECONDS


def confirm_abandon(conn: sqlite3.Connection, run_id: str, *, signal_fn=None) -> str:
    """Step 2: abandon the run (see the module doc); returns the one message for the owner."""
    from hermes_cli import kanban_db as kb
    now = _now()
    with kb.write_txn(conn):
        run = runs.get_run(conn, run_id)
        if run is None:
            return f"No run {run_id}."
        if run["ended_at"] is not None:
            return _ended(run)
        if run["status"] not in ABANDONABLE:
            return f"Run {run_id} is {run['status']}; only an active, paused or incomplete run can be abandoned."
        if not _recent_request(conn, run_id, now):
            return (f"Run {run_id} was not abandoned: no abandon request is waiting. Send /epic abandon {run_id} "
                    "first; it says what would be stopped, then confirm.")
        if conn.execute("UPDATE epic_runs SET status = ?, ended_at = ?, updated_at = ? WHERE id = ? AND ended_at IS NULL",
                        (ABANDONED, now, now, run_id)).rowcount != 1:
            return _ended(runs.get_run(conn, run_id))
        withdrawn = []
        for action in conn.execute("SELECT id, kind FROM epic_run_actions WHERE run_id = ? AND status = 'reserved' "
                                   "AND kind NOT IN ('observe', 'closeout') ORDER BY id", (run_id,)).fetchall():
            conn.execute("UPDATE epic_run_actions SET status = 'rejected', reason = ?, settled_at = ? "
                         "WHERE id = ? AND status = 'reserved'", ("run abandoned", now, action["id"]))
            runs._insert_event(conn, run_id, "action_rejected",
                               {"kind": action["kind"], "reason": "run abandoned", "withdrawn": True},
                               action_id=action["id"])
            withdrawn.append(action["kind"])
        running = _running_cards(conn, run_id)
        remains = _remains(conn, run)
        runs._insert_event(conn, run_id, ABANDONED_EVENT, {
            "by": "chat", "previous_status": run["status"], "withdrawn": withdrawn,
            "running": [r["task_id"] for r in running]})
    # The run has ended, so admission refuses every claim of its cards; now stop the running ones.
    stopped, not_stopped = [], []
    for card in running:
        try:
            ok = kb.reclaim_task(conn, card["task_id"], reason=STOP_REASON, signal_fn=signal_fn)
        except Exception:  # one card that cannot be stopped must not hide the others
            ok = False
        (stopped if ok else not_stopped).append(card)
    with kb.write_txn(conn):
        runs._insert_event(conn, run_id, STOPPED_EVENT, {"stopped": [c["task_id"] for c in stopped],
                                                        "not_stopped": [c["task_id"] for c in not_stopped]})
    from hermes_cli.kanban_run_wake import request_wake
    request_wake("run_abandoned")  # the end sweep and any run waiting on the staging target, now
    return format_abandoned(run, stopped, not_stopped, withdrawn, remains)


def format_abandoned(run: Any, stopped: list, not_stopped: list, withdrawn: list, remains: list) -> str:
    lines = [f"Run {run['id']} (epic {run['epic_id']}) is abandoned."]
    lines.append("Stopped: " + (_cards(stopped) if stopped else "no card was running") + ".")
    if not_stopped:
        lines.append(f"Could not stop: {_cards(not_stopped)}; the cleanup waits until they exit.")
    if withdrawn:
        lines.append(f"Withdrawn before they ran: {', '.join(withdrawn)}.")
    lines.append("Its staging hold is released, and nothing more is published or deployed.")
    lines.append("Left as it was: " + "; ".join(remains) + ".")
    lines.append("Its attempt checkouts and wt/ branches are removed next; a cleanup report follows.")
    return "\n".join(lines)


__all__ = ["ABANDONABLE", "ABANDONED", "ABANDONED_EVENT", "CONFIRM_SECONDS", "REQUEST_EVENT", "STOPPED_EVENT",
           "confirm_abandon", "format_abandoned", "request_abandon"]
