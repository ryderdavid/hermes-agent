"""A worker can end an attempt blocked on a discovery (beads-epic-runner Decisions 6 and 12;
hermes-agent-dkt.44).

Instead of handing work in, a run worker can end with ``epic_run_handoff`` and
``blocked_on_discovery``: the request is saved like any handoff, and its blocking discovery is its
last item, marked ``blocking`` (:func:`~hermes_cli.kanban_run_handoff.save_request`).

**Parked.** Once the worker has exited, the handoff phase calls :func:`park_in_txn` instead of
reserving the runner's commit: nothing is committed or verified. In one transaction bound to the
attempt, the card moves from ``running`` to ``blocked`` (a sticky ``blocked`` event names the
discovery), the attempt's run ends with the end cause ``blocked_on_discovery`` (held: neither
retried nor charged; the failure count and the budget's history are untouched), and the handoff
becomes ``blocked``.

**Settled.** The discovery goes through the discovery rules like any other
(:mod:`hermes_cli.kanban_run_discoveries`). The :data:`PHASE_NAME` phase waits until it settles:

* **under an existing criterion**: the Beads child is filed (the discovering issue depends on it)
  and then closed. The phase reads the child's status with ``observe`` actions (target
  :data:`TARGET`, read-only, keyed ``observe:discovery_child:<discovery id>:<round>``), backing off
  between rounds, only while the run's Beads check is healthy;
* **a new obligation**: its one question is answered;
* **a follow-up**: it is filed; **an existing issue**: it is matched.

Then the card returns to ready (``todo`` behind an open parent) with its failure count as it was,
a comment says what settled, and the handoff becomes ``resumed``. A card someone else moved out of
``blocked`` meanwhile is left where it is, and the handoff is resumed all the same.

Until then the card is blocked, not parked (:func:`hermes_cli.kanban_run_incomplete.block_cause`;
hermes-agent-dkt.68): a discovery block never turns the run ``incomplete``. While the run itself
can still settle the discovery (record it, file it, or read the child's status), :func:`outstanding`
says so. A question waiting for the owner is not outstanding; the question is the owner's message.
"""

from __future__ import annotations

import sqlite3
from typing import Optional

from hermes_cli import kanban_epic_runs as runs
from hermes_cli import kanban_run_discoveries as disc

PHASE_NAME = "run_blocked"
BLOCKED = "blocked"
RESUMED = "resumed"
TARGET = "discovery_child"
OBSERVE_PREFIX = f"observe:{TARGET}:"
RUN_OUTCOME = "blocked_on_discovery"
BLOCK_EVENT = "run_handoff_blocked"
RESUME_EVENT = "run_handoff_resumed"
AUTHOR = "epic-runner"

_OUTSTANDING = ("reserved", "running", "finished", "unknown")


def observe_key(did: str, round_: int) -> str:
    return f"{OBSERVE_PREFIX}{did}:{int(round_)}"


def _did(handoff: sqlite3.Row, item: dict) -> str:
    return disc.discovery_id(handoff["handoff_id"], str(item["item_id"]))


