"""Cleaning up after every run end, not only delivery (hermes-agent-dkt.66).

dkt.55's ``closeout`` runs only as the last delivery step, so a run that ended any other way (an
owner abandoning it, a cancelled run, a run ended while ``incomplete``) left its attempt checkouts
and ``wt/`` branches behind. A run *ends* when its ``ended_at`` is set: that is the board's own
meaning of finished (the one-unfinished-run index and :func:`~hermes_cli.kanban_epic_runs.run_step`
key on it). ``incomplete`` alone is not an end: the run keeps its identity and returns to active, and
a parked issue keeps its last evidence, its failed checkout included (1.6, Decision 10).

**Why a sweep after the end.** Delivery cleans up *before* the run ends because the executor only
claims actions of active runs. Other ends have no run step of their own to put a step before, and
a run can be ended by any path (including by hand), so the faithful equivalent is a sweep the run
step runs once the run has ended: a phase registered for
:data:`~hermes_cli.kanban_epic_runs.ENDED`, whose ``closeout`` action (key ``closeout:end:<round>``)
the executor may claim after the end. It runs the same :func:`~hermes_cli.kanban_run_closeout.run_closeout`
as delivery, with no epic: it never reads, closes or asks about the epic.

* A delivered run is settled at once: its closeout ran before it was delivered.
* The sweep waits while a card of the run is running (a live worker in its checkout) or an action of
  the run is still in flight or held unknown, so nothing is removed under a worker or a commit.
* A checkout that does not match its record (not a ``wt/`` branch, a checkout on another branch or a
  detached HEAD, a folder that is not a worktree) is left alone and reported: such a round settles
  the sweep instead of being retried, since it would be refused the same way every time.
* Any other failure is retried after a back-off; after :data:`~hermes_cli.kanban_run_delivery.MAX_ROUNDS`
  the run sends one message naming what is still there. An ended run has no phase left to consume an
  answer, so it does not ask a question.
* Settling records :data:`~hermes_cli.kanban_epic_runs.END_SETTLED_EVENT` and one ``notice``, key
  ``end_cleanup``, so a second sweep is a no-op.
* Every step of the ended run still only ``reserved`` that the executor can no longer claim (anything
  but a settle observation or this sweep's own ``closeout:end:`` round) is withdrawn (``rejected``,
  ``action_rejected`` with ``withdrawn``) whatever way the run ended, so none stays ``reserved``
  forever (hermes-agent-dkt.71). Abandon already withdraws its delivery steps in its own transaction;
  this covers every other end and every kind.
"""

from __future__ import annotations

import sqlite3
from typing import Optional

from hermes_cli import kanban_epic_runs as runs
from hermes_cli import kanban_run_closeout as closeout

PHASE_NAME = "run_end_cleanup"
MESSAGE_KEY = "end_cleanup"
_OUTSTANDING = ("reserved", "running", "finished", "unknown")
_IN_FLIGHT = ("running", "finished", "unknown")


def end_key(round_: int) -> str:
    return f"{runs.END_CLEANUP_PREFIX}{int(round_)}"


def _rounds(ctx: runs.RunStepContext) -> list[sqlite3.Row]:
    return ctx.conn.execute(
        "SELECT * FROM epic_run_actions WHERE run_id = ? AND kind = ? AND action_key LIKE ? ORDER BY id",
        (ctx.run_id, closeout.CLOSEOUT_KIND, runs.END_CLEANUP_PREFIX + "%")).fetchall()


def _busy(ctx: runs.RunStepContext) -> bool:
    """A live worker in one of the run's checkouts, or an action of the run still in flight."""
    if ctx.conn.execute(
            "SELECT 1 FROM epic_run_requirements q JOIN tasks t ON t.id = q.task_id "
            "WHERE q.run_id = ? AND t.status = 'running' LIMIT 1", (ctx.run_id,)).fetchone():
        return True
    return ctx.conn.execute(
        f"SELECT 1 FROM epic_run_actions WHERE run_id = ? AND kind NOT IN ('observe', ?) AND status IN "
        f"({','.join('?' * len(_IN_FLIGHT))}) LIMIT 1",
        (ctx.run_id, closeout.CLOSEOUT_KIND, *_IN_FLIGHT)).fetchone() is not None


def _settles(action: sqlite3.Row) -> bool:
    """An accepted round that ends the sweep: it succeeded, or it failed only on checkouts that
    do not match their record (a retry would refuse them the same way)."""
    if action["status"] != "accepted":
        return False
    if action["outcome"] == "succeeded":
        return True
    result = runs.action_result(action)
    refused = result.get("refused") or []
    return bool(refused) and set(result.get("errors") or []) <= set(refused)


