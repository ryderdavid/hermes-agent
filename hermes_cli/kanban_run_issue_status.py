"""What each issue of an epic run is doing now, for ``/epic status`` (hermes-agent-dkt.54).

One entry per requirement row (repair cards included), read from the board alone:

* **waiting to start**: no card yet, a ``todo`` card behind a dependency, or a ``ready`` card with
  the reason the admission check or the dispatcher gives (``kanban_run_admission.waiting_reason``);
* **running**: a claimed attempt, with its route (the chat adds heartbeat and checkpoint);
* **handed off**: the worker saved its handoff and the runner has not stamped it yet;
* **verifying**: the runner committed the handoff and verification has not accepted it;
* **accepted, waiting to integrate**: verified, with why it is not integrating yet;
* **integrating**: an integrate action for its handoff is in flight;
* **integrated** (not yet closed in Beads) and **done** (closed in Beads, or done outside the run);
* **parked** (its charged attempts ran out, or its elapsed-time cap was reached) or **blocked**
  waiting on the owner for any other reason (an unlisted command, a termination, a discovery, a
  worker's block), with why (``kanban_run_incomplete.block_cause``); **dropped from scope**.

Attempt numbers are the card's own (``kanban_run_cards.card_attempt``): 1 for its first attempt.
"""

from __future__ import annotations

import json
import sqlite3
from typing import Any, Optional

WAITING = "waiting to start"
RUNNING = "running"
HANDED_OFF = "handed off"
VERIFYING = "verifying"
ACCEPTED = "accepted, waiting to integrate"
INTEGRATING = "integrating"
INTEGRATED = "integrated"
PARKED = "parked"
BLOCKED = "blocked"
DONE = "done"
DROPPED = "dropped from scope"
IN_REVIEW = "in review"

_OUTSTANDING = ("reserved", "running", "finished", "unknown")


def _short(sha: Optional[str]) -> str:
    return (sha or "?")[:12]


def _route(route: Optional[dict]) -> str:
    if not route:
        return ""
    lane = f" ({route['lane']})" if route.get("lane") else ""
    return f"on {route['provider']} {route['model']}{lane}"


def _newest_handoff(conn: sqlite3.Connection, task_id: str) -> Optional[sqlite3.Row]:
    try:
        return conn.execute("SELECT * FROM epic_run_handoffs WHERE task_id = ? "
                            "ORDER BY requested_at DESC, rowid DESC LIMIT 1", (task_id,)).fetchone()
    except sqlite3.OperationalError:
        return None


def _in_flight(conn: sqlite3.Connection, run_id: str, kind: str, handoff_id: str) -> Optional[sqlite3.Row]:
    """The newest outstanding ``kind`` action of the handoff (keys start ``<kind>:<handoff id>:``)."""
    prefix = f"{kind}:{handoff_id}:"
    return conn.execute(
        f"SELECT * FROM epic_run_actions WHERE run_id = ? AND kind = ? AND substr(action_key, 1, ?) = ? "
        f"AND status IN ({','.join('?' * len(_OUTSTANDING))}) ORDER BY id DESC LIMIT 1",
        (run_id, kind, len(prefix), prefix, *_OUTSTANDING),
    ).fetchone()


def _closed_in_beads(conn: sqlite3.Connection, run_id: str) -> set[str]:
    from hermes_cli.kanban_run_release import CLOSE_EVENT
    closed = set()
    for row in conn.execute("SELECT payload FROM epic_run_events WHERE run_id = ? AND kind = ?", (run_id, CLOSE_EVENT)):
        try:
            payload = json.loads(row["payload"] or "{}")
        except ValueError:
            continue
        if isinstance(payload, dict) and payload.get("closed") and payload.get("issue_id"):
            closed.add(str(payload["issue_id"]))
    return closed