def park_in_txn(ctx: runs.RunStepContext, req: sqlite3.Row, item: dict) -> None:
    """The worker of ``req`` exited blocked on ``item``: park its card, uncharged."""
    from hermes_cli import kanban_db as kb
    from hermes_cli.kanban_attempt import AttemptBinding
    from hermes_cli.kanban_interruptions import BLOCKED_ON_DISCOVERY, EndCause
    from hermes_cli.kanban_run_handoff import REQUESTED, _supersede_in_txn
    conn, task_id = ctx.conn, req["task_id"]
    attempt = AttemptBinding(int(req["attempt_run_id"]), req["claim_lock"])
    did = _did(req, item)
    if conn.execute(
        "UPDATE tasks SET status = 'blocked', claim_lock = NULL, claim_expires = NULL, worker_pid = NULL, "
        "worker_started_at = NULL, last_heartbeat_at = NULL "
        "WHERE id = ? AND status = 'running' AND current_run_id = ? AND claim_lock IS ?",
        (task_id, attempt.run_id, attempt.claim_lock),
    ).rowcount != 1:
        _supersede_in_txn(conn, req, "the card left running before it was parked")
        return
    conn.execute("UPDATE epic_run_handoffs SET status = ?, reason = ? WHERE handoff_id = ? AND status = ?",
                 (BLOCKED, f"blocked on discovery {did}", req["handoff_id"], REQUESTED))
    end_cause = EndCause(BLOCKED_ON_DISCOVERY, detail=did).as_metadata()
    kb._end_run(conn, task_id, outcome=RUN_OUTCOME, status="blocked", summary=req["summary"],
                metadata={"handoff_id": req["handoff_id"], "discovery_id": did, "end_cause": end_cause},
                expected_run_id=attempt.run_id)
    # A sticky block: recompute_ready never promotes it; only this phase (or the owner) resumes it.
    kb._append_event(conn, task_id, "blocked", {
        "kind": RUN_OUTCOME, "reason": f"blocked on discovery {did}: {item.get('text')}",
        "handoff_id": req["handoff_id"], "discovery_id": did, "end_cause": end_cause,
    }, run_id=attempt.run_id)
    ctx.event(BLOCK_EVENT, {"task_id": task_id, "handoff_id": req["handoff_id"], "discovery_id": did})


def _blocked(conn: sqlite3.Connection, run_id: str) -> list[tuple[sqlite3.Row, dict]]:
    from hermes_cli.kanban_run_handoff import blocking_item
    out = []
    for handoff in conn.execute("SELECT * FROM epic_run_handoffs WHERE run_id = ? AND status = ? "
                                "ORDER BY requested_at, rowid", (run_id, BLOCKED)).fetchall():
        item = blocking_item(handoff)
        if item is not None:
            out.append((handoff, item))
    return out


def _watches(conn: sqlite3.Connection, run_id: str, did: str) -> list[sqlite3.Row]:
    return conn.execute(
        "SELECT * FROM epic_run_actions WHERE run_id = ? AND kind = 'observe' AND action_key LIKE ? ORDER BY id",
        (run_id, f"{OBSERVE_PREFIX}{did}:%"),
    ).fetchall()


def _child_closed(conn: sqlite3.Connection, run_id: str, did: str) -> bool:
    return any(w["status"] == "accepted" and w["outcome"] == "succeeded" and runs.action_result(w).get("closed")
               for w in _watches(conn, run_id, did))


def _question(conn: sqlite3.Connection, question_id: Optional[int]) -> Optional[sqlite3.Row]:
    if question_id is None:
        return None
    return conn.execute("SELECT * FROM epic_run_questions WHERE id = ?", (question_id,)).fetchone()


def _settled(ctx: runs.RunStepContext, row: Optional[sqlite3.Row]) -> Optional[str]:
    """What settled the discovery, in plain words, or None while it has not settled."""
    if row is None:
        return None
    if row["kind"] == disc.EXISTING and row["status"] == disc.MATCHED:
        return f"it matches the existing issue {row['matched_issue']}"
    if row["kind"] == disc.FOLLOW_UP and row["status"] == disc.FILED:
        return f"it is filed as the follow-up {row['beads_id']}"
    if row["question_id"] is not None and row["kind"] in (disc.OBLIGATION, disc.FOLLOW_UP):
        # A new obligation settles once the owner answers it, whatever the answer then does: propose
        # adding it, or file it as a follow-up (hermes-agent-dkt.45).
        question = _question(ctx.conn, row["question_id"])
        if question is not None and question["status"] != "pending":
            return f"question #{question['id']} was answered: {question['answer']}"
        return None
    if row["kind"] == disc.CRITERION and row["status"] == disc.FILED:
        if _child_closed(ctx.conn, ctx.run_id, row["discovery_id"]):
            return f"its Beads child {row['beads_id']} under {row['criterion_id']} is closed"
        _watch(ctx, row)
    return None


