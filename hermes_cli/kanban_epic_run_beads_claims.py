"""Beads claims for epic runs, board side (hermes-agent-dkt.14, task 2.6).

Design Decisions 1 and 4 of ``beads-epic-runner``: claiming an issue in
Beads is an executor ``claim`` action, run outside the board lock, and a
writer is admitted only after the claim is confirmed.

* The ``beads_claims`` run phase reserves a claim for each required issue
  whose run card is ready and whose claim is not confirmed, once Beads is
  healthy. Keys are ``claim:issue:<n>:<issue id>`` with no expected head, so
  moving the integration head never discards a claim. Reserving the same key
  twice is one row; a claim that did not take (someone else holds the issue,
  or bd failed) is tried again under the next round after a back-off.
* The executor (:mod:`gateway.epic_run_beads_claims`) reads the issue by ID
  first: a claim this run's actor already holds is confirmed, not claimed
  again. A claim interrupted by a restart is held as unknown and settled the
  same way, by reading the issue by ID.
* Two admission checks (:func:`install_admission_checks`): ``owner_claim``
  refuses an issue someone else holds and names them, so the card waits with
  that reason in :func:`hermes_cli.kanban_run_admission.parallelism_status`;
  ``beads_claim`` (reason ``claim_unconfirmed``) refuses any card whose claim
  is not yet confirmed.
* A claim confirms one attempt (bead 1.8): once an attempt under the issue
  has ended, the next one waits for a new round, which reads the issue by ID
  (no second claim in Beads). So every admission follows a fresh Beads read,
  and an unreadable Beads is noticed before a retry starts.

The run's actor is ``terms["beads"]["actor"]`` (or ``terms["actor"]``),
else ``hermes-epic-run/<run id>``.
"""

from __future__ import annotations

import sqlite3
from typing import Optional

from hermes_cli import kanban_epic_runs as runs
from hermes_cli.kanban_run_admission import CLAIM_UNCONFIRMED, OWNER_CLAIM

PHASE_NAME = "beads_claims"
KEY_PREFIX = "claim:issue:"
CLAIM_EVENT = "beads_claim"
CLAIM_RETRY_SECONDS = 60
CLAIM_RETRY_MAX_SECONDS = 600
_OUTSTANDING = ("reserved", "running", "finished", "unknown")


def claim_key(issue_id: str, round_: int) -> str:
    return f"{KEY_PREFIX}{int(round_)}:{issue_id}"


def _terms(run: sqlite3.Row) -> tuple[dict, dict]:
    terms = runs._loads(run["terms"]) or {}
    if not isinstance(terms, dict):
        terms = {}
    beads = terms.get("beads") if isinstance(terms.get("beads"), dict) else {}
    return terms, beads


def run_actor(run: sqlite3.Row) -> str:
    """The Beads actor this run claims issues as."""
    terms, beads = _terms(run)
    return str(beads.get("actor") or terms.get("actor") or f"hermes-epic-run/{run['id']}")


def _repo_path(run: sqlite3.Row) -> Optional[str]:
    terms, beads = _terms(run)
    return beads.get("repo_path") or terms.get("repo_path") or run["repo"]


def claim_rounds(conn: sqlite3.Connection, run_id: str, issue_id: str) -> list[sqlite3.Row]:
    """Every claim action for one issue of a run, oldest first."""
    rows = conn.execute(
        "SELECT * FROM epic_run_actions WHERE run_id = ? AND kind = 'claim' AND action_key LIKE ? "
        "ORDER BY id", (run_id, KEY_PREFIX + "%"),
    ).fetchall()
    return [r for r in rows if runs.action_inputs(r).get("issue_id") == issue_id]


