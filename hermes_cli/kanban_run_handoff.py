"""Provisional run handoffs the runner alone controls (beads-epic-runner Decision 6;
hermes-agent-dkt.17, task 3.2).

One row of ``epic_run_handoffs`` per attempt that asked for a handoff:

1. **requested.** The worker's ``epic_run_handoff`` tool calls :func:`save_request` before the
   worker exits. The request is bound to the attempt (task run id + claim) and holds the summary,
   per-criterion evidence, discoveries with item IDs, the attempt's recorded boundary and the
   handoff ID. Every sweep that would end the attempt (dead worker, max runtime, stale heartbeat,
   expired claim, orphaned claim) leaves a card with a pending request alone
   (:func:`pending_handoff`): the exit is a pending handoff, so nothing is charged or re-queued.
2. **The runner's commit.** The run phase (:func:`handoff_phase`) waits until the worker's
   process has exited, then reserves a ``commit`` action. The executor runs
   :func:`commit_handoff` outside the board lock: :func:`~hermes_cli.kanban_run_worker.runner_commit`
   commits the checkout with the Git dirs recorded before the worker ran, and the SHA is recorded
   durably on the action.
3. **stamped.** Accepting that result records the SHA on the request and moves the card to
   ``review``, stamped as a pending run handoff, in one transaction bound to the attempt. A
   restart after the commit but before the stamp: a finished commit action is settled by the next
   run step, and one left running is settled by :func:`observe_commit`, which finds the handoff's
   trailer on the checkout's HEAD. Either way the recorded SHA is stamped once, with no second
   commit. A nested repository or a failed commit is a rejected handoff.
4. Then, from verification (3.3) and integration (4.1/4.2):

   * **accepted** (:func:`accept_handoff`): the card stays in review until integrated, so its
     dependants keep waiting;
   * **rejected** (:func:`reject_handoff`): the card returns to ready with the reason, as one charge
     bound to the handoff ID, and the budget (:mod:`hermes_cli.kanban_budget`) sees it;
   * **integrated** (:func:`mark_integrated`): the card becomes done.

   A request whose attempt lost the card first (cancelled or reclaimed) is **superseded**.

A worker can instead end **blocked on a discovery** (``blocked_on`` on the request): no commit is
made, and :mod:`hermes_cli.kanban_run_blocked` parks the card uncharged until that discovery
settles, then resumes it (hermes-agent-dkt.44).

A stamped card (``stamped`` or ``accepted``) is the runner's alone: ordinary review selection,
slot reservation, direct review claims, approval, reopen and review notifications skip it
(:func:`stamped_task_ids`, :func:`is_stamped`). The stamp writes ``run_handoff_stamped``, which is
not a notifier event kind.

Each ``*_in_txn`` function runs inside the caller's write transaction (a run phase or an action's
``on_accept``); the plain function opens one.
"""

from __future__ import annotations

import json
import logging
import sqlite3
import time
import uuid
from typing import Any, Iterable, Optional

from hermes_cli.kanban_attempt import AttemptBinding, attempt_is_live

_log = logging.getLogger(__name__)

REQUESTED = "requested"
STAMPED = "stamped"
ACCEPTED = "accepted"
REJECTED = "rejected"
INTEGRATED = "integrated"
SUPERSEDED = "superseded"
# The runner owns the card in review while its handoff is in one of these.
STAMPED_STATUSES = (STAMPED, ACCEPTED)

COMMIT_KIND = "commit"
COMMIT_KEY_PREFIX = "commit:"
# Rounds of the runner's commit per handoff (a round ends without a commit only when an
# interrupted commit is observed not to have happened). Past this the handoff is rejected.
MAX_COMMIT_ROUNDS = 3
STAMP_EVENT = "run_handoff_stamped"
REJECT_EVENT = "run_handoff_rejected"
RUN_OUTCOME = "run_handoff"

_MAX_TEXT = 4000
_MAX_ITEMS = 50


class HandoffError(RuntimeError):
    pass


def _now() -> int:
    return int(time.time())


