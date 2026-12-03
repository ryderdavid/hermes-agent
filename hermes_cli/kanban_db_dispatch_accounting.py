"""Failure accounting for attempts the dispatcher already released (crash and timeout sweeps).

Split out of :mod:`hermes_cli.kanban_db_dispatch` (the facade keeps ``_record_task_failure``,
the breaker every path funnels through, and is late-imported here so patches on it apply).
Each released attempt carries its :class:`~hermes_cli.kanban_interruptions.EndCause`: charged
against the breaker, free (error stamped, count untouched) or held (nothing to account).
"""

from __future__ import annotations

import sqlite3
from typing import Optional

from hermes_cli.kanban_attempt import AttemptBinding
from hermes_cli.kanban_interruptions import EndCause


def book_attempt_end(
    conn: sqlite3.Connection, task_id: str, error: str, end_cause: EndCause, *, outcome: str,
    attempt: Optional[AttemptBinding], failure_limit: Optional[int] = None,
    event_payload_extra: Optional[dict] = None,
) -> bool:
    """Account an attempt the caller already released, by its end cause: charged against the
    breaker, free (``infrastructure``: error stamped, count untouched), or held (nothing here:
    the release parked the card for reconciliation). True when the breaker tripped."""
    if end_cause.held:
        return False
    from hermes_cli.kanban_db_dispatch import _record_task_failure
    return _record_task_failure(
        conn, task_id, error, outcome=outcome, failure_limit=failure_limit,
        release_claim=False, end_run=False, event_payload_extra=event_payload_extra,
        infrastructure=end_cause.free, attempt=attempt,
    )


def account_crashes(
    conn: sqlite3.Connection, crash_details: list, failure_limit: Optional[int] = None,
) -> list[str]:
    """Count each crash against the breaker; returns the task ids it tripped.

    Protocol violations get a BOUNDED violation-only budget independent of
    ``consecutive_failures`` (per-task ``max_retries`` takes precedence);
    systemic same-error crashes (>= 3 identical fingerprints this tick) and
    terminal provider errors (credential revoked, model gone — a retry cannot
    heal them) trip immediately.
    """
    from hermes_cli.kanban_db_dispatch import (
        _PROTOCOL_VIOLATION_FAILURE_LIMIT, _error_fingerprint, _protocol_violation_streak, _record_task_failure,
    )
    from hermes_cli import kanban_db as _kb
    auto_blocked: list[str] = []
    fp_counts: dict[str, int] = {}
    # Only charged crashes form a systemic wave: one restart interrupting three cards is one
    # free outage, not three identical worker failures.
    for _, _, _, dead, _, end_cause in crash_details:
        if end_cause.charged:
            fp = _error_fingerprint(dead.error_text)
            fp_counts[fp] = fp_counts.get(fp, 0) + 1
    for tid, pid, claimer, dead, attempt, end_cause in crash_details:
        error_text = dead.error_text
        if not end_cause.charged:
            # Free: stamp the error, leave the count. Held: the release already parked it.
            book_attempt_end(conn, tid, error_text, end_cause, outcome="crashed", attempt=attempt,
                              event_payload_extra={"pid": pid, "claimer": claimer})
            continue
        if dead.protocol_violation:
            streak = _protocol_violation_streak(conn, tid)
            trow = conn.execute("SELECT max_retries FROM tasks WHERE id = ?", (tid,)).fetchone()
            if trow is None:
                continue  # task deleted mid-loop
            task_override = _kb._row_get(trow, "max_retries")
            violation_limit = (
                int(task_override) if task_override is not None else _PROTOCOL_VIOLATION_FAILURE_LIMIT
            )
            if streak < violation_limit:
                # Below budget: already back at ``ready`` with the error stamped.
                # No ``_record_task_failure`` — must not consume the unified budget.
                continue
            # ``force_trip``: the decision (incl. per-task ``max_retries``) was
            # already made against the violation streak above.
            tripped = _record_task_failure(
                conn, tid,
                error=error_text,
                outcome="crashed",
                failure_limit=violation_limit,
                force_trip=True,
                release_claim=False,
                end_run=False,
                attempt=attempt,
                event_payload_extra={
                    "pid": pid,
                    "claimer": claimer,
                    "protocol_violations": streak,
                    "protocol_violation_limit": violation_limit,
                },
            )
        elif dead.terminal_provider:
            # A retry cannot heal a revoked credential or a missing model, so
            # the whole ``failure_limit`` budget would be spent on identical
            # failures. ``force_trip`` blocks now, sticky: ``recompute_ready``
            # must not auto-resume it before the operator fixes the provider.
            tripped = _record_task_failure(
                conn, tid,
                error=error_text,
                outcome="crashed",
                force_trip=True,
                release_claim=False,
                end_run=False,
                attempt=attempt,
                event_payload_extra={"pid": pid, "claimer": claimer, "terminal_provider": True},
            )
        else:
            is_systemic = fp_counts.get(_error_fingerprint(error_text), 0) >= 3
            extra = {"pid": pid, "claimer": claimer}
            if is_systemic:
                # Trips at 1, below any ``failure_limit``: hold it for an operator.
                extra["sticky"] = True
            tripped = _record_task_failure(
                conn, tid,
                error=error_text,
                outcome="crashed",
                failure_limit=1 if is_systemic else failure_limit,
                release_claim=False,
                end_run=False,
                attempt=attempt,
                event_payload_extra=extra,
            )
        if tripped:
            auto_blocked.append(tid)
    return auto_blocked