def _last_attempt_end(conn: sqlite3.Connection, run_id: str, issue_id: str) -> int:
    """When the last attempt of a card working under ``issue_id`` ended (0: none has)."""
    row = conn.execute(
        "SELECT MAX(tr.ended_at) FROM task_runs tr JOIN epic_run_requirements r ON r.task_id = tr.task_id "
        "WHERE r.run_id = ? AND COALESCE(r.repair_of, r.issue_id) = ?", (run_id, issue_id),
    ).fetchone()
    return int(row[0] or 0) if row else 0


def claim_state(conn: sqlite3.Connection, run_id: str, issue_id: str) -> dict:
    """``state`` is ``confirmed``, ``owned`` (``owner`` names who holds it),
    ``claiming``, ``unclaimed``, ``reconfirm`` (confirmed before an attempt
    that has since ended) or ``error``; ``message`` is plain words."""
    rounds = claim_rounds(conn, run_id, issue_id)
    if not rounds:
        return {"state": "unclaimed", "owner": None,
                "message": f"{issue_id} has not been claimed in Beads yet"}
    latest = rounds[-1]
    if latest["status"] in _OUTSTANDING:
        return {"state": "claiming", "owner": None,
                "message": f"the Beads claim of {issue_id} is not confirmed yet"}
    result = runs.action_result(latest)
    observed = result.get("observation") if isinstance(result.get("observation"), dict) else {}
    owner = result.get("owner") or observed.get("owner")
    if latest["status"] == "accepted" and latest["outcome"] == "succeeded":
        if _last_attempt_end(conn, run_id, issue_id) > int(latest["settled_at"] or 0):
            return {"state": "reconfirm", "owner": None,
                    "message": f"the Beads claim of {issue_id} is read again before the next attempt"}
        return {"state": "confirmed", "owner": None,
                "message": f"{issue_id} is claimed by {runs.action_inputs(latest).get('actor')}"}
    if owner:
        return {"state": "owned", "owner": owner,
                "message": f"{issue_id} is claimed by {owner} in Beads; it waits until they release it"}
    reason = latest["reason"] or result.get("error") or "the claim did not take"
    return {"state": "error", "owner": None,
            "message": f"the Beads claim of {issue_id} failed ({reason})"}


def _beads_ready(conn: sqlite3.Connection, run_id: str) -> bool:
    """Claims are written only while the run's Beads health check passes, with no Beads outage
    open and no Beads write unknown (bead 1.8)."""
    from hermes_cli.kanban_epic_run_beads_health import beads_admission_refusal
    from hermes_cli.kanban_run_store_outage import beads_writes_blocked
    return beads_admission_refusal(conn, run_id) is None and beads_writes_blocked(conn, run_id) is None


def _record_settled(ctx: runs.RunStepContext, issue_id: str, rounds: list[sqlite3.Row]) -> None:
    """One ``beads_claim`` run event per settled claim round."""
    for action in rounds:
        if action["status"] not in ("accepted", "rejected"):
            continue
        if ctx.conn.execute(
            "SELECT 1 FROM epic_run_events WHERE run_id = ? AND kind = ? AND action_id = ?",
            (ctx.run_id, CLAIM_EVENT, action["id"]),
        ).fetchone():
            continue
        result = runs.action_result(action)
        observed = result.get("observation") if isinstance(result.get("observation"), dict) else {}
        ctx.event(CLAIM_EVENT, {
            "issue_id": issue_id,
            "actor": runs.action_inputs(action).get("actor"),
            "claimed": action["status"] == "accepted" and action["outcome"] == "succeeded",
            "owner": result.get("owner") or observed.get("owner"),
            "found_existing": bool(result.get("found_existing") or observed.get("found_existing")),
            "reason": action["reason"],
        }, action_id=action["id"])


def _due(ctx: runs.RunStepContext, rounds: list[sqlite3.Row]) -> bool:
    """Whether the next claim round may be reserved now."""
    if not rounds:
        return True
    latest = rounds[-1]
    if latest["status"] in _OUTSTANDING:
        return False
    if latest["status"] == "accepted" and latest["outcome"] == "succeeded":
        return False
    failed = 0
    for action in reversed(rounds):
        if action["status"] == "accepted" and action["outcome"] == "succeeded":
            break
        failed += 1
    wait = min(CLAIM_RETRY_SECONDS * 2 ** (failed - 1), CLAIM_RETRY_MAX_SECONDS)
    return ctx.now >= (latest["settled_at"] or 0) + wait


