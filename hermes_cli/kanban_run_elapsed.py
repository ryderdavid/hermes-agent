"""The per-issue elapsed-time cap (beads-epic-runner Decision 10, Durability Decision 4;
hermes-agent-dkt.48).

An issue is parked when its elapsed-time cap is reached, as well as when its charged attempts run
out without progress (:mod:`hermes_cli.kanban_run_handoff`). The cap is wall-clock time since the
issue's first attempt started, across every retry and repair card of the issue
(:func:`hermes_cli.kanban_budget.elapsed_cap_reached`). Every attempt counts here, uncharged ones
included: a free interruption costs no charge, but it still takes time.

The cap is the run's confirmed ``terms["card_limits"]["issue_elapsed_cap_seconds"]``, else the
``kanban`` config, else the budget default. Each run step parks a card of a capped issue that is
waiting to be dispatched (``ready`` or ``todo``): it becomes ``blocked`` with a ``blocked`` event
whose reason names the cap, the time taken and the last evidence (so the block is sticky and
"waiting on parked <id>" says why), and the run gets one question for that card. A running attempt
is never cut short (its runtime limit bounds it), and a card in review is left to finish handing
off or integrating; a card that comes back from either is parked before it is dispatched again.

Answering the question unblocks only that card, and the owner's unblock restarts the issue's clock:
attempts started before it no longer count. Unblocking the card any other way does the same. An
answer that starts with ``drop`` instead takes the issue out of the run's scope
(:func:`consume_answer`, hermes-agent-dkt.60): the same path as a closed-elsewhere ``drop``
(:func:`hermes_cli.kanban_run_delivery.drop_requirement`), so it no longer blocks delivery, its
cards are archived and its dependants stop waiting on it.
"""

from __future__ import annotations

import re
import sqlite3
from collections.abc import Mapping
from typing import Optional

from hermes_cli import kanban_epic_runs as runs

PHASE_NAME = "run_elapsed_cap"
QUESTION_PREFIX = "elapsed_cap:"
PARKED_EVENT = "issue_elapsed_cap_reached"
_WAITING = ("ready", "todo")
_DROP = re.compile(r"^\s*drop\b", re.IGNORECASE)


def cap_seconds(run: sqlite3.Row) -> int:
    """The run's per-issue elapsed-time cap, in seconds."""
    from hermes_cli.kanban_budget import card_limits
    from hermes_cli.kanban_run_handoff import _kanban_config
    terms = runs._loads(run["terms"]) or {}
    limits = terms.get("card_limits") if isinstance(terms, dict) else None
    value = limits.get("issue_elapsed_cap_seconds") if isinstance(limits, Mapping) else None
    if isinstance(value, int) and not isinstance(value, bool) and value > 0:
        return value
    return card_limits(_kanban_config()).issue_elapsed_cap_seconds


def _duration(seconds: float) -> str:
    seconds = int(seconds)
    hours, minutes = seconds // 3600, (seconds % 3600) // 60
    return f"{hours}h {minutes:02d}m" if hours else f"{minutes}m"


def _is_cap_park(payload: dict) -> bool:
    return bool(payload.get("elapsed_cap"))


def _clock_origin(conn: sqlite3.Connection, task_ids: list[str]) -> Optional[int]:
    """When the owner last resumed the issue after an elapsed-cap park: the first ``unblocked``
    event after its newest cap park. None when it was never parked for the cap."""
    from hermes_cli import kanban_db as kb
    marks = ",".join("?" * len(task_ids))
    last_park = None
    for row in conn.execute(
            f"SELECT id, payload FROM task_events WHERE task_id IN ({marks}) AND kind = 'blocked' ORDER BY id DESC",
            task_ids):
        if _is_cap_park(kb._json_dict(row["payload"])):
            last_park = row["id"]
            break
    if last_park is None:
        return None
    resumed = conn.execute(
        f"SELECT created_at FROM task_events WHERE task_id IN ({marks}) AND kind = 'unblocked' AND id > ? "
        "ORDER BY id LIMIT 1", (*task_ids, last_park)).fetchone()
    return int(resumed["created_at"]) if resumed is not None else None


def issue_history(conn: sqlite3.Connection, task_ids: list[str]) -> list:
    """Every attempt on the issue's cards as budget :class:`~hermes_cli.kanban_budget.Attempt`
    records (only the start time matters here), oldest first, from the clock origin on."""
    from hermes_cli.kanban_budget import Attempt
    origin = _clock_origin(conn, task_ids)
    rows = conn.execute(
        f"SELECT id, started_at FROM task_runs WHERE task_id IN ({','.join('?' * len(task_ids))}) "
        "ORDER BY started_at, id", task_ids).fetchall()
    return [Attempt(attempt_id=str(r["id"]), started_at=float(r["started_at"]))
            for r in rows if origin is None or int(r["started_at"]) >= origin]


def _last_evidence(conn: sqlite3.Connection, task_ids: list[str]) -> Optional[str]:
    row = conn.execute(
        f"SELECT handoff_id, status, candidate_commit FROM epic_run_handoffs WHERE task_id IN "
        f"({','.join('?' * len(task_ids))}) ORDER BY requested_at DESC LIMIT 1", task_ids).fetchone()
    if row is None:
        return None
    commit = f" at {str(row['candidate_commit'])[:12]}" if row["candidate_commit"] else ""
    return f"handoff {row['handoff_id']}{commit} ({row['status']})"