def _dumps(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"))


def _loads(text: Optional[str], default: Any) -> Any:
    try:
        value = json.loads(text) if text else default
    except (TypeError, ValueError):
        return default
    return value if isinstance(value, type(default)) else default


def _no_table(exc: sqlite3.OperationalError) -> bool:
    return "no such table" in str(exc)


def _write_txn(conn: sqlite3.Connection):
    from hermes_cli.kanban_db_connect import write_txn
    return write_txn(conn)


# --------------------------------------------------------------------------
# Reads
# --------------------------------------------------------------------------

def get_handoff(conn: sqlite3.Connection, handoff_id: str) -> Optional[sqlite3.Row]:
    return conn.execute("SELECT * FROM epic_run_handoffs WHERE handoff_id = ?", (handoff_id,)).fetchone()


def list_handoffs(
    conn: sqlite3.Connection, *, run_id: Optional[str] = None, task_id: Optional[str] = None,
    statuses: Iterable[str] = (),
) -> list[sqlite3.Row]:
    """Handoffs oldest first, filtered by run, card and status (verification's seam, 3.3)."""
    sql, args = "SELECT * FROM epic_run_handoffs WHERE 1 = 1", []
    if run_id is not None:
        sql, args = sql + " AND run_id = ?", [*args, run_id]
    if task_id is not None:
        sql, args = sql + " AND task_id = ?", [*args, task_id]
    statuses = tuple(statuses)
    if statuses:
        sql += f" AND status IN ({','.join('?' * len(statuses))})"
        args.extend(statuses)
    return conn.execute(sql + " ORDER BY requested_at, rowid", args).fetchall()


def pending_handoff(conn: sqlite3.Connection, task_id: str, run_id: Optional[int]) -> Optional[sqlite3.Row]:
    """The saved, not yet stamped request of attempt ``run_id``, unless a cancellation's durable
    stop on that attempt outranks it. Sweeps leave such a card alone. None on a board without
    the table."""
    if run_id is None:
        return None
    from hermes_cli.kanban_interruptions import stop_requested
    try:
        row = conn.execute(
            "SELECT * FROM epic_run_handoffs WHERE task_id = ? AND attempt_run_id = ? AND status = ?",
            (task_id, int(run_id), REQUESTED),
        ).fetchone()
    except sqlite3.OperationalError as exc:
        if _no_table(exc):
            return None
        raise
    if row is None or stop_requested(conn, task_id, run_id):
        return None
    return row


def stamped_task_ids(conn: sqlite3.Connection) -> set[str]:
    """Cards in review that carry a live run-handoff stamp."""
    try:
        rows = conn.execute(
            "SELECT DISTINCT h.task_id FROM epic_run_handoffs h JOIN tasks t ON t.id = h.task_id "
            f"WHERE t.status = 'review' AND h.status IN ({','.join('?' * len(STAMPED_STATUSES))})",
            STAMPED_STATUSES,
        ).fetchall()
    except sqlite3.OperationalError as exc:
        if _no_table(exc):
            return set()
        raise
    return {r[0] for r in rows}


def is_stamped(conn: sqlite3.Connection, task_id: str) -> bool:
    """True when ``task_id`` is a stamped run card: the runner alone may move it."""
    try:
        row = conn.execute(
            "SELECT 1 FROM epic_run_handoffs h JOIN tasks t ON t.id = h.task_id "
            "WHERE h.task_id = ? AND t.status = 'review' "
            f"AND h.status IN ({','.join('?' * len(STAMPED_STATUSES))}) LIMIT 1",
            (task_id, *STAMPED_STATUSES),
        ).fetchone()
    except sqlite3.OperationalError as exc:
        if _no_table(exc):
            return False
        raise
    return row is not None


def handoff_requested_for_run(conn: sqlite3.Connection, task_id: str, run_id: Optional[int]) -> bool:
    """True when attempt ``run_id`` saved a handoff request (any status but superseded): its goal
    loop is over."""
    if run_id is None:
        return False
    try:
        row = conn.execute(
            "SELECT 1 FROM epic_run_handoffs WHERE task_id = ? AND attempt_run_id = ? AND status != ?",
            (task_id, int(run_id), SUPERSEDED),
        ).fetchone()
    except sqlite3.OperationalError as exc:
        if _no_table(exc):
            return False
        raise
    return row is not None


# --------------------------------------------------------------------------
# The worker's request (tools/epic_run_handoff_tool.py)
# --------------------------------------------------------------------------

def _text(value: Any, limit: int = _MAX_TEXT) -> str:
    return str(value if value is not None else "").strip()[:limit]


def _normalize_evidence(value: Any) -> list[dict]:
    out = []
    for item in (value if isinstance(value, list) else [])[:_MAX_ITEMS]:
        if isinstance(item, dict):
            out.append({"criterion": _text(item.get("criterion"), 500),
                        "evidence": _text(item.get("evidence"))})
        elif item is not None:
            out.append({"criterion": "", "evidence": _text(item)})
    return out


def _discovery_tags(item: dict) -> dict:
    """What a discovery names beyond its text (Decision 12): the existing required criterion it
    affects, an existing issue it matches, whether it seems required, and its scope. Only the keys
    the worker gave are kept; :mod:`hermes_cli.kanban_run_discoveries` classifies them."""
    tags: dict = {}
    for key in ("criterion", "issue"):
        if _text(item.get(key), 200):
            tags[key] = _text(item.get(key), 200)
    if item.get("required") is True:
        tags["required"] = True
    scope = item.get("scope")
    if isinstance(scope, str):
        scope = [scope]
    if isinstance(scope, list) and any(_text(p, 300) for p in scope):
        tags["scope"] = [_text(p, 300) for p in scope[:_MAX_ITEMS] if _text(p, 300)]
    return tags


def _normalize_discoveries(handoff_id: str, value: Any) -> list[dict]:
    """Each discovery gets an item ID derived from the handoff ID, so a replay names the same
    items (bead 3.4 files them)."""
    out = []
    for item in (value if isinstance(value, list) else [])[:_MAX_ITEMS]:
        text = _text(item.get("text") or item.get("description")) if isinstance(item, dict) else _text(item)
        if text:
            out.append({"item_id": f"{handoff_id}.d{len(out) + 1}", "text": text,
                        **(_discovery_tags(item) if isinstance(item, dict) else {})})
    return out


def blocking_item(req: sqlite3.Row) -> Optional[dict]:
    """The discovery a request's worker is blocked on, or None for an ordinary handoff."""
    return next((d for d in _loads(req["discoveries"], []) if isinstance(d, dict) and d.get("blocking")), None)


def save_request(
    conn: sqlite3.Connection, *, task_id: str, attempt: AttemptBinding, boundary: dict,
    summary: Any, evidence: Any = None, discoveries: Any = None,
    changed_paths: Iterable[str] = (), blocked_on: Any = None,
) -> dict:
    """Save the attempt's handoff request on the board; return ``handoff_id`` and whether it was
    already saved (one request per attempt: a repeated call returns the first). Refused unless
    the attempt still holds a card of an open epic run and ``boundary`` is that attempt's.

    ``blocked_on`` (a discovery item) ends the attempt blocked on that discovery instead: it is
    saved as the request's last discovery, marked ``blocking``."""
    from hermes_cli import kanban_db as kb
    from hermes_cli.kanban_epic_runs import OPEN_RUN_STATUSES, _insert_event
    from hermes_cli.kanban_run_cards import run_membership

    if not attempt.claim_lock:
        raise HandoffError("this attempt holds no claim, so its handoff cannot be bound to it")
    with _write_txn(conn):
        existing = conn.execute(
            "SELECT handoff_id, status FROM epic_run_handoffs WHERE task_id = ? AND attempt_run_id = ?",
            (task_id, int(attempt.run_id)),
        ).fetchone()
        if existing is not None:
            return {"handoff_id": existing["handoff_id"], "already_requested": True,
                    "status": existing["status"]}
        if not attempt_is_live(conn, task_id, attempt):
            raise HandoffError(f"attempt {attempt.run_id} no longer holds task {task_id}; nothing saved")
        member = run_membership(conn, task_id)
        if member is None or member["run_status"] not in OPEN_RUN_STATUSES:
            raise HandoffError(f"task {task_id} is not a card of an open epic run")
        if (str(boundary.get("task_id")) != task_id or boundary.get("run_id") != member["run_id"]
                or boundary.get("attempt") != int(attempt.run_id)):
            raise HandoffError("the recorded run-worker boundary is not this attempt's")
        handoff_id = f"rh_{uuid.uuid4().hex[:12]}"
        evidence_list = _normalize_evidence(evidence)
        found = _normalize_discoveries(handoff_id, discoveries)
        if blocked_on is not None:
            item = _normalize_discoveries(handoff_id, [blocked_on])
            if not item:
                raise HandoffError("a blocked ending needs the discovery it is blocked on, with its text")
            found.append({**item[0], "item_id": f"{handoff_id}.d{len(found) + 1}", "blocking": True})
        paths = sorted({str(p) for p in changed_paths if p})[:1000]
        now = _now()
        conn.execute(
            "INSERT INTO epic_run_handoffs (handoff_id, run_id, task_id, attempt_run_id, claim_lock, "
            "status, summary, evidence, discoveries, boundary, changed_paths, requested_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (handoff_id, member["run_id"], task_id, int(attempt.run_id), attempt.claim_lock, REQUESTED,
             _text(summary), _dumps(evidence_list), _dumps(found), _dumps(boundary), _dumps(paths), now),
        )
        payload = {"handoff_id": handoff_id, "changed_paths": paths, "evidence": len(evidence_list),
                   "discoveries": [d["item_id"] for d in found]}
        if blocked_on is not None:
            payload["blocked_on"] = found[-1]["item_id"]
        kb._append_event(conn, task_id, "run_handoff_requested", payload, run_id=int(attempt.run_id))
        _insert_event(conn, member["run_id"], "run_handoff_requested", {"task_id": task_id, **payload})
    return {"handoff_id": handoff_id, "already_requested": False, "status": REQUESTED}