def _phase(ctx: runs.RunStepContext) -> None:
    beads_ready = _beads_ready(ctx.conn, ctx.run_id)
    actor = run_actor(ctx.run)
    repo = _repo_path(ctx.run)
    for req in ctx.conn.execute(
        # A repair card (hermes-agent-dkt.21) works under the claim of the issue it repairs.
        "SELECT COALESCE(r.repair_of, r.issue_id) AS issue_id, r.task_id AS task_id, t.status AS status "
        "FROM epic_run_requirements r JOIN tasks t ON t.id = r.task_id WHERE r.run_id = ? ORDER BY r.id",
        (ctx.run_id,),
    ).fetchall():
        rounds = claim_rounds(ctx.conn, ctx.run_id, req["issue_id"])
        _record_settled(ctx, req["issue_id"], rounds)
        if not beads_ready or req["status"] != "ready":
            continue
        reconfirm = bool(rounds) and claim_state(ctx.conn, ctx.run_id, req["issue_id"])["state"] == "reconfirm"
        if not (reconfirm or _due(ctx, rounds)):
            continue
        round_ = len(rounds) + 1
        ctx.reserve(
            "claim",
            inputs={"issue_id": req["issue_id"], "task_id": req["task_id"], "actor": actor,
                    "repo_path": repo, "round": round_},
            expected_head=None,
            key=claim_key(req["issue_id"], round_),
        )


def install() -> None:
    """Register the run phase (idempotent). The gateway calls this when it
    starts the executor; importing the module registers nothing."""
    from hermes_cli.kanban_run_phases import PHASE_ORDER
    runs.register_run_phase(PHASE_NAME, _phase, order=PHASE_ORDER[PHASE_NAME])


# --------------------------------------------------------------------------
# Admission
# --------------------------------------------------------------------------

def beads_issue_id(conn: sqlite3.Connection, run_id: str, issue_id: str) -> str:
    """The Beads issue a requirement row works under: a repair card's row (hermes-agent-dkt.21)
    names the issue it repairs, which holds the claim."""
    row = conn.execute(
        "SELECT COALESCE(repair_of, issue_id) FROM epic_run_requirements WHERE run_id = ? AND issue_id = ?",
        (run_id, issue_id),
    ).fetchone()
    return str(row[0]) if row is not None and row[0] else issue_id


def _owner_check(conn: sqlite3.Connection, member: sqlite3.Row) -> Optional[str]:
    state = claim_state(conn, member["run_id"], beads_issue_id(conn, member["run_id"], member["issue_id"]))
    return state["message"] if state["state"] == "owned" else None


def _confirmed_check(conn: sqlite3.Connection, member: sqlite3.Row) -> Optional[str]:
    state = claim_state(conn, member["run_id"], beads_issue_id(conn, member["run_id"], member["issue_id"]))
    return None if state["state"] == "confirmed" else state["message"]


def install_admission_checks() -> None:
    """A run card is admitted only after its issue's claim is confirmed; an
    issue someone else holds waits with the owner named."""
    from hermes_cli import kanban_run_admission as adm
    adm.register_admission_check(OWNER_CLAIM, _owner_check, reason=OWNER_CLAIM)
    adm.register_admission_check("beads_claim", _confirmed_check, reason=CLAIM_UNCONFIRMED)


__all__ = [
    "CLAIM_UNCONFIRMED",
    "KEY_PREFIX",
    "OWNER_CLAIM",
    "beads_issue_id",
    "claim_key",
    "claim_rounds",
    "claim_state",
    "install",
    "install_admission_checks",
    "run_actor",
]