def _why_not_integrating(conn: sqlite3.Connection, run: sqlite3.Row, task_id: str, handoff_id: str) -> str:
    from hermes_cli import kanban_run_integrate as ri
    member = ri._member(conn, run["id"], task_id)
    if member is not None:
        repair = ri.open_repair(conn, run["id"], member["root_issue"], member["id"])
        if repair is not None:
            return f"its repair {repair['issue_id']} (card {repair['task_id']}) must integrate first"
    if ri._held(conn, run["id"]):
        return "integration is held until a question is answered"
    if any(ri._final(a) for a in ri._rounds(conn, run["id"], handoff_id, run["expected_head"] or "")):
        return "it did not integrate on the current head; it waits for a repair or a new head"
    busy = conn.execute(
        f"SELECT 1 FROM epic_run_actions WHERE run_id = ? AND kind = ? AND status IN ({','.join('?' * len(_OUTSTANDING))}) "
        "LIMIT 1", (run["id"], ri.INTEGRATE_KIND, *_OUTSTANDING)).fetchone()
    return "another issue is integrating" if busy else "it integrates on the next run step"


def _waiting(conn: sqlite3.Connection, card: sqlite3.Row, handoff: Optional[sqlite3.Row],
             handoff_attempt: Optional[int]) -> str:
    """Why the card's next attempt has not started."""
    from hermes_cli import kanban_run_admission as adm
    if card["status"] == "todo":
        detail = adm.dependency_detail(conn, card["task_id"])
    elif card["status"] == "ready":
        reason, why = adm.waiting_reason(conn, card)
        detail = f"{reason}: {why}"
    else:
        detail = f"its card is {card['status']}"
    if handoff is not None and handoff["status"] == "rejected" and handoff["reason"]:
        detail += f"; attempt {handoff_attempt}'s handoff was rejected: {handoff['reason']}"
    capped = _capped_attempt(conn, card["task_id"])
    if capped is not None:
        detail += f"; attempt {capped[0]} {capped[1]}"
    return detail


def _capped_attempt(conn: sqlite3.Connection, task_id: str) -> Optional[tuple[int, str]]:
    """``(attempt, why)`` when the card's newest ended attempt stopped at its model-call cap
    (hermes-agent-dkt.76), else None."""
    from hermes_cli.kanban_budget import is_iteration_cap_error
    from hermes_cli.kanban_run_cards import card_attempt
    last = conn.execute("SELECT id, outcome, error FROM task_runs WHERE task_id = ? AND ended_at IS NOT NULL "
                        "ORDER BY id DESC LIMIT 1", (task_id,)).fetchone()
    if last is None or last["outcome"] != "timed_out" or not is_iteration_cap_error(last["error"]):
        return None
    return card_attempt(conn, task_id, last["id"]), last["error"]