# --------------------------------------------------------------------------
# The run phase: reserve the runner's commit once the worker has exited
# --------------------------------------------------------------------------

def _worker_exited(conn: sqlite3.Connection, task_id: str) -> bool:
    """The attempt's worker process is gone (the dead-worker sweep's test)."""
    from hermes_cli.kanban_db_dispatch import _worker_alive
    from hermes_cli.kanban_owner_recovery import owner_reclaim_blocked
    row = conn.execute("SELECT worker_pid, worker_started_at FROM tasks WHERE id = ?", (task_id,)).fetchone()
    if row is None:
        return False
    if row["worker_pid"] and _worker_alive(row["worker_pid"], row["worker_started_at"]):
        return False
    return not owner_reclaim_blocked(conn, task_id, crash_sweep=True)


def _commit_rounds(conn: sqlite3.Connection, run_id: str, handoff_id: str) -> list[sqlite3.Row]:
    return conn.execute(
        "SELECT * FROM epic_run_actions WHERE run_id = ? AND kind = ? AND action_key LIKE ? ORDER BY id",
        (run_id, COMMIT_KIND, f"{COMMIT_KEY_PREFIX}{handoff_id}:%"),
    ).fetchall()


def _supersede_in_txn(conn: sqlite3.Connection, req: sqlite3.Row, reason: str,
                      from_statuses: tuple[str, ...] = (REQUESTED,)) -> bool:
    from hermes_cli import kanban_db as kb
    from hermes_cli.kanban_epic_runs import _insert_event
    cur = conn.execute(
        "UPDATE epic_run_handoffs SET status = ?, reason = ?, settled_at = ? WHERE handoff_id = ? "
        f"AND status IN ({','.join('?' * len(from_statuses))})",
        (SUPERSEDED, reason, _now(), req["handoff_id"], *from_statuses),
    )
    if cur.rowcount == 1:
        payload = {"handoff_id": req["handoff_id"], "reason": reason}
        kb._append_event(conn, req["task_id"], "run_handoff_superseded", payload, run_id=req["attempt_run_id"])
        _insert_event(conn, req["run_id"], "run_handoff_superseded", {"task_id": req["task_id"], **payload})
    return cur.rowcount == 1


