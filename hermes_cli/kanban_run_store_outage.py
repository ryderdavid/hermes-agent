"""Store outages stop new work, not progress (hermes-agent-dkt.9, task 1.8).

Durability Decision 7 of ``beads-epic-runner``: if Beads or the board is unreadable, or a write's
result is unknown, the admission check refuses new run claims, running cards continue, and the run
reconciles before acting again. A board outage is detected from gateway health and recorded after
recovery.

**Beads.** Nothing here calls ``bd``; the evidence is what the executor already saw.

* A Beads write (``claim``, ``close`` or ``file``) that settled ``failed`` because Beads could not be
  read, or whose result is unknown, is a *signal*: one ``beads_unreadable`` run event per action. A
  signal recorded after the run last asked for a Beads health check asks for a new one (trigger
  ``outage``).
* An *outage* opens when a settled health check is not healthy and either the run's previous check
  was healthy or the check was asked for by a signal. A configuration problem found before the run
  ever worked is not an outage; it waits for the owner. The outage gets one ID
  (:func:`new_outage_id`), recorded in a ``store_outage`` run event, and every later event of the same
  outage carries it. While it is open the run re-checks Beads with a back-off, and when a check
  passes it records ``store_outage_recovered`` with the same ID.
* Admission: while the latest check is outstanding or not healthy, the Beads health check refuses
  every run card with ``beads_unavailable`` and status says Beads is unavailable (with the outage
  ID). A Beads write with an unknown result refuses with ``write_unknown`` until its observation
  settles it (:func:`install_admission_check`). Running cards are never touched.
* New Beads writes wait too (:func:`beads_writes_blocked`): claims, closes and filings are reserved
  only once the outage is over and no Beads write is unknown, so after recovery each one first reads
  Beads (claims and closes read the issue by ID, filings find the discovery by reference) and
  nothing is done twice.

**The board.** The gateway's board health (:mod:`gateway.kanban_board_health`) notices a board the
dispatcher cannot read and holds the outage, with its ID, in gateway health while the board is down.
On the first readable tick :func:`record_board_outage` writes a ``board_outage`` event to each of the
board's runs and reconciles: an action this process was running whose result could not be written
is treated as interrupted (a read runs again, anything else is held unknown and observed), in the
same transaction, before the tick's run step acts.

The outage ID is a plain string, the same shape ``kanban_interruptions`` uses for its ``outage_id``,
so an attempt that ends because of a store outage can carry it.
"""

from __future__ import annotations

import secrets
import sqlite3
from typing import Any, Iterable, Optional

from hermes_cli import kanban_epic_runs as runs

PHASE_NAME = "store_outage"
BEADS_WRITE_KINDS = ("claim", "close", "file")
SIGNAL_EVENT = "beads_unreadable"
OUTAGE_EVENT = "store_outage"
RECOVERED_EVENT = "store_outage_recovered"
BOARD_OUTAGE_EVENT = "board_outage"
RECHECK_SECONDS = 30
RECHECK_MAX_SECONDS = 600
_SETTLED_CHECK = ("accepted", "rejected", "unknown")


def new_outage_id(store: str) -> str:
    """One ID per outage, e.g. ``beads-outage-3f9a0c21b7d4``."""
    return f"{store}-outage-{secrets.token_hex(6)}"


# --------------------------------------------------------------------------
# Signals: Beads writes that could not read Beads, or whose result is unknown
# --------------------------------------------------------------------------

def _beads_writes(conn: sqlite3.Connection, run_id: str, *statuses: str) -> list[sqlite3.Row]:
    sql = (f"SELECT * FROM epic_run_actions WHERE run_id = ? AND kind IN "
           f"({','.join('?' * len(BEADS_WRITE_KINDS))})")
    args: list[Any] = [run_id, *BEADS_WRITE_KINDS]
    if statuses:
        sql += f" AND status IN ({','.join('?' * len(statuses))})"
        args.extend(statuses)
    return conn.execute(sql + " ORDER BY id", args).fetchall()


def read_failed(action: sqlite3.Row) -> bool:
    """True when a settled Beads write says Beads could not be read, or its result is unknown.
    A claim or close that read the issue names its status (or its owner); a filing that could not
    read Beads says so. Anything that read Beads and was refused on the merits is not a signal."""
    if action["status"] == "unknown":
        return True
    if action["status"] != "accepted" or action["outcome"] != "failed":
        return False
    result = runs.action_result(action)
    if action["kind"] == "file":
        return str(result.get("error") or "").startswith("could not read Beads")
    return not result.get("status") and not result.get("owner")


def unknown_writes(conn: sqlite3.Connection, run_id: str) -> list[sqlite3.Row]:
    """The run's Beads writes whose result is unknown, oldest first."""
    try:
        return _beads_writes(conn, run_id, "unknown")
    except sqlite3.OperationalError:
        return []


