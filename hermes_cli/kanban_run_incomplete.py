"""Parked issues and incomplete runs (beads-epic-runner Decision 10; hermes-agent-dkt.24, task 4.3).

**Parked.** A required issue is parked when its run card (or a repair card of it) is ``blocked``
for one of the spec's two parking reasons, and the issue is neither integrated nor taken out of the
required set: its charged attempts ran out without progress (the budget, 1.5, and the breaker park it
with a ``gave_up`` event), or its elapsed-time cap was reached (:mod:`hermes_cli.kanban_run_elapsed`).
Independent issues keep running meanwhile, and a dependant shows "waiting on parked <id>"
(:func:`~hermes_cli.kanban_run_release.unmet`).

**Blocked, waiting on the owner** (hermes-agent-dkt.68). Any other block is not parking
(:func:`block_cause` names it): a ``capability`` block raised for an unlisted command, a card the owner
cancelled or terminated (``stopped``), a held end, a card the worker blocked (once, or twice behind a
block-recurrence question), or a card blocked on a discovery. Such a card does not make the run
incomplete: ``/epic status`` shows it ``blocked`` with its real reason, and when no question about the
card already asks the owner, the run sends one message per block naming it (:func:`notify_blocks`).
The run stays ``active``, so a claim right after the owner unblocks the card is admitted.

**Incomplete.** When nothing is outstanding (no card of the run can still move without the owner,
and no handoff, commit, verification or integration is in flight) and a required issue is parked,
the run's status becomes ``incomplete`` (:data:`~hermes_cli.kanban_epic_runs.INCOMPLETE`). Admission
refuses every claim while it is, and delivery never starts: a parked issue is a publication blocker
(:func:`~hermes_cli.kanban_run_delivery.publish_blockers`), not a dropped one. One ``blocker``
message per change of condition names the integrated SHA, each parked issue with why, and the
decision needed; it is not repeated on later ticks.

**Return to active.** The run keeps its identity. Once the condition no longer holds (the owner
unblocked or resolved the parked card, or the issue left the required set), the status returns to
``active`` with one notice, and the run carries on to normal delivery.
"""

from __future__ import annotations

import re
import sqlite3
from typing import Optional

from hermes_cli import kanban_epic_runs as runs

PHASE_NAME = "run_incomplete"
INCOMPLETE = runs.INCOMPLETE
INCOMPLETE_EVENT = "run_incomplete"
RESUMED_EVENT = "run_resumed"
PARKED = "blocked"

# Cards that cannot move again without the owner, or never will.
_SETTLED_CARD = ("done", "archived", PARKED)
_OPEN_HANDOFF = ("requested", "stamped", "accepted")
_OUTSTANDING_ACTION = ("reserved", "running", "finished", "unknown")


def _out_of_scope() -> tuple[str, ...]:
    from hermes_cli.kanban_run_delivery import DROPPED, VERIFY_ELSEWHERE
    return (DROPPED, VERIFY_ELSEWHERE)


# Why a run card is blocked (:func:`block_cause`). Only the first two are parking.
BUDGET = "budget"
ELAPSED_CAP = "elapsed_cap"
CAPABILITY = "capability"
STOPPED = "stopped"
HELD = "held"
DISCOVERY = "discovery"
REPEATED = "repeated_block"
WORKER = "worker_block"
UNKNOWN = "unknown"
PARKING_CAUSES = (BUDGET, ELAPSED_CAP)
# Causes the run tells the owner about itself (a discovery is settled by the run or asks its own
# question; a parked issue is in the incomplete blocker message).
_NOTIFY = (CAPABILITY, STOPPED, HELD, REPEATED, WORKER)

_CAPABILITY_REASON = re.compile(r"^Needs approval to run `(?P<cmd>.*)` \((?P<desc>.*)\), and nobody is attached",
                                re.DOTALL)


def _block_event(conn: sqlite3.Connection, task_id: str) -> Optional[sqlite3.Row]:
    """The card's newest block event; a ``blocked`` event that only classified a breaker park in
    place (``kanban_db.block_task``) is skipped, so the park itself is read."""
    from hermes_cli import kanban_db as kb
    for row in conn.execute(
            "SELECT id, kind, payload FROM task_events WHERE task_id = ? AND kind IN "
            "('blocked', 'gave_up', 'block_loop_detected') ORDER BY id DESC", (task_id,)):
        if not kb._json_dict(row["payload"]).get("classified_in_place"):
            return row
    return None