DROPPED_REASON = "its issue was dropped from the run's scope"


def supersede_dropped_in_txn(conn: sqlite3.Connection, req: sqlite3.Row, *, reason: str = DROPPED_REASON) -> bool:
    """Supersede an open handoff (requested, stamped or accepted) whose issue was dropped from the
    run's scope (hermes-agent-dkt.72), or whose run work is no longer wanted (a closed-elsewhere
    ``verify``, hermes-agent-dkt.73): it is never committed, verified or integrated."""
    return _supersede_in_txn(conn, req, reason, (REQUESTED, *STAMPED_STATUSES))


def _issue_dropped(conn: sqlite3.Connection, req: sqlite3.Row) -> bool:
    from hermes_cli.kanban_run_drop import issue_dropped
    return issue_dropped(conn, req["run_id"], req["task_id"])


def handoff_phase(ctx) -> None:
    """Run phase: for each requested handoff of the run whose worker has exited, reserve the
    runner's commit (one outstanding round at a time), or park the card when its worker ended
    blocked on a discovery. A request whose attempt lost the card, or was cancelled, is
    superseded."""
    from hermes_cli.kanban_interruptions import stop_requested
    for req in ctx.conn.execute(
        "SELECT * FROM epic_run_handoffs WHERE run_id = ? AND status = ? ORDER BY requested_at",
        (ctx.run_id, REQUESTED),
    ).fetchall():
        task_id, attempt = req["task_id"], AttemptBinding(int(req["attempt_run_id"]), req["claim_lock"])
        if _issue_dropped(ctx.conn, req):
            supersede_dropped_in_txn(ctx.conn, req)
            continue
        if stop_requested(ctx.conn, task_id, attempt.run_id):
            _supersede_in_txn(ctx.conn, req, "the attempt was cancelled")
            continue
        if not attempt_is_live(ctx.conn, task_id, attempt):
            _supersede_in_txn(ctx.conn, req, "the attempt no longer holds the card")
            continue
        if not _worker_exited(ctx.conn, task_id):
            continue
        blocking = blocking_item(req)
        if blocking is not None:
            from hermes_cli.kanban_run_blocked import park_in_txn
            park_in_txn(ctx, req, blocking)
            continue
        rounds = _commit_rounds(ctx.conn, ctx.run_id, req["handoff_id"])
        if any(r["status"] in ("reserved", "running", "finished", "unknown") for r in rounds):
            continue
        if len(rounds) >= MAX_COMMIT_ROUNDS:
            reject_in_txn(ctx.conn, req["handoff_id"], "the runner could not commit the checkout")
            continue
        ctx.reserve(
            COMMIT_KIND,
            inputs={
                "handoff_id": req["handoff_id"], "task_id": task_id, "attempt_run_id": attempt.run_id,
                "boundary": _loads(req["boundary"], {}),
                "message": f"{task_id}: run handoff {req['handoff_id']}\n\n{req['summary'] or ''}".strip(),
            },
            expected_head=None,
            key=f"{COMMIT_KEY_PREFIX}{req['handoff_id']}:{len(rounds) + 1}",
        )