def _watch(ctx: runs.RunStepContext, row: sqlite3.Row) -> None:
    """Reserve the next read of a criterion child's status, after a back-off."""
    if not disc._beads_ready(ctx.conn, ctx.run_id):
        return
    watches = _watches(ctx.conn, ctx.run_id, row["discovery_id"])
    if not disc._due(ctx, watches):
        return
    from hermes_cli.kanban_epic_run_beads_claims import _repo_path
    round_ = len(watches) + 1
    ctx.reserve("observe", inputs={"target": TARGET, "repo_path": _repo_path(ctx.run), "issue_id": row["beads_id"],
                                   "discovery_id": row["discovery_id"], "round": round_},
                expected_head=None, key=observe_key(row["discovery_id"], round_))


def _resume(ctx: runs.RunStepContext, handoff: sqlite3.Row, did: str, why: str) -> None:
    from hermes_cli import kanban_db as kb
    task_id = handoff["task_id"]
    landing = kb._landing_status_after_parents(ctx.conn, task_id)
    # The failure count stays as it was: the blocked attempt was not charged, and resuming is no reset.
    moved = ctx.conn.execute("UPDATE tasks SET status = ? WHERE id = ? AND status = 'blocked' "
                             "AND current_run_id IS NULL", (landing, task_id)).rowcount == 1
    note = f"Resumed after discovery {did}: {why}." if moved else (
        f"Discovery {did} settled ({why}); the card had already left blocked.")
    if moved:
        kb._append_event(ctx.conn, task_id, "unblocked", {
            "status": landing, "resumed_after_discovery": did, "handoff_id": handoff["handoff_id"]})
        kb.add_comment(ctx.conn, task_id, AUTHOR, note)
    ctx.conn.execute("UPDATE epic_run_handoffs SET status = ?, reason = ?, settled_at = ? "
                     "WHERE handoff_id = ? AND status = ?", (RESUMED, note, ctx.now, handoff["handoff_id"], BLOCKED))
    ctx.event(RESUME_EVENT, {"task_id": task_id, "handoff_id": handoff["handoff_id"], "discovery_id": did,
                             "status": landing if moved else None, "why": why})


def _phase(ctx: runs.RunStepContext) -> None:
    from hermes_cli import kanban_db as kb
    for handoff, item in _blocked(ctx.conn, ctx.run_id):
        did = _did(handoff, item)
        if kb._task_status(ctx.conn, handoff["task_id"]) != "blocked":
            _resume(ctx, handoff, did, "someone else moved the card")
            continue
        why = _settled(ctx, disc.get_discovery(ctx.conn, did))
        if why is not None:
            _resume(ctx, handoff, did, why)


def outstanding(conn: sqlite3.Connection, run_id: str) -> list[str]:
    """Blocked handoffs the run can still settle on its own, in plain words (for
    :func:`hermes_cli.kanban_run_incomplete.outstanding`)."""
    out = []
    for handoff, item in _blocked(conn, run_id):
        did = _did(handoff, item)
        row = disc.get_discovery(conn, did)
        if row is not None and row["kind"] == disc.OBLIGATION:
            continue  # waits for the owner's answer
        if row is None or row["status"] == disc.RECORDED:
            out.append(f"card {handoff['task_id']} waits for discovery {did} to be filed")
        elif row["kind"] == disc.CRITERION:
            out.append(f"card {handoff['task_id']} waits for Beads child {row['beads_id']} of discovery {did} "
                       "to close")
        else:
            out.append(f"card {handoff['task_id']} resumes after discovery {did}")
    return out


def install() -> None:
    """Register the phase, for active and incomplete runs (idempotent): an answer can resume a
    card while the run is incomplete."""
    from hermes_cli.kanban_run_phases import PHASE_ORDER
    runs.register_run_phase(PHASE_NAME, _phase, statuses=("active", runs.INCOMPLETE),
                            order=PHASE_ORDER[PHASE_NAME])


__all__ = ["BLOCKED", "OBSERVE_PREFIX", "PHASE_NAME", "RESUMED", "TARGET", "install", "observe_key",
           "outstanding", "park_in_txn"]
