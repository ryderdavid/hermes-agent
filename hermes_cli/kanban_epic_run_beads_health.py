"""Beads health for epic runs, board side (hermes-agent-y2n, task 2.3).

The check itself (:mod:`hermes_cli.beads_health`) reads Beads, so it runs as
an executor ``observe`` action, never under the board lock. This module
decides when to ask for one and what admission may conclude from the answer:

* :func:`request_beads_health` reserves a check. The chat start calls it
  before confirmation (trigger ``confirmation``); :func:`note_beads_config_change`
  calls it for every open run of a repository after a Beads configuration
  change, such as an applied fix; the ``beads_health`` run phase calls it at
  gateway startup (``recovery``) and for an active run that has never been
  checked (``initial``). It is not repeated on every tick: during normal
  operation confirmed claims and closes are fresh evidence that writes work.
  A Beads write that could not read Beads asks for one (``outage``), and
  while a Beads outage is open the run re-checks with a back-off
  (:mod:`hermes_cli.kanban_run_store_outage`, bead 1.8).
* :func:`beads_admission_refusal` is the admission hook. It returns a reason
  in plain words unless the run's latest check finished and found Beads
  healthy. A check still running, one that could not finish, and an
  unhealthy result all refuse new work for the run's repository.
* :func:`beads_health_status` gives status and gateway health the same
  answer, with any offered fixes.

Checks are ``observe`` actions keyed ``observe:beads_health:<n>:<trigger>``
with no expected head, so moving the head never discards a health result.
They are claimed whatever the run's status (see
:func:`hermes_cli.kanban_epic_runs.claim_actions`), so a run waiting for
confirmation can be checked.
"""

from __future__ import annotations

import sqlite3
from typing import Any, Optional

from hermes_cli import kanban_epic_runs as runs

TARGET = "beads_health"
PHASE_NAME = "beads_health"
TRIGGERS = ("confirmation", "config_change", "recovery", "initial", "outage")
_OUTSTANDING = ("reserved", "running", "finished")


def _checks(conn: sqlite3.Connection, run_id: str) -> list[sqlite3.Row]:
    return conn.execute(
        "SELECT * FROM epic_run_actions WHERE run_id = ? AND kind = 'observe' "
        "AND action_key LIKE ? ORDER BY id",
        (run_id, runs.BEADS_HEALTH_OBSERVE_PREFIX + "%"),
    ).fetchall()


def latest_check(conn: sqlite3.Connection, run_id: str) -> Optional[sqlite3.Row]:
    rows = _checks(conn, run_id)
    return rows[-1] if rows else None


def _check_inputs(run: sqlite3.Row, trigger: str, overrides: dict) -> dict:
    terms = runs._loads(run["terms"]) or {}
    beads = terms.get("beads") if isinstance(terms.get("beads"), dict) else {}
    inputs = {
        "target": TARGET,
        "trigger": trigger,
        "repo_path": beads.get("repo_path") or terms.get("repo_path") or run["repo"],
        "epic_id": run["epic_id"],
        "intended_board": beads.get("beads_dir") or terms.get("beads_dir"),
        "fork_url": beads.get("fork_url") or terms.get("fork_url"),
    }
    inputs.update({k: v for k, v in overrides.items() if v is not None})
    return inputs


def _reserve_check(conn: sqlite3.Connection, run: sqlite3.Row, trigger: str, now: int,
                   overrides: Optional[dict] = None) -> Optional[int]:
    """Reserve one check unless one is already outstanding. Caller holds a
    write transaction."""
    if trigger not in TRIGGERS:
        raise ValueError(f"unknown Beads health trigger {trigger!r}")
    prior = _checks(conn, run["id"])
    if any(p["status"] in _OUTSTANDING for p in prior):
        return None
    key = runs.beads_health_observe_key(len(prior) + 1, trigger)
    cur = conn.execute(
        "INSERT OR IGNORE INTO epic_run_actions (run_id, action_key, kind, status, "
        "expected_head, inputs, reserved_at) VALUES (?, ?, 'observe', 'reserved', NULL, ?, ?)",
        (run["id"], key, runs._canonical(_check_inputs(run, trigger, overrides or {})), now),
    )
    if cur.rowcount != 1:
        return None
    action_id = int(cur.lastrowid)
    runs._insert_event(conn, run["id"], "beads_health_requested", {"trigger": trigger, "key": key}, action_id)
    return action_id


def request_beads_health(conn: sqlite3.Connection, run_id: str, trigger: str, **overrides: Any) -> Optional[int]:
    """Reserve a Beads health check for a run. Returns the action ID, or None
    if a check is already outstanding (its answer serves this request too).
    ``overrides`` (``repo_path``, ``intended_board``, ``fork_url``) replace
    what the run's terms say. Composes into a caller's write transaction
    (the chat start requests the ``confirmation`` check in its own)."""
    with runs._write_txn(conn, allow_nested=True):
        run = runs.get_run(conn, run_id)
        if run is None:
            raise KeyError(run_id)
        return _reserve_check(conn, run, trigger, runs._now(), overrides)


