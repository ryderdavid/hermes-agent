"""Why an attempt ended, and what that costs (beads-epic-runner, durability decision 1).

Every crash, timeout and stale-claim release asks :func:`classify_attempt_end` for the end's
cause and books it accordingly. The result is stored on the ended run as ``end_cause`` (cause,
outage ID, retry eligibility and accounting effect) so later classifications and the budget's
progress test (``kanban_budget.FREE_END_CAUSES``) read the same record.

Only two causes are free:

* ``confirmed_restart``: the attempt's own owner admission (the run's ``owner_admitted``
  receipt) was settled ``interrupted`` by its owner, AND that owner captured the restart cause
  for that exact admission (a run-scoped ``restart_interrupted`` event, written at boot recovery
  by :func:`record_owner_restart`). A bare interrupted row, a dead PID or a restart that touched
  some other attempt is not enough.
* ``confirmed_provider_outage``: a run-scoped ``provider_outage`` event carrying an outage ID and
  evidence (:func:`record_provider_outage`). A run card's worker maps its route's recognisable
  quota, sign-in and vendor errors to it (:mod:`hermes_cli.kanban_provider_outages`).

One outage carries one outage ID, which counts once against the scope's free-interruption
ceiling (the epic run's ``free_interruption_ceiling`` term, default 5; an ordinary card is its
own scope). Past the ceiling a new outage is charged.

An outcome that cannot be read (a captured restart whose owner admission is now unreadable or
disagrees, or a run card's provider error that matches no known quota, sign-in or vendor error)
is ``ambiguous``: held for reconciliation, with no retry, charge or fallback.
Everything else is ``worker_failure`` and is charged as before.

Cancelling a run card (durability decision 2) writes a durable stop on the attempt's run
(``stop_requested``) before its claim is released. Whichever path then ends the attempt reads the
stop first: the end is ``cancelled``, the card parks ``blocked`` with a sticky ``stopped`` marker,
and its failure count is left as it was. Only an explicit unblock resumes it.
"""

from __future__ import annotations

import json
import logging
import sqlite3
from dataclasses import dataclass
from typing import Optional

from hermes_cli.kanban_budget import FREE_END_CAUSES

_log = logging.getLogger(__name__)

RESTART_EVENT = "restart_interrupted"
PROVIDER_OUTAGE_EVENT = "provider_outage"
UNRECOGNISED_PROVIDER_ERROR_EVENT = "provider_error_unrecognised"
DEFAULT_FREE_INTERRUPTION_CEILING = 5

CONFIRMED_RESTART = "confirmed_restart"
CONFIRMED_PROVIDER_OUTAGE = "confirmed_provider_outage"
FREE_CEILING_REACHED = "free_ceiling_reached"
AMBIGUOUS = "ambiguous"
CANCELLED = "cancelled"
WORKER_FAILURE = "worker_failure"
# The worker ended its attempt blocked on a discovery (hermes_cli.kanban_run_blocked): the card is
# parked until the discovery settles, neither retried nor charged.
BLOCKED_ON_DISCOVERY = "blocked_on_discovery"
STOP_EVENT = "stop_requested"

assert {CONFIRMED_RESTART, CONFIRMED_PROVIDER_OUTAGE} == FREE_END_CAUSES


@dataclass(frozen=True)
class EndCause:
    """How one attempt ended. ``free``: no failure is charged and the card retries. ``held``:
    the card is parked ``blocked`` (for reconciliation, stopped by a cancellation, or blocked on a
    discovery), neither retried nor charged."""

    cause: str
    outage_id: Optional[str] = None
    detail: Optional[str] = None

    @property
    def free(self) -> bool:
        return self.cause in FREE_END_CAUSES

    @property
    def held(self) -> bool:
        return self.cause in (AMBIGUOUS, CANCELLED, BLOCKED_ON_DISCOVERY)

    @property
    def charged(self) -> bool:
        return not (self.free or self.held)

    @property
    def retry(self) -> bool:
        return not self.held

    def as_metadata(self) -> dict:
        record = {"cause": self.cause, "free": self.free, "charged": self.charged, "retry": self.retry}
        if self.outage_id:
            record["outage_id"] = self.outage_id
        if self.detail:
            record["detail"] = self.detail
        return record