# --------------------------------------------------------------------------
# The outage, derived from the run's settled Beads health checks
# --------------------------------------------------------------------------

def _healthy(check: sqlite3.Row) -> bool:
    return (check["status"] == "accepted" and check["outcome"] == "succeeded"
            and bool(runs.action_result(check).get("healthy")))


def _outage_events(conn: sqlite3.Connection, run_id: str) -> list[sqlite3.Row]:
    return conn.execute(
        "SELECT * FROM epic_run_events WHERE run_id = ? AND kind IN (?, ?) ORDER BY id",
        (run_id, OUTAGE_EVENT, RECOVERED_EVENT),
    ).fetchall()


def open_outage(conn: sqlite3.Connection, run_id: str) -> Optional[dict]:
    """The run's open Beads outage (``outage_id``, ``started_at``, ``check_id``, ``detail``), or
    None. Read-only."""
    try:
        events = _outage_events(conn, run_id)
    except sqlite3.OperationalError:
        return None
    current: Optional[dict] = None
    for event in events:
        payload = runs._loads(event["payload"]) or {}
        if event["kind"] == OUTAGE_EVENT:
            current = {**payload, "check_id": event["action_id"]}
        elif current is not None and payload.get("outage_id") == current.get("outage_id"):
            current = None
    return current


def beads_writes_blocked(conn: sqlite3.Connection, run_id: str) -> Optional[str]:
    """Why the run must not start a new Beads write now (an open outage, or a write whose result is
    unknown), else None."""
    outage = open_outage(conn, run_id)
    if outage is not None:
        return f"Beads is unavailable (outage {outage['outage_id']})"
    pending = unknown_writes(conn, run_id)
    if pending:
        return f"the result of Beads {pending[0]['kind']} {pending[0]['action_key']} is unknown"
    return None


def _record_transitions(ctx: runs.RunStepContext, checks: list[sqlite3.Row]) -> Optional[dict]:
    """Walk the settled checks in order, record each outage opening and recovery once (keyed by the
    check that caused it), and return the outage still open."""
    recorded = {(e["kind"], e["action_id"]): runs._loads(e["payload"]) or {}
                for e in _outage_events(ctx.conn, ctx.run_id)}
    current: Optional[dict] = None
    was_healthy = False
    for check in checks:
        if check["status"] not in _SETTLED_CHECK:
            continue
        healthy = _healthy(check)
        trigger = runs.action_inputs(check).get("trigger")
        if healthy and current is not None:
            if (RECOVERED_EVENT, check["id"]) not in recorded:
                ctx.event(RECOVERED_EVENT, {
                    "store": "beads", "outage_id": current["outage_id"],
                    "started_at": current["started_at"], "recovered_at": ctx.now,
                    "checks": current.get("checks", 1) + 1,
                }, action_id=check["id"])
            current = None
        elif not healthy and current is not None:
            current["checks"] = current.get("checks", 1) + 1
            current["last_check"] = check
        elif not healthy and (was_healthy or trigger == "outage"):
            payload = recorded.get((OUTAGE_EVENT, check["id"]))
            if payload is None:
                result = runs.action_result(check)
                payload = {"store": "beads", "outage_id": new_outage_id("beads"),
                           "started_at": ctx.now, "trigger": trigger,
                           "detail": result.get("summary") or check["reason"] or "the Beads health check failed"}
                ctx.event(OUTAGE_EVENT, payload, action_id=check["id"])
            current = {**payload, "checks": 1, "last_check": check}
        was_healthy = healthy
    return current


def _phase(ctx: runs.RunStepContext) -> None:
    from hermes_cli import kanban_epic_run_beads_health as health

    # Signals, once per action.
    signalled = {r[0] for r in ctx.conn.execute(
        "SELECT action_id FROM epic_run_events WHERE run_id = ? AND kind = ?", (ctx.run_id, SIGNAL_EVENT))}
    for action in _beads_writes(ctx.conn, ctx.run_id, "accepted", "unknown"):
        if action["id"] in signalled or not read_failed(action):
            continue
        result = runs.action_result(action)
        ctx.event(SIGNAL_EVENT, {
            "kind": action["kind"], "key": action["action_key"], "status": action["status"],
            "reason": action["reason"] or result.get("error"),
        }, action_id=action["id"])

    checks = health._checks(ctx.conn, ctx.run_id)
    current = _record_transitions(ctx, checks)
    if any(c["status"] in health._OUTSTANDING for c in checks):
        return
    if current is not None:
        # Re-check with a back-off until Beads answers again.
        last = current["last_check"]
        wait = min(RECHECK_SECONDS * 2 ** (current.get("checks", 1) - 1), RECHECK_MAX_SECONDS)
        if ctx.now >= int(last["settled_at"] or 0) + wait:
            health._reserve_check(ctx.conn, ctx.run, "outage", ctx.now)
        return
    # A signal no check has been asked for since (event order, not the clock) asks for one.
    last = dict(ctx.conn.execute(
        "SELECT kind, MAX(id) FROM epic_run_events WHERE run_id = ? AND kind IN (?, 'beads_health_requested') "
        "GROUP BY kind", (ctx.run_id, SIGNAL_EVENT)).fetchall())
    if (last.get(SIGNAL_EVENT) or 0) > (last.get("beads_health_requested") or 0):
        health._reserve_check(ctx.conn, ctx.run, "outage", ctx.now)