# --------------------------------------------------------------------------
# Executor side: the runner's commit and its observation (outside the board lock)
# --------------------------------------------------------------------------

def commit_handoff(inputs: dict) -> tuple[str, dict, Optional[str]]:
    """Commit the checkout after the worker exited: ``(outcome, result, reason)``. Idempotent
    (``runner_commit`` finds a commit already carrying this handoff's trailer). A nested
    repository or a failing commit is ``failed``, which rejects the handoff."""
    from hermes_cli.kanban_run_worker import (NestedRepositoryError, RunWorkerBoundary, RunWorkerError,
                                              runner_commit)
    try:
        boundary = RunWorkerBoundary.from_dict(inputs["boundary"])
        commit = runner_commit(boundary, handoff_id=str(inputs["handoff_id"]),
                               message=str(inputs.get("message") or inputs["handoff_id"]))
    except NestedRepositoryError as exc:
        return "failed", {"error": str(exc), "nested_repository": True}, str(exc)
    except (RunWorkerError, KeyError, TypeError) as exc:
        return "failed", {"error": str(exc)}, f"runner commit failed: {exc}"
    return "succeeded", {"sha": commit.sha, "changed_paths": list(commit.changed_paths),
                         "created": commit.created}, None


def observe_commit(inputs: dict) -> tuple[str, dict, Optional[str]]:
    """Settle an interrupted commit: ``(verdict, result, reason)``. The checkout's HEAD carrying
    this handoff's trailer means the commit happened (``succeeded``, with its SHA); otherwise it
    did not (``failed`` with ``not_committed``, so the phase commits again)."""
    from hermes_cli.kanban_run_worker import (HANDOFF_TRAILER, RunWorkerBoundary, RunWorkerError,
                                              _changed_paths, _git_ok)
    try:
        boundary = RunWorkerBoundary.from_dict(inputs["boundary"])
        head = _git_ok(boundary, "rev-parse", "HEAD").strip()
        trailer = _git_ok(boundary, "log", "-1", f"--format=%(trailers:key={HANDOFF_TRAILER},valueonly)", head)
        if trailer.strip() == str(inputs["handoff_id"]):
            return "succeeded", {"sha": head, "changed_paths": list(_changed_paths(boundary, head)),
                                 "created": True}, None
    except (RunWorkerError, KeyError, TypeError) as exc:
        return "pending", {}, f"could not read the checkout: {exc}"
    return "failed", {"not_committed": True}, "the checkout's HEAD carries no commit for this handoff"


# --------------------------------------------------------------------------
# Accepting the commit: record the SHA and stamp (inside the run step)
# --------------------------------------------------------------------------

def on_commit_accepted(ctx, action: sqlite3.Row) -> None:
    """``on_accept`` for ``commit`` actions: stamp a commit, retry one that never happened, reject
    a failed one."""
    from hermes_cli.kanban_epic_runs import action_inputs, action_result
    inputs, result = action_inputs(action), action_result(action)
    if isinstance(result.get("observation"), dict):  # settled by observe_commit after a restart
        result = {**result, **result["observation"]}
    req = get_handoff(ctx.conn, str(inputs.get("handoff_id") or ""))
    if req is None or req["status"] != REQUESTED:
        ctx.event("commit_ignored", {"handoff_id": inputs.get("handoff_id"),
                                     "reason": "no requested handoff to stamp"}, action_id=action["id"])
        return
    if _issue_dropped(ctx.conn, req):  # dropped while the commit ran: never stamped, verified or integrated
        supersede_dropped_in_txn(ctx.conn, req)
        ctx.event("commit_ignored", {"handoff_id": req["handoff_id"], "reason": DROPPED_REASON},
                  action_id=action["id"])
        return
    if action["outcome"] == "succeeded" and result.get("sha"):
        _stamp_in_txn(ctx, req, action, result)
    elif result.get("not_committed"):
        return  # the next phase pass commits again (a new round)
    else:
        reject_in_txn(ctx.conn, req["handoff_id"],
                      f"runner commit failed: {action['reason'] or result.get('error') or 'unknown error'}")