def _park(ctx: runs.RunStepContext, issue_id: str, task_id: str, elapsed: float, cap: int,
          attempts: int, evidence: Optional[str]) -> None:
    from hermes_cli import kanban_db as kb
    if ctx.conn.execute(
            "UPDATE tasks SET status = 'blocked', claim_lock = NULL, claim_expires = NULL WHERE id = ? "
            f"AND status IN ({','.join('?' * len(_WAITING))})", (task_id, *_WAITING)).rowcount != 1:
        return
    reason = (f"its elapsed-time cap of {_duration(cap)} was reached: {_duration(elapsed)} since its first "
              f"attempt, across {attempts} attempt(s)" + (f"; last evidence: {evidence}" if evidence else ""))
    parks = sum(1 for r in ctx.conn.execute(
        "SELECT payload FROM task_events WHERE task_id = ? AND kind = 'blocked'", (task_id,))
        if _is_cap_park(kb._json_dict(r["payload"])))
    key = f"{QUESTION_PREFIX}{task_id}:{parks + 1}"
    kb._append_event(ctx.conn, task_id, "blocked", {
        "reason": reason, "kind": "elapsed_cap", "elapsed_cap": True, "elapsed_seconds": int(elapsed),
        "cap_seconds": cap, "attempts": attempts, "last_evidence": evidence, "run_id": ctx.run_id,
        "question_key": key})
    runs.record_question(ctx.conn, ctx.run_id, key, (
        f"Issue {issue_id} (card {task_id}) is parked: {reason}. Its checkout and evidence are kept. "
        f"Answer to give it another {_duration(cap)} (its clock restarts and only this card resumes), "
        "or answer drop to take it out of the run's scope (the issues that depend on it stop waiting on it)."),
        task_id=task_id, issue_id=issue_id)
    ctx.event(PARKED_EVENT, {"issue_id": issue_id, "task_id": task_id, "elapsed_seconds": int(elapsed),
                             "cap_seconds": cap, "question_key": key})


def elapsed_phase(ctx: runs.RunStepContext) -> None:
    """Park every waiting card of an issue whose elapsed-time cap is reached."""
    from hermes_cli.kanban_budget import elapsed_cap_reached
    from hermes_cli.kanban_run_incomplete import _out_of_scope
    cap = cap_seconds(ctx.run)
    rows = ctx.conn.execute(
        "SELECT r.issue_id, r.repair_of, r.task_id, r.integrated_sha, r.status, t.status AS card "
        "FROM epic_run_requirements r LEFT JOIN tasks t ON t.id = r.task_id WHERE r.run_id = ? ORDER BY r.id",
        (ctx.run_id,)).fetchall()
    issues: dict[str, list[sqlite3.Row]] = {}
    for r in rows:
        issues.setdefault(r["repair_of"] or r["issue_id"], []).append(r)
    for issue_id, members in issues.items():
        original = next((m for m in members if m["repair_of"] is None), None)
        if original is None or original["integrated_sha"] or original["status"] in _out_of_scope():
            continue
        waiting = [m["task_id"] for m in members if m["task_id"] and m["card"] in _WAITING]
        if not waiting:
            continue
        task_ids = [m["task_id"] for m in members if m["task_id"]]
        history = issue_history(ctx.conn, task_ids)
        if not elapsed_cap_reached(history, ctx.now, cap):
            continue
        elapsed = ctx.now - min(a.started_at for a in history)
        evidence = _last_evidence(ctx.conn, task_ids)
        for task_id in waiting:
            _park(ctx, issue_id, task_id, elapsed, cap, len(history), evidence)


def consume_answer(ctx: runs.RunStepContext, question: sqlite3.Row) -> Optional[str]:
    """Answer consumer for ``elapsed_cap:`` questions: ``drop`` takes the issue out of the run's
    scope (it waits while an integration of the issue is in flight, hermes-agent-dkt.73); any other
    answer resumes only the parked card, with its clock restarted."""
    from hermes_cli.kanban_epic_run_chat import DEFER, _resume_blocked_card
    from hermes_cli.kanban_run_delivery import drop_requirement
    if _DROP.match(question["answer"] or "") and question["issue_id"]:
        dropped = drop_requirement(ctx, str(question["issue_id"]), question, why="its elapsed-time cap was reached")
        return DEFER if dropped == DEFER else None
    _resume_blocked_card(ctx, question)
    return None


def install() -> None:
    """Register the phase (before the incomplete-run phase) and the answer consumer (idempotent)."""
    from hermes_cli.kanban_epic_run_chat import register_answer_consumer
    from hermes_cli.kanban_run_phases import PHASE_ORDER
    runs.register_run_phase(PHASE_NAME, elapsed_phase, order=PHASE_ORDER[PHASE_NAME])
    register_answer_consumer(QUESTION_PREFIX, consume_answer)


__all__ = ["PARKED_EVENT", "PHASE_NAME", "QUESTION_PREFIX", "cap_seconds", "consume_answer", "elapsed_phase",
           "install", "issue_history"]