def install() -> None:
    """Register the run phase (idempotent), for active and paused runs: an outage is tracked while
    the run waits too. The gateway calls this when it starts the executor."""
    from hermes_cli.kanban_run_phases import PHASE_ORDER
    runs.register_run_phase(PHASE_NAME, _phase, statuses=runs.OPEN_RUN_STATUSES,
                            order=PHASE_ORDER[PHASE_NAME])


# --------------------------------------------------------------------------
# Admission
# --------------------------------------------------------------------------

def _unknown_write_check(conn: sqlite3.Connection, member: sqlite3.Row) -> Optional[str]:
    pending = unknown_writes(conn, member["run_id"])
    if not pending:
        return None
    action = pending[0]
    return (f"the result of Beads {action['kind']} {action['action_key']} is unknown; the run settles it "
            "before it admits new work")


def install_admission_check() -> None:
    from hermes_cli import kanban_run_admission as adm
    adm.register_admission_check(adm._STORE_WRITE_UNKNOWN, _unknown_write_check, reason=adm.WRITE_UNKNOWN)


# --------------------------------------------------------------------------
# Board outages: recorded after recovery, then reconciled
# --------------------------------------------------------------------------

def record_board_outage(
    conn: sqlite3.Connection, outage: dict, *, executor_id: str = runs.EXECUTOR_INSTANCE_ID,
    inflight: Iterable[int] = (), now: Optional[int] = None,
) -> list[str]:
    """After a board outage, on the first connection that reads the board: one ``board_outage``
    event per run (idempotent per outage ID), and reconcile actions this executor was running
    whose result could not be written (not in ``inflight``). Returns the run IDs recorded."""
    outage_id = str(outage.get("outage_id") or "")
    if not outage_id:
        raise ValueError("a board outage needs an outage_id")
    stamp = runs._now() if now is None else now
    busy = {int(a) for a in inflight}
    recorded: list[str] = []
    try:
        run_ids = runs._runs_needing_step(conn)
    except sqlite3.OperationalError:
        if not runs._run_tables_present(conn):
            return recorded
        raise
    for run_id in run_ids:
        with runs._write_txn(conn):
            run = runs.get_run(conn, run_id)
            if run is None:
                continue
            ctx = runs.RunStepContext(conn=conn, run=run, now=stamp, startup=False, result=runs.RunStepResult())
            seen = any((runs._loads(e["payload"]) or {}).get("outage_id") == outage_id for e in conn.execute(
                "SELECT payload FROM epic_run_events WHERE run_id = ? AND kind = ?", (run_id, BOARD_OUTAGE_EVENT)))
            if not seen:
                ctx.event(BOARD_OUTAGE_EVENT, {
                    "store": "board", "outage_id": outage_id, "board": outage.get("board"),
                    "started_at": outage.get("started_at"), "recovered_at": stamp,
                    "detail": outage.get("detail"),
                })
                recorded.append(run_id)
            for action in conn.execute(
                "SELECT * FROM epic_run_actions WHERE run_id = ? AND status = 'running' AND executor_id = ?",
                (run_id, executor_id),
            ).fetchall():
                if action["id"] in busy:
                    continue
                if action["kind"] in runs.RERUNNABLE_KINDS:
                    conn.execute(
                        "UPDATE epic_run_actions SET status = 'reserved', executor_id = NULL, started_at = NULL "
                        "WHERE id = ? AND status = 'running'", (action["id"],))
                    ctx.event("action_requeued", {"kind": action["kind"], "reason": f"board outage {outage_id}"},
                              action_id=action["id"])
                else:
                    runs._hold_unknown(ctx, action, f"result not recorded during board outage {outage_id}; "
                                                    "awaiting observation")
    return recorded


__all__ = [
    "BEADS_WRITE_KINDS",
    "BOARD_OUTAGE_EVENT",
    "OUTAGE_EVENT",
    "RECOVERED_EVENT",
    "SIGNAL_EVENT",
    "beads_writes_blocked",
    "install",
    "install_admission_check",
    "new_outage_id",
    "open_outage",
    "read_failed",
    "record_board_outage",
    "unknown_writes",
]