def _stamp_in_txn(ctx, req: sqlite3.Row, action: sqlite3.Row, result: dict) -> None:
    from hermes_cli import kanban_db as kb
    conn, task_id = ctx.conn, req["task_id"]
    attempt = AttemptBinding(int(req["attempt_run_id"]), req["claim_lock"])
    sha, paths = str(result["sha"]), [str(p) for p in result.get("changed_paths") or []]
    # The SHA is recorded on the request whatever happens to the card.
    conn.execute("UPDATE epic_run_handoffs SET candidate_commit = ?, changed_paths = ? WHERE handoff_id = ?",
                 (sha, _dumps(paths), req["handoff_id"]))
    if not attempt_is_live(conn, task_id, attempt):
        _supersede_in_txn(conn, req, "the attempt lost the card before the stamp")
        return
    cur = conn.execute(
        "UPDATE tasks SET status = 'review', claim_lock = NULL, claim_expires = NULL, worker_pid = NULL, "
        "worker_started_at = NULL, last_heartbeat_at = NULL "
        "WHERE id = ? AND status = 'running' AND current_run_id = ? AND claim_lock IS ?",
        (task_id, attempt.run_id, attempt.claim_lock),
    )
    if cur.rowcount != 1:
        _supersede_in_txn(conn, req, "the card left running before the stamp")
        return
    conn.execute("UPDATE epic_run_handoffs SET status = ?, stamped_at = ? WHERE handoff_id = ? AND status = ?",
                 (STAMPED, ctx.now, req["handoff_id"], REQUESTED))
    stamp = {"handoff_id": req["handoff_id"], "candidate_commit": sha, "changed_paths": paths,
             "evidence": _loads(req["evidence"], []), "discoveries": _loads(req["discoveries"], [])}
    kb._end_run(conn, task_id, outcome=RUN_OUTCOME, status="review", summary=req["summary"],
                metadata={k: stamp[k] for k in ("handoff_id", "candidate_commit", "changed_paths")},
                expected_run_id=attempt.run_id)
    kb._append_event(conn, task_id, STAMP_EVENT, stamp, run_id=attempt.run_id)
    ctx.event(STAMP_EVENT, {"task_id": task_id, "handoff_id": req["handoff_id"], "candidate_commit": sha},
              action_id=action["id"])


# --------------------------------------------------------------------------
# Accepted, rejected, integrated
# --------------------------------------------------------------------------

def _settle(conn: sqlite3.Connection, req: sqlite3.Row, status: str, *, reason: Optional[str] = None,
            verdict: Optional[dict] = None, from_statuses: Iterable[str]) -> bool:
    from_statuses = tuple(from_statuses)
    cur = conn.execute(
        "UPDATE epic_run_handoffs SET status = ?, reason = COALESCE(?, reason), settled_at = ? "
        f"WHERE handoff_id = ? AND status IN ({','.join('?' * len(from_statuses))})",
        (status, reason, _now(), req["handoff_id"], *from_statuses),
    )
    if cur.rowcount == 1 and verdict:
        conn.execute("UPDATE epic_run_handoffs SET verdict = ? WHERE handoff_id = ?",
                     (_dumps(verdict), req["handoff_id"]))
    return cur.rowcount == 1


def accept_in_txn(conn: sqlite3.Connection, handoff_id: str, *, verdict: Optional[dict] = None) -> bool:
    """Verification passed: the card stays in review, stamped, until :func:`mark_integrated`."""
    from hermes_cli import kanban_db as kb
    from hermes_cli.kanban_epic_runs import _insert_event
    req = get_handoff(conn, handoff_id)
    if req is None or not _settle(conn, req, ACCEPTED, verdict=verdict, from_statuses=(STAMPED,)):
        return False
    payload = {"handoff_id": handoff_id, "candidate_commit": req["candidate_commit"]}
    kb._append_event(conn, req["task_id"], "run_handoff_accepted", payload, run_id=req["attempt_run_id"])
    _insert_event(conn, req["run_id"], "run_handoff_accepted", {"task_id": req["task_id"], **payload})
    return True


def accept_handoff(conn: sqlite3.Connection, handoff_id: str, *, verdict: Optional[dict] = None) -> bool:
    with _write_txn(conn):
        return accept_in_txn(conn, handoff_id, verdict=verdict)