def _report(ctx: runs.RunStepContext, result: dict, *, gave_up: Optional[str] = None) -> str:
    head = f"Run {ctx.run_id} ended ({ctx.run['status']})."
    removed = len(result.get("removed_checkouts") or [])
    branches = len(result.get("removed_branches") or [])
    if gave_up is not None:
        left = result.get("left") or []
        return (f"{head} Its cleanup could not finish after {len(_rounds(ctx))} tries: {gave_up}."
                + (f" Still there: {', '.join(left)}." if left else ""))
    line = f"{head} Cleanup removed {removed} attempt checkout{'' if removed == 1 else 's'} and {branches} wt/ branch" \
           f"{'' if branches == 1 else 'es'}"
    refused = result.get("refused") or []
    if refused:
        line += f"; left alone because they do not match the run's record: {'; '.join(refused)}"
    else:
        line += "; no attempt checkout or wt/ branch of this run is left"
    dirty = result.get("dirty") or []
    if dirty:
        shown = ", ".join(dirty[:5]) + (f" and {len(dirty) - 5} more" if len(dirty) > 5 else "")
        return line + f"; the working tree still has changes the run did not make: {shown}."
    return line + "."


def _already_settled(ctx: runs.RunStepContext) -> bool:
    """An ended run is still stepped while it has an action to settle; the sweep stays done."""
    return ctx.conn.execute("SELECT 1 FROM epic_run_events WHERE run_id = ? AND kind = ? LIMIT 1",
                            (ctx.run_id, runs.END_SETTLED_EVENT)).fetchone() is not None


def _settle(ctx: runs.RunStepContext, payload: dict, body: Optional[str] = None) -> None:
    ctx.event(runs.END_SETTLED_EVENT, payload)
    if body is not None:
        runs.record_message(ctx.conn, ctx.run_id, MESSAGE_KEY, body, kind="notice")


def _withdraw_unclaimable(ctx: runs.RunStepContext) -> None:
    """Withdraw the ended run's reserved steps the executor will never claim (see the module doc)."""
    reason = f"run ended ({ctx.run['status']}) before it ran"
    for action in ctx.conn.execute(
            "SELECT id, kind, action_key FROM epic_run_actions WHERE run_id = ? AND status = 'reserved' "
            "AND NOT (kind = 'observe' AND action_key LIKE ?) AND NOT (kind = ? AND action_key LIKE ?) ORDER BY id",
            (ctx.run_id, runs.SETTLE_OBSERVE_PREFIX + "%", closeout.CLOSEOUT_KIND,
             runs.END_CLEANUP_PREFIX + "%")).fetchall():
        if ctx.conn.execute("UPDATE epic_run_actions SET status = 'rejected', reason = ?, settled_at = ? "
                            "WHERE id = ? AND status = 'reserved'", (reason, ctx.now, action["id"])).rowcount:
            ctx.event("action_rejected", {"kind": action["kind"], "reason": reason, "withdrawn": True},
                      action_id=action["id"])
            ctx.result.rejected.append(action["id"])


def end_cleanup_phase(ctx: runs.RunStepContext) -> None:
    """Remove an ended run's attempt checkouts and ``wt/`` branches (see the module doc)."""
    from hermes_cli.kanban_run_delivery import DELIVERED, MAX_ROUNDS, RETRY_MAX_SECONDS, RETRY_SECONDS, _repo_path
    if ctx.run["ended_at"] is None:
        return
    _withdraw_unclaimable(ctx)
    if _already_settled(ctx):
        return
    if ctx.run["status"] == DELIVERED:
        _settle(ctx, {"by": "delivery"})  # its closeout ran before it was delivered (dkt.55)
        return
    if _busy(ctx):
        return
    rounds = _rounds(ctx)
    if any(r["status"] in _OUTSTANDING for r in rounds):
        return
    last = rounds[-1] if rounds else None
    if last is not None and _settles(last):
        result = runs.action_result(last)
        _settle(ctx, {"by": PHASE_NAME, "action_id": int(last["id"]), "refused": result.get("refused") or []},
                _report(ctx, result))
        return
    if len(rounds) >= MAX_ROUNDS:
        reason = (last["reason"] if last is not None else None) or "the cleanup did not run"
        _settle(ctx, {"by": PHASE_NAME, "gave_up": reason},
                _report(ctx, runs.action_result(last) if last is not None else {}, gave_up=reason))
        return
    if rounds:
        wait = min(RETRY_SECONDS * 2 ** (len(rounds) - 1), RETRY_MAX_SECONDS)
        if ctx.now < (rounds[-1]["settled_at"] or 0) + wait:
            return
    round_ = len(rounds) + 1
    # No epic: the end cleanup never reads or asks about the epic, whatever way the run ended.
    inputs = {**closeout.closeout_inputs(ctx.conn, ctx.run, _repo_path(ctx.run)), "epic_id": None, "round": round_}
    ctx.reserve(closeout.CLOSEOUT_KIND, inputs=inputs, expected_head=None, key=end_key(round_))


def install() -> None:
    """Register the phase for ended runs (idempotent)."""
    from hermes_cli.kanban_run_phases import PHASE_ORDER
    runs.register_run_phase(PHASE_NAME, end_cleanup_phase, statuses=(runs.ENDED,), order=PHASE_ORDER[PHASE_NAME])


__all__ = ["MESSAGE_KEY", "PHASE_NAME", "end_cleanup_phase", "end_key", "install"]