def issue_phase(conn: sqlite3.Connection, run: sqlite3.Row, row: sqlite3.Row,
                closed: Optional[set[str]] = None) -> dict[str, Any]:
    """``{issue_id, task_id, phase, attempt, detail}`` for one requirement row."""
    from hermes_cli import kanban_run_handoff as rh
    from hermes_cli.kanban_run_cards import card_attempt
    from hermes_cli.kanban_run_delivery import DROPPED as REQ_DROPPED, VERIFY_ELSEWHERE
    from hermes_cli.kanban_run_incomplete import block_cause
    out: dict[str, Any] = {"issue_id": row["issue_id"], "task_id": row["task_id"], "attempt": None, "detail": ""}

    def phase(name: str, detail: str = "", attempt: Optional[int] = None) -> dict[str, Any]:
        return {**out, "phase": name, "detail": detail, "attempt": attempt}

    if row["requirement"] == REQ_DROPPED:
        return phase(DROPPED)
    task_id = row["task_id"]
    card = conn.execute("SELECT id AS task_id, status, assignee, current_run_id FROM tasks WHERE id = ?",
                        (task_id,)).fetchone() if task_id else None
    if row["requirement"] == VERIFY_ELSEWHERE:
        return phase(DONE, "closed outside the run; the final combined check verifies it")
    if card is None:
        return phase(WAITING, "no card yet: cards are made once the run's Beads check passes")
    status = card["status"]
    current = card_attempt(conn, task_id, card["current_run_id"])
    attempts = int(conn.execute("SELECT COUNT(*) FROM task_runs WHERE task_id = ?", (task_id,)).fetchone()[0])
    handoff = _newest_handoff(conn, task_id)
    handoff_attempt = card_attempt(conn, task_id, handoff["attempt_run_id"]) if handoff is not None else None

    if status in ("done", "archived"):
        sha = row["integrated_sha"]
        if not sha:
            return phase(DONE, f"its card is {status}")
        issue = row["repair_of"] or row["issue_id"]
        if issue in (closed if closed is not None else _closed_in_beads(conn, run["id"])):
            return phase(DONE, f"integrated at {_short(sha)} and closed in Beads", handoff_attempt)
        return phase(INTEGRATED, f"integrated at {_short(sha)}", handoff_attempt)
    if status == "running":
        if (handoff is not None and handoff["status"] == rh.REQUESTED
                and handoff["attempt_run_id"] == card["current_run_id"]):
            if rh.blocking_item(handoff) is not None:
                return phase(HANDED_OFF, "the worker stopped blocked on a discovery; the runner parks the card "
                             "once the worker exits", current)
            committing = _in_flight(conn, run["id"], rh.COMMIT_KIND, handoff["handoff_id"])
            return phase(HANDED_OFF, "the runner is committing its work" if committing
                         else "the runner commits its work once the worker exits", current)
        from hermes_cli.kanban_epic_run_routes import attempt_route
        return phase(RUNNING, _route(attempt_route(conn, card["current_run_id"])), current)
    if status == "review" and handoff is not None and handoff["status"] in rh.STAMPED_STATUSES:
        sha = _short(handoff["candidate_commit"])
        if handoff["status"] == rh.STAMPED:
            return phase(VERIFYING, f"checking commit {sha}", handoff_attempt)
        from hermes_cli.kanban_run_integrate import INTEGRATE_KIND
        if _in_flight(conn, run["id"], INTEGRATE_KIND, handoff["handoff_id"]) is not None:
            return phase(INTEGRATING, f"merging commit {sha} onto {_short(run['expected_head'])}", handoff_attempt)
        return phase(ACCEPTED, f"commit {sha} passed verification; "
                     + _why_not_integrating(conn, run, task_id, handoff["handoff_id"]), handoff_attempt)
    if status == "blocked":
        # Parked only for the spec's parking reasons; any other block waits on the owner and says
        # why (an unlisted command, a termination, a discovery...; hermes-agent-dkt.68).
        on_discovery = handoff is not None and handoff["status"] == "blocked"
        cause = block_cause(conn, task_id)
        return phase(PARKED if cause["parked"] and not on_discovery else BLOCKED, cause["why"],
                     handoff_attempt if on_discovery else (attempts or None))
    if status == "review":
        return phase(IN_REVIEW, "its card is in review without a run handoff", attempts or None)
    return phase(WAITING, _waiting(conn, card, handoff, handoff_attempt), attempts + 1)


def issue_phases(conn: sqlite3.Connection, run_id: str) -> list[dict[str, Any]]:
    """Every issue of the run (repair cards included) with its current phase, in requirement order."""
    from hermes_cli import kanban_epic_runs as runs
    run = runs.get_run(conn, run_id)
    if run is None:
        raise ValueError(f"no such run {run_id}")
    rows = conn.execute(
        "SELECT issue_id, task_id, status AS requirement, integrated_sha, repair_of "
        "FROM epic_run_requirements WHERE run_id = ? ORDER BY id", (run_id,)).fetchall()
    closed = _closed_in_beads(conn, run_id)
    return [issue_phase(conn, run, row, closed) for row in rows]


__all__ = ["ACCEPTED", "BLOCKED", "DONE", "DROPPED", "HANDED_OFF", "INTEGRATED", "INTEGRATING", "IN_REVIEW",
           "PARKED", "RUNNING", "VERIFYING", "WAITING", "issue_phase", "issue_phases"]