def _charge_in_txn(conn: sqlite3.Connection, task_id: str, error: str, handoff_id: str,
                   failure_limit: Optional[int]) -> dict:
    """One charge against the breaker for one rejected handoff (the caller's status CAS makes it
    once per handoff ID). Parks the card ``blocked`` when the breaker trips or the budget's
    attempts without progress run out."""
    from hermes_cli import kanban_db as kb
    from hermes_cli.kanban_budget import attempts_without_progress, card_limits
    from hermes_cli.kanban_db_dispatch import configured_failure_limit
    row = conn.execute("SELECT consecutive_failures, max_retries FROM tasks WHERE id = ?", (task_id,)).fetchone()
    failures = int(row["consecutive_failures"] or 0) + 1
    limit = int(row["max_retries"]) if row["max_retries"] is not None else int(
        failure_limit if failure_limit is not None else configured_failure_limit())
    conn.execute("UPDATE tasks SET consecutive_failures = ?, last_failure_error = ? WHERE id = ?",
                 (failures, error[:500], task_id))
    no_progress = attempts_without_progress(budget_history(conn, task_id))
    max_no_progress = card_limits(_kanban_config()).max_attempts_without_progress
    charge = {"failures": failures, "effective_limit": limit, "attempts_without_progress": no_progress}
    if failures >= limit or no_progress >= max_no_progress:
        conn.execute("UPDATE tasks SET status = 'blocked' WHERE id = ? AND status IN ('ready', 'todo')", (task_id,))
        # Below the breaker limit the counter cannot hold the card: the budget's park is sticky.
        kb._append_event(conn, task_id, "gave_up", {
            **charge, "error": error[:500], "trigger_outcome": REJECT_EVENT, "handoff_id": handoff_id,
            **({} if failures >= limit else {"sticky": True, "budget_exhausted": True})})
        charge["parked"] = True
    return charge


def _kanban_config() -> dict:
    try:
        from hermes_cli.config import load_config_readonly
        kanban = (load_config_readonly() or {}).get("kanban")
    except Exception:
        return {}
    return kanban if isinstance(kanban, dict) else {}


def reject_in_txn(conn: sqlite3.Connection, handoff_id: str, reason: str, *,
                  verdict: Optional[dict] = None, failure_limit: Optional[int] = None) -> bool:
    """Return the card to ready (``todo`` behind an open parent) with ``reason``, as one charge
    bound to the handoff ID. A handoff whose attempt already lost the card is superseded instead,
    uncharged. False when nothing changed (already settled, or superseded)."""
    from hermes_cli import kanban_db as kb
    from hermes_cli.kanban_epic_runs import _insert_event
    req = get_handoff(conn, handoff_id)
    if req is None or req["status"] not in (REQUESTED, *STAMPED_STATUSES):
        return False
    task_id, reason = req["task_id"], _text(reason, 500) or "rejected"
    landing = kb._landing_status_after_parents(conn, task_id)
    error = f"run handoff {handoff_id} rejected: {reason}"
    if req["status"] == REQUESTED:
        attempt = AttemptBinding(int(req["attempt_run_id"]), req["claim_lock"])
        if not attempt_is_live(conn, task_id, attempt):
            _supersede_in_txn(conn, req, "the attempt no longer holds the card")
            return False
        moved = conn.execute(
            "UPDATE tasks SET status = ?, claim_lock = NULL, claim_expires = NULL, worker_pid = NULL, "
            "worker_started_at = NULL, last_heartbeat_at = NULL "
            "WHERE id = ? AND status = 'running' AND current_run_id = ? AND claim_lock IS ?",
            (landing, task_id, attempt.run_id, attempt.claim_lock),
        ).rowcount == 1
        if moved:
            kb._end_run(conn, task_id, outcome=REJECT_EVENT, status=landing, error=error,
                        metadata={"handoff_id": handoff_id}, expected_run_id=attempt.run_id)
    else:
        moved = conn.execute(
            "UPDATE tasks SET status = ? WHERE id = ? AND status = 'review' AND current_run_id IS NULL",
            (landing, task_id),
        ).rowcount == 1
        if moved:
            conn.execute("UPDATE task_runs SET error = ? WHERE id = ?", (error, req["attempt_run_id"]))
    if not moved:
        _supersede_in_txn(conn, req, "the card left the runner's control before the rejection")
        return False
    if not _settle(conn, req, REJECTED, reason=reason, verdict=verdict,
                   from_statuses=(REQUESTED, *STAMPED_STATUSES)):
        return False
    charge = _charge_in_txn(conn, task_id, error, handoff_id, failure_limit)
    payload = {"handoff_id": handoff_id, "reason": reason, "status": landing, "charged": True, **charge}
    kb._append_event(conn, task_id, REJECT_EVENT, payload, run_id=req["attempt_run_id"])
    _insert_event(conn, req["run_id"], REJECT_EVENT, {"task_id": task_id, **payload})
    return True