def note_beads_config_change(conn: sqlite3.Connection, *, repo: Optional[str] = None,
                             run_id: Optional[str] = None) -> list[int]:
    """After a Beads configuration change (for example an applied fix),
    re-check every open run of ``repo`` (or just ``run_id``)."""
    reserved: list[int] = []
    now = runs._now()
    with runs._write_txn(conn):
        sql = (f"SELECT * FROM epic_runs WHERE ended_at IS NULL AND status IN "
               f"({','.join('?' * len(runs.OPEN_RUN_STATUSES))})")
        args: list[Any] = list(runs.OPEN_RUN_STATUSES)
        if run_id is not None:
            sql, args = "SELECT * FROM epic_runs WHERE id = ?", [run_id]
        for run in conn.execute(sql, args).fetchall():
            if repo is not None and repo not in (run["repo"], _check_inputs(run, "config_change", {})["repo_path"]):
                continue
            action_id = _reserve_check(conn, run, "config_change", now)
            if action_id is not None:
                reserved.append(action_id)
    return reserved


def beads_health_status(conn: sqlite3.Connection, run_id: str) -> dict:
    """``state`` is ``healthy``, ``unhealthy``, ``checking``, ``unchecked`` or
    ``error``; ``message`` is plain words; ``fixes`` are the offered fixes.
    During a Beads outage (bead 1.8) ``outage`` names it and the message says
    Beads is unavailable."""
    status = _health_status(conn, run_id)
    from hermes_cli.kanban_run_store_outage import open_outage
    outage = open_outage(conn, run_id)
    status["outage"] = None
    if outage is not None and status["state"] != "healthy":
        status["outage"] = {"outage_id": outage.get("outage_id"), "started_at": outage.get("started_at")}
        status["message"] = (f"Beads is unavailable (outage {outage.get('outage_id')}): running cards "
                             f"continue, and no new run card is admitted until Beads answers again. "
                             f"{status['message']}")
    return status


def _health_status(conn: sqlite3.Connection, run_id: str) -> dict:
    check = latest_check(conn, run_id)
    if check is None:
        return {"state": "unchecked", "message": "Beads health has not been checked for this run yet.",
                "fixes": [], "action_id": None, "trigger": None}
    inputs = runs.action_inputs(check)
    base = {"action_id": check["id"], "trigger": inputs.get("trigger"), "fixes": []}
    if check["status"] in _OUTSTANDING:
        return {**base, "state": "checking",
                "message": f"Beads health is being checked ({inputs.get('trigger')}); no run work is admitted until it passes."}
    result = runs.action_result(check)
    if check["status"] != "accepted" or check["outcome"] != "succeeded" or "healthy" not in result:
        reason = check["reason"] or "the check did not finish"
        return {**base, "state": "error",
                "message": f"The Beads health check could not finish ({reason}); no run work is admitted."}
    if result.get("healthy"):
        return {**base, "state": "healthy", "message": result.get("summary") or "Beads is healthy."}
    return {**base, "state": "unhealthy", "fixes": result.get("fixes") or [],
            "message": result.get("summary") or "Beads is not healthy; no run work is admitted."}


def beads_admission_refusal(conn: sqlite3.Connection, run_id: str) -> Optional[str]:
    """The admission hook: None when the run may admit work as far as Beads
    is concerned, else the reason in plain words."""
    status = beads_health_status(conn, run_id)
    return None if status["state"] == "healthy" else status["message"]


def _phase(ctx: runs.RunStepContext) -> None:
    """Run phase: ask for a check at recovery and for a never-checked run,
    and record each settled check once as a ``beads_health`` run event."""
    if ctx.startup:
        _reserve_check(ctx.conn, ctx.run, "recovery", ctx.now)
    elif not _checks(ctx.conn, ctx.run_id):
        _reserve_check(ctx.conn, ctx.run, "initial", ctx.now)
    for check in _checks(ctx.conn, ctx.run_id):
        if check["status"] not in ("accepted", "rejected", "unknown"):
            continue
        if ctx.conn.execute(
            "SELECT 1 FROM epic_run_events WHERE run_id = ? AND kind = 'beads_health' AND action_id = ?",
            (ctx.run_id, check["id"]),
        ).fetchone():
            continue
        result = runs.action_result(check)
        ctx.event("beads_health", {
            "healthy": bool(result.get("healthy")) and check["status"] == "accepted",
            "trigger": runs.action_inputs(check).get("trigger"),
            "summary": result.get("summary") or check["reason"],
        }, action_id=check["id"])


def install() -> None:
    """Register the run phase (idempotent). The gateway calls this when it
    starts the executor; importing the module registers nothing."""
    from hermes_cli.kanban_run_phases import PHASE_ORDER
    runs.register_run_phase(PHASE_NAME, _phase, order=PHASE_ORDER[PHASE_NAME])


__all__ = [
    "TARGET",
    "TRIGGERS",
    "beads_admission_refusal",
    "beads_health_status",
    "install",
    "latest_check",
    "note_beads_config_change",
    "request_beads_health",
]


def _admission_check(conn: sqlite3.Connection, member: sqlite3.Row) -> Optional[str]:
    """Bead 2.7's Beads hook: refuse a run card while its run's Beads health is not healthy."""
    return beads_admission_refusal(conn, member["run_id"])


def install_admission_check() -> None:
    from hermes_cli import kanban_run_admission
    kanban_run_admission.register_beads_health_check(_admission_check)