WORKER_FAILURE_END = EndCause(WORKER_FAILURE)


def _payload(text) -> dict:
    try:
        value = json.loads(text) if text else {}
    except (TypeError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


def _run_events(conn: sqlite3.Connection, task_id: str, run_id: int, kind: str) -> list[dict]:
    rows = conn.execute(
        "SELECT payload FROM task_events WHERE task_id = ? AND run_id = ? AND kind = ? ORDER BY id",
        (task_id, int(run_id), kind),
    ).fetchall()
    return [_payload(row[0]) for row in rows]


def _owner_receipt(conn: sqlite3.Connection, task_id: str, run_id: int) -> Optional[dict]:
    """The run's own ``owner_admitted`` receipt (the newest), or None when no owner admitted it."""
    receipts = _run_events(conn, task_id, run_id, "owner_admitted")
    return receipts[-1] if receipts else None


def _restart_cause(conn, task_id: str, run_id: int) -> Optional[EndCause]:
    """``confirmed_restart`` / ``ambiguous`` from the run's own evidence, or None (no captured
    restart names this attempt's admission, so nothing here is free)."""
    receipt = _owner_receipt(conn, task_id, run_id)
    if not receipt:
        return None
    captured = [event for event in _run_events(conn, task_id, run_id, RESTART_EVENT)
                if event.get("restart_id") and event.get("session_id") == receipt.get("session_id")
                and event.get("request_id") == receipt.get("request_id")]
    if not captured:
        return None
    restart = captured[-1]
    from hermes_cli.kanban_owner_recovery import _admission_row
    admission = _admission_row(receipt)
    if admission == ("terminal", "interrupted"):
        return EndCause(CONFIRMED_RESTART, str(restart["restart_id"]), str(restart.get("cause") or "owner_restart"))
    reason = "owner admission unreadable" if admission is None else f"owner admission says {admission[0]}/{admission[1]}"
    return EndCause(AMBIGUOUS, str(restart["restart_id"]), f"captured restart, but {reason}")


def _provider_outage_cause(conn, task_id: str, run_id: int) -> Optional[EndCause]:
    outages = [event for event in _run_events(conn, task_id, run_id, PROVIDER_OUTAGE_EVENT)
               if event.get("outage_id") and event.get("evidence")]
    if not outages:
        return None
    outage = outages[-1]
    return EndCause(CONFIRMED_PROVIDER_OUTAGE, str(outage["outage_id"]), str(outage.get("route") or ""))


def _unrecognised_provider_error(conn, task_id: str, run_id: int) -> Optional[EndCause]:
    """A run card's attempt that failed on a provider error matching no known one: held."""
    errors = _run_events(conn, task_id, run_id, UNRECOGNISED_PROVIDER_ERROR_EVENT)
    if not errors:
        return None
    evidence = errors[-1].get("evidence") or errors[-1].get("reason") or "unknown"
    return EndCause(AMBIGUOUS, detail=f"unrecognised provider error: {evidence}"[:300])


def _scope(conn: sqlite3.Connection, task_id: str) -> tuple[list[str], int]:
    """Cards sharing one free-interruption ceiling, and that ceiling: the epic run's cards when
    ``task_id`` is a run card, else the card alone."""
    try:
        row = conn.execute(
            "SELECT r.id, r.terms FROM epic_run_requirements q JOIN epic_runs r ON r.id = q.run_id "
            "WHERE q.task_id = ? ORDER BY r.created_at DESC LIMIT 1", (task_id,),
        ).fetchone()
    except sqlite3.OperationalError:  # a board without the epic-run tables
        row = None
    if row is None:
        return [task_id], DEFAULT_FREE_INTERRUPTION_CEILING
    ceiling = _payload(row[1]).get("free_interruption_ceiling")
    if not (isinstance(ceiling, int) and not isinstance(ceiling, bool) and ceiling >= 0):
        ceiling = DEFAULT_FREE_INTERRUPTION_CEILING
    cards = [r[0] for r in conn.execute(
        "SELECT DISTINCT task_id FROM epic_run_requirements WHERE run_id = ? AND task_id IS NOT NULL", (row[0],))]
    return (cards or [task_id]), ceiling


def counted_outage_ids(conn: sqlite3.Connection, task_id: str) -> set[str]:
    """Outage IDs already counted free in ``task_id``'s scope: one per outage, however many
    cards it interrupted."""
    cards, _ = _scope(conn, task_id)
    marks = ",".join("?" * len(cards))
    seen: set[str] = set()
    for (metadata,) in conn.execute(
            f"SELECT metadata FROM task_runs WHERE task_id IN ({marks}) AND ended_at IS NOT NULL", cards):
        end = _payload(metadata).get("end_cause")
        if isinstance(end, dict) and end.get("free") and end.get("outage_id"):
            seen.add(str(end["outage_id"]))
    return seen


def free_interruption_count(conn: sqlite3.Connection, task_id: str) -> int:
    return len(counted_outage_ids(conn, task_id))


def classify_attempt_end(conn: sqlite3.Connection, task_id: str, run_id: Optional[int]) -> EndCause:
    """The cause of attempt ``run_id``'s end, read from that run's own evidence only. Call in
    the transaction that releases the attempt, before the run is closed."""
    if run_id is None:
        return WORKER_FAILURE_END
    try:
        stops = _run_events(conn, task_id, run_id, STOP_EVENT)
        if stops:  # a durable stop outranks every other cause, a captured restart included
            return EndCause(CANCELLED, detail=str(stops[-1].get("reason") or "cancelled"))
        restart = _restart_cause(conn, task_id, run_id)
        cause = restart if restart is not None and restart.free else (
            _provider_outage_cause(conn, task_id, run_id) or restart
            or _unrecognised_provider_error(conn, task_id, run_id))
    except sqlite3.Error:
        _log.warning("kanban: could not read end evidence for task %s run %s", task_id, run_id, exc_info=True)
        return WORKER_FAILURE_END
    if cause is None:
        return WORKER_FAILURE_END
    if cause.free:
        counted = counted_outage_ids(conn, task_id)
        _, ceiling = _scope(conn, task_id)
        if cause.outage_id not in counted and len(counted) >= ceiling:
            return EndCause(FREE_CEILING_REACHED, cause.outage_id,
                            f"{cause.cause} past the free-interruption ceiling ({ceiling})")
    return cause


def landing_status(cause: EndCause, retry_status: str) -> str:
    """Where a released attempt's card lands: held ends park ``blocked``, the rest retry."""
    return "blocked" if cause.held else retry_status


def record_hold(conn: sqlite3.Connection, task_id: str, cause: EndCause, run_id: Optional[int]) -> None:
    """Make a held end durable inside the caller's release transaction: a ``blocked`` event is
    the sticky marker ``recompute_ready`` honours, so only an explicit unblock resumes the card."""
    if not cause.held:
        return
    from hermes_cli import kanban_db as kb
    if cause.cause == CANCELLED:
        payload = {"reason": f"stopped: {cause.detail or 'cancelled'}", "stopped": True}
    else:
        payload = {"reason": f"held for reconciliation: {cause.detail or cause.cause}", "held": True}
    kb._append_event(conn, task_id, "blocked", {**payload, "end_cause": cause.as_metadata()}, run_id=run_id)


def is_run_card(conn: sqlite3.Connection, task_id: str) -> bool:
    """True when ``task_id`` delivers a requirement of an epic run."""
    try:
        return conn.execute("SELECT 1 FROM epic_run_requirements WHERE task_id = ? LIMIT 1",
                            (task_id,)).fetchone() is not None
    except sqlite3.OperationalError:  # a board without the epic-run tables
        return False


def stop_requested(conn: sqlite3.Connection, task_id: str, run_id: Optional[int]) -> bool:
    return run_id is not None and bool(_run_events(conn, task_id, run_id, STOP_EVENT))


def append_stop(conn: sqlite3.Connection, task_id: str, run_id: int, reason: Optional[str]) -> None:
    """The durable stop, inside the caller's transaction, before the attempt's claim is released."""
    from hermes_cli import kanban_db as kb
    kb._append_event(conn, task_id, STOP_EVENT, {"reason": reason or "cancelled"}, run_id=int(run_id))


def stop_released_attempt(conn: sqlite3.Connection, task_id: str, attempt, reason: Optional[str]) -> bool:
    """Stop a run card whose attempt ``attempt`` already ended (a sweep, or a restart, released it
    first) while nothing has claimed the card since. A card that finished (``done``/``archived``)
    or that a later attempt holds is left alone. True when the card is now stopped."""
    from hermes_cli import kanban_db as kb
    from hermes_cli.kanban_attempt import attempt_is_latest_released
    with kb.write_txn(conn):
        if not attempt_is_latest_released(conn, task_id, attempt):
            return False
        cur = conn.execute("UPDATE tasks SET status = 'blocked' WHERE id = ? "
                           "AND status IN ('ready', 'review', 'todo', 'blocked')", (task_id,))
        if cur.rowcount != 1:
            return False
        append_stop(conn, task_id, attempt.run_id, reason)
        record_hold(conn, task_id, EndCause(CANCELLED, detail=reason or "cancelled"), attempt.run_id)
    return True


def record_provider_outage(
    conn: sqlite3.Connection, task_id: str, run_id: int, *, outage_id: str, route: str, evidence: str,
) -> None:
    """Record a confirmed provider outage on one attempt, in its own write transaction.
    Every card held on that route carries the same ``outage_id``."""
    from hermes_cli import kanban_db as kb
    with kb.write_txn(conn):
        append_provider_outage(conn, task_id, run_id, outage_id=outage_id, route=route, evidence=evidence)


def append_provider_outage(
    conn: sqlite3.Connection, task_id: str, run_id: int, *, outage_id: str, route: str, evidence: str,
) -> None:
    """:func:`record_provider_outage` inside the caller's write transaction
    (:func:`hermes_cli.kanban_provider_outages.record_attempt_error`)."""
    if not (outage_id and evidence):
        raise ValueError("a provider outage needs an outage_id and evidence")
    from hermes_cli import kanban_db as kb
    kb._append_event(conn, task_id, PROVIDER_OUTAGE_EVENT,
                     {"outage_id": outage_id, "route": route, "evidence": evidence[:500]}, run_id=int(run_id))


def record_owner_restart(
    board_db, card: dict, *, restart_id: str, cause: str, session_id: str, request_id: str,
) -> bool:
    """The owner's captured restart cause for ONE card attempt it admitted and has just settled
    ``interrupted`` at boot recovery. Written only onto the run whose ``owner_admitted`` receipt
    names this exact session and request; idempotent per restart. True when recorded."""
    from pathlib import Path

    from hermes_cli import kanban_db as kb
    from hermes_cli.kanban_db_connect import connect_closing
    task_id, run_id = card.get("task_id"), card.get("run_id")
    if not isinstance(task_id, str) or type(run_id) is not int:
        return False
    with connect_closing(Path(board_db)) as conn, kb.write_txn(conn):
        receipt = _owner_receipt(conn, task_id, run_id)
        if not receipt or receipt.get("session_id") != session_id or receipt.get("request_id") != request_id:
            return False
        if any(event.get("restart_id") == restart_id for event in _run_events(conn, task_id, run_id, RESTART_EVENT)):
            return True
        kb._append_event(conn, task_id, RESTART_EVENT, {
            "restart_id": restart_id, "cause": cause, "session_id": session_id, "request_id": request_id,
        }, run_id=run_id)
    return True