def reject_handoff(conn: sqlite3.Connection, handoff_id: str, reason: str, *,
                   verdict: Optional[dict] = None, failure_limit: Optional[int] = None) -> bool:
    with _write_txn(conn):
        return reject_in_txn(conn, handoff_id, reason, verdict=verdict, failure_limit=failure_limit)


def integrate_in_txn(conn: sqlite3.Connection, handoff_id: str, *, integrated_sha: str) -> bool:
    """The hook bead 4.2 calls once an accepted handoff's commit is integrated and the combined
    checks pass: the card becomes done and its requirement records the integration. Dependants are
    promoted by the next ``recompute_ready`` (every dispatcher tick runs one)."""
    from hermes_cli import kanban_db as kb
    from hermes_cli.kanban_epic_runs import _insert_event
    req = get_handoff(conn, handoff_id)
    if req is None or req["status"] != ACCEPTED:
        return False
    now = _now()
    if conn.execute(
        "UPDATE tasks SET status = 'done', completed_at = ?, consecutive_failures = 0, "
        "last_failure_error = NULL WHERE id = ? AND status = 'review' AND current_run_id IS NULL",
        (now, req["task_id"]),
    ).rowcount != 1:
        return False
    _settle(conn, req, INTEGRATED, from_statuses=(ACCEPTED,))
    conn.execute(
        "UPDATE epic_run_requirements SET status = 'integrated', integrated_sha = ?, updated_at = ? "
        "WHERE run_id = ? AND task_id = ?", (integrated_sha, now, req["run_id"], req["task_id"]))
    payload = {"run_handoff": handoff_id, "candidate_commit": req["candidate_commit"],
               "integrated_sha": integrated_sha}
    kb._append_event(conn, req["task_id"], "completed", payload, run_id=req["attempt_run_id"])
    _insert_event(conn, req["run_id"], "run_handoff_integrated", {"task_id": req["task_id"], **payload})
    return True


def mark_integrated(conn: sqlite3.Connection, handoff_id: str, *, integrated_sha: str) -> bool:
    from hermes_cli import kanban_db as kb
    with _write_txn(conn):
        done = integrate_in_txn(conn, handoff_id, integrated_sha=integrated_sha)
    if done:
        kb.recompute_ready(conn)
    return done


# --------------------------------------------------------------------------
# The budget's view
# --------------------------------------------------------------------------

def budget_history(conn: sqlite3.Connection, task_id: str) -> list:
    """The card's handoffs as :class:`~hermes_cli.kanban_budget.Attempt` records, oldest first.
    Verification's checks (``verdict`` given to accept/reject) are the progress test; a
    commit alone never is."""
    from hermes_cli.kanban_budget import Attempt
    out = []
    for row in list_handoffs(conn, task_id=task_id, statuses=(REJECTED, *STAMPED_STATUSES, INTEGRATED)):
        verification = _loads(row["verdict"], {})
        checks = verification.get("checks") if isinstance(verification.get("checks"), dict) else {}
        reproduced = verification.get("reproduced") if isinstance(verification.get("reproduced"), list) else []
        out.append(Attempt(
            attempt_id=row["handoff_id"], checks={str(k): v is True for k, v in checks.items()},
            reproduced=frozenset(str(r) for r in reproduced),
            commits=(row["candidate_commit"],) if row["candidate_commit"] else (),
            started_at=float(row["requested_at"])))
    return out


# --------------------------------------------------------------------------
# Wiring
# --------------------------------------------------------------------------

def install() -> None:
    """Register the run phase and the ``commit`` result rule (idempotent)."""
    from hermes_cli import kanban_epic_runs as runs
    from hermes_cli.kanban_run_phases import PHASE_ORDER
    runs.register_run_phase("run_handoff", handoff_phase, order=PHASE_ORDER["run_handoff"])
    runs.register_action_rules(COMMIT_KIND, on_accept=on_commit_accepted)


__all__ = [
    "ACCEPTED",
    "COMMIT_KIND",
    "INTEGRATED",
    "REJECTED",
    "REQUESTED",
    "STAMPED",
    "STAMPED_STATUSES",
    "SUPERSEDED",
    "HandoffError",
    "accept_handoff",
    "accept_in_txn",
    "blocking_item",
    "budget_history",
    "commit_handoff",
    "get_handoff",
    "handoff_phase",
    "handoff_requested_for_run",
    "install",
    "integrate_in_txn",
    "is_stamped",
    "list_handoffs",
    "mark_integrated",
    "observe_commit",
    "on_commit_accepted",
    "pending_handoff",
    "reject_handoff",
    "reject_in_txn",
    "save_request",
    "stamped_task_ids",
]