def _capability_why(reason: str) -> str:
    m = _CAPABILITY_REASON.match(reason)
    command = f" `{m['cmd']}` ({m['desc']})" if m else ""
    why = f"needs your approval for an unlisted command{command}"
    return why + ("; approve or change the command, then unblock the card to retry" if m
                  else f": {reason}" if reason else "; unblock the card to retry")


def block_cause(conn: sqlite3.Connection, task_id: str) -> dict:
    """Why a ``blocked`` card is blocked: ``{cause, parked, why, event_id}``. ``parked`` is true only
    for the spec's parking reasons (:data:`PARKING_CAUSES`); ``why`` is in plain words, with the
    pending question about the card, if any."""
    from hermes_cli import kanban_db as kb
    row = _block_event(conn, task_id)
    payload = kb._json_dict(row["payload"]) if row is not None else {}
    reason = str(payload.get("reason") or "").strip()
    if payload.get("budget_exhausted"):
        cause, why = BUDGET, (f"its charged attempts ran out without progress "
                              f"({payload.get('attempts_without_progress')} in a row)")
    elif row is not None and row["kind"] == "gave_up":
        cause, why = BUDGET, f"it failed {payload.get('failures')} times in a row"
    elif payload.get("elapsed_cap"):
        cause, why = ELAPSED_CAP, reason
    elif payload.get("kind") == "blocked_on_discovery" or _on_discovery(conn, task_id):
        cause, why = DISCOVERY, reason or "it was blocked on a discovery"
    elif payload.get("kind") == CAPABILITY:
        cause, why = CAPABILITY, _capability_why(reason)
    elif payload.get("stopped"):
        detail = reason.removeprefix("stopped:").strip()
        cause, why = STOPPED, ("terminated by you" + (f" ({detail})" if detail and detail != "cancelled" else "")
                               + "; unblock the card to retry")
    elif payload.get("held"):
        cause, why = HELD, f"{reason or 'held'}; unblock the card to retry"
    elif row is not None and (row["kind"] == "block_loop_detected"
                              or str(payload.get("question_key") or "").startswith("block_loop:")):
        cause, why = REPEATED, (f"its worker blocked {payload.get('recurrences') or 'twice'} times for the same "
                                f"reason: {reason or '(no reason given)'}")
    elif row is not None:
        cause, why = WORKER, f"its worker blocked it: {reason or '(no reason given)'}; unblock the card to retry"
    else:
        cause, why = UNKNOWN, "it was blocked"
    error = payload.get("error") if row is not None and row["kind"] == "gave_up" else None
    if error:
        why += f"; last error: {str(error)[:200]}"
    question = _pending_question(conn, task_id)
    if question is not None:
        why += f"; question #{question['id']} waits for your answer"
    return {"cause": cause, "parked": cause in PARKING_CAUSES, "why": why,
            "event_id": int(row["id"]) if row is not None else None}


def _on_discovery(conn: sqlite3.Connection, task_id: str) -> bool:
    """The card's newest handoff ended blocked on a discovery (:mod:`hermes_cli.kanban_run_blocked`)."""
    try:
        row = conn.execute("SELECT status FROM epic_run_handoffs WHERE task_id = ? "
                           "ORDER BY requested_at DESC, rowid DESC LIMIT 1", (task_id,)).fetchone()
    except sqlite3.OperationalError:
        return False
    return row is not None and row["status"] == "blocked"


def _pending_question(conn: sqlite3.Connection, task_id: str) -> Optional[sqlite3.Row]:
    return conn.execute(
        "SELECT id FROM epic_run_questions WHERE task_id = ? AND status = 'pending' ORDER BY id DESC LIMIT 1",
        (task_id,)).fetchone()


def _why(conn: sqlite3.Connection, task_id: str) -> str:
    """Why a card is blocked, in plain words, from its newest block event."""
    return block_cause(conn, task_id)["why"]


def _blocked_issues(conn: sqlite3.Connection, run_id: str) -> list[dict]:
    """Every required issue whose card (or a repair card of it) is ``blocked``, as
    ``{issue_id, task_id, why, cause, parked, event_id}``, in requirement order."""
    rows = conn.execute(
        "SELECT r.issue_id, r.repair_of, r.task_id, r.integrated_sha, r.status, t.status AS card "
        "FROM epic_run_requirements r LEFT JOIN tasks t ON t.id = r.task_id WHERE r.run_id = ? ORDER BY r.id",
        (run_id,)).fetchall()
    original = {r["issue_id"]: r for r in rows if r["repair_of"] is None}
    out, seen = [], set()
    for r in rows:
        issue = r["repair_of"] or r["issue_id"]
        req = original.get(issue)
        if (r["card"] != PARKED or issue in seen or req is None or req["integrated_sha"]
                or req["status"] in _out_of_scope()):
            continue
        seen.add(issue)
        out.append({"issue_id": issue, "task_id": r["task_id"], **block_cause(conn, r["task_id"])})
    return out


def parked_issues(conn: sqlite3.Connection, run_id: str) -> list[dict]:
    """The run's parked required issues, as ``{issue_id, task_id, why}`` (and the cause), in
    requirement order. Only the spec's parking reasons count (:data:`PARKING_CAUSES`)."""
    return [p for p in _blocked_issues(conn, run_id) if p["parked"]]


def blocked_issues(conn: sqlite3.Connection, run_id: str) -> list[dict]:
    """The run's required issues blocked for any other reason (waiting on the owner, not parked)."""
    return [p for p in _blocked_issues(conn, run_id) if not p["parked"]]


def issue_block(conn: sqlite3.Connection, run_id: str, issue_id: str) -> Optional[dict]:
    """The blocked entry for ``issue_id`` (``parked`` says whether it is parked), or None."""
    return next((p for p in _blocked_issues(conn, run_id) if p["issue_id"] == issue_id), None)


def parked_task(conn: sqlite3.Connection, run_id: str, issue_id: str) -> Optional[dict]:
    """The parked entry for ``issue_id``, or None when it is not parked."""
    return next((p for p in parked_issues(conn, run_id) if p["issue_id"] == issue_id), None)


def outstanding(conn: sqlite3.Connection, run_id: str) -> list[str]:
    """What can still move without the owner, in plain words (empty: nothing)."""
    from hermes_cli import kanban_db as kb
    from hermes_cli.kanban_run_delivery import is_final_check
    from hermes_cli.kanban_run_release import unmet_for_task
    out = []
    for card in conn.execute(
            "SELECT r.issue_id, r.task_id, t.status FROM epic_run_requirements r JOIN tasks t ON t.id = r.task_id "
            f"WHERE r.run_id = ? AND r.status NOT IN ({','.join('?' * len(_out_of_scope()))}) ORDER BY r.id",
            (run_id, *_out_of_scope())):
        if card["status"] in _SETTLED_CARD:
            continue
        if card["status"] == "todo" and (unmet_for_task(conn, card["task_id"])
                                         or kb.unsatisfied_parents(conn, card["task_id"])):
            continue  # waits on a prerequisite; nothing in flight can release it on its own
        out.append(f"card {card['task_id']} ({card['issue_id']}) is {card['status']}")
    for h in conn.execute(
            f"SELECT handoff_id, status FROM epic_run_handoffs WHERE run_id = ? AND status IN "
            f"({','.join('?' * len(_OPEN_HANDOFF))})", (run_id, *_OPEN_HANDOFF)):
        out.append(f"handoff {h['handoff_id']} is {h['status']}")
    for a in conn.execute(
            f"SELECT kind, action_key, status FROM epic_run_actions WHERE run_id = ? AND kind IN "
            f"('commit', 'verify', 'integrate') AND status IN ({','.join('?' * len(_OUTSTANDING_ACTION))})",
            (run_id, *_OUTSTANDING_ACTION)):
        if not is_final_check(a["kind"], a["action_key"]):
            out.append(f"a {a['kind']} action is {a['status']}")
    from hermes_cli.kanban_run_blocked import outstanding as blocked_outstanding
    out.extend(blocked_outstanding(conn, run_id))
    return out


def waiting_on_parked(parked: list[dict]) -> str:
    """``waiting on parked <id> (card <task>): <why>``, one clause per parked issue."""
    return "; ".join(f"waiting on parked {p['issue_id']} (card {p['task_id']}): {p['why']}" for p in parked)


def _latest(ctx: runs.RunStepContext, kind: str) -> Optional[sqlite3.Row]:
    return ctx.conn.execute("SELECT id, payload FROM epic_run_events WHERE run_id = ? AND kind = ? "
                            "ORDER BY id DESC LIMIT 1", (ctx.run_id, kind)).fetchone()


def _count(ctx: runs.RunStepContext, kind: str) -> int:
    return int(ctx.conn.execute("SELECT COUNT(*) FROM epic_run_events WHERE run_id = ? AND kind = ?",
                                (ctx.run_id, kind)).fetchone()[0])


def _set_status(ctx: runs.RunStepContext, status: str, need: str) -> bool:
    moved = ctx.conn.execute("UPDATE epic_runs SET status = ?, updated_at = ? WHERE id = ? AND status = ? "
                             "AND ended_at IS NULL", (status, ctx.now, ctx.run_id, need)).rowcount == 1
    if moved:
        ctx.event("run_status", {"status": status, "by": PHASE_NAME})
        ctx.run = runs.get_run(ctx.conn, ctx.run_id)
    return moved


def _blocker(ctx: runs.RunStepContext, sha: Optional[str], parked: list[dict]) -> None:
    """One ``run_incomplete`` event and one blocker message, unless the condition is unchanged."""
    condition = {"sha": sha, "parked": [{"issue_id": p["issue_id"], "task_id": p["task_id"]} for p in parked]}
    last = _latest(ctx, INCOMPLETE_EVENT)
    resumed = _latest(ctx, RESUMED_EVENT)
    if (last is not None and (resumed is None or resumed["id"] < last["id"])
            and runs._loads(last["payload"]) == condition):
        return
    ctx.event(INCOMPLETE_EVENT, condition)
    names = ", ".join(p["issue_id"] for p in parked)
    cards = ", ".join(f"card {p['task_id']}" for p in parked)
    runs.record_message(ctx.conn, ctx.run_id, f"incomplete:{_count(ctx, INCOMPLETE_EVENT)}", (
        f"Run {ctx.run_id} is incomplete at {sha or 'its base'}: {waiting_on_parked(parked)}. "
        f"Everything else is done; nothing is published or deployed. Decision needed for {names}: "
        f"unblock {cards} (or answer its question) to try again, or take it out of the run's scope."),
        kind="blocker")


def notify_blocks(ctx: runs.RunStepContext) -> None:
    """One message per block of a card that waits on the owner for a reason other than parking,
    keyed by the block event (a restart or a later tick records nothing new). Skipped when a
    question about the card already asks the owner (a block-recurrence question, for one), and for
    a discovery block, which the run settles or asks about itself."""
    for b in blocked_issues(ctx.conn, ctx.run_id):
        if b["cause"] not in _NOTIFY or b["event_id"] is None or _pending_question(ctx.conn, b["task_id"]):
            continue
        state = "stopped" if b["cause"] == STOPPED else "blocked"
        runs.record_message(ctx.conn, ctx.run_id, f"blocked:{b['task_id']}:{b['event_id']}", (
            f"Card {b['task_id']} ({b['issue_id']}) is {state}: {b['why']}. The run waits on "
            f"you for {b['issue_id']}; nothing is published until it is done."),
            kind="notice" if b["cause"] == STOPPED else "blocker")


def incomplete_phase(ctx: runs.RunStepContext) -> None:
    """Move the run between ``active`` and ``incomplete`` as the condition changes, and tell the
    owner about cards blocked waiting on them (:func:`notify_blocks`)."""
    if ctx.run["status"] not in ("active", INCOMPLETE):
        return
    notify_blocks(ctx)
    parked = parked_issues(ctx.conn, ctx.run_id)
    stuck = bool(parked) and not outstanding(ctx.conn, ctx.run_id)
    if stuck:
        if ctx.run["status"] == "active" and not _set_status(ctx, INCOMPLETE, "active"):
            return
        _blocker(ctx, ctx.run["expected_head"], parked)
    elif ctx.run["status"] == INCOMPLETE and _set_status(ctx, "active", INCOMPLETE):
        ctx.event(RESUMED_EVENT, {"sha": ctx.run["expected_head"], "parked": [p["issue_id"] for p in parked]})
        runs.record_message(ctx.conn, ctx.run_id, f"resumed:{_count(ctx, RESUMED_EVENT)}", (
            f"Run {ctx.run_id} is active again: the parked work was resolved, and the run carries on "
            "to delivery."), kind="notice")


def install() -> None:
    """Register the elapsed-time cap (hermes-agent-dkt.48), which parks, then this phase, which runs
    for active and incomplete runs (idempotent)."""
    from hermes_cli.kanban_run_elapsed import install as install_elapsed
    install_elapsed()
    from hermes_cli.kanban_run_phases import PHASE_ORDER
    runs.register_run_phase(PHASE_NAME, incomplete_phase, statuses=("active", INCOMPLETE),
                            order=PHASE_ORDER[PHASE_NAME])


__all__ = [
    "BUDGET", "CAPABILITY", "DISCOVERY", "ELAPSED_CAP", "HELD", "INCOMPLETE", "INCOMPLETE_EVENT", "PARKING_CAUSES",
    "PHASE_NAME", "REPEATED", "RESUMED_EVENT", "STOPPED", "UNKNOWN", "WORKER", "block_cause", "blocked_issues",
    "incomplete_phase", "install", "issue_block", "notify_blocks", "outstanding", "parked_issues", "parked_task",
    "waiting_on_parked",
]
