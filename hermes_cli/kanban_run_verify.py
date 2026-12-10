"""Verification of stamped run handoffs (beads-epic-runner Decision 7; hermes-agent-dkt.18, task 3.3).

1. **The run phase** (:func:`verify_phase`) reserves one ``verify`` action per stamped handoff,
   under the key ``verify:<handoff>:<round>``. Its inputs name the candidate commit the runner
   made, the attempt's expected base, the repository's Git metadata and the run's snapshot with
   its digest. It carries no expected head: a sibling advancing the integration head calls for a
   fresh combined check (integration, 4.1), not a new candidate verification.
2. **The executor** runs :func:`run_verification` outside the board lock, in a context that
   cannot reach the board or any credential (:mod:`hermes_cli.kanban_run_verify_context`):

   * **ancestry:** the candidate descends from its expected base;
   * **changed paths:** every path between the base and the candidate;
   * **frozen check files:** the candidate has not changed a check file the snapshot froze from
     the base, so the checks it is judged by are the base's;
   * **the checks** (``checks/commands.json``) and **the checkout probes** of the card's issue
     (``required-set.json``), all through :func:`agent.verify.handoff.gate_handoff` with the
     sealed container as its executor. The gate reads ``git status`` on the clone before and
     after, and fails closed when it cannot be read or shows tracked changes.

   The verdict is bound to the candidate SHA, the expected base and the probe digest (the
   snapshot's digest, which covers the probes and check commands).
3. **Accepting the result** (:func:`on_verify_accepted`): a passing verdict that still matches the
   handoff and the run's snapshot accepts the handoff (:func:`~hermes_cli.kanban_run_handoff.accept_in_txn`);
   a failing one rejects it, naming the failed check, so the card returns to ready as one charge.
   A verification that could not run is no verdict: the next pass tries a new round, and after
   :data:`MAX_VERIFY_ROUNDS` the run asks the chat instead of charging the card.

**Probes.** A row of ``required-set.json`` for the card's issue may list ``probes`` (a command, or
``{"command", "criterion", "where"}``) and ``criteria`` (text, or ``{"text", "probe"}``). Only
probes whose ``where`` (or ``runs_on``) is ``checkout``, the default, run here; staging probes and
named observations are delivery's. A checkout probe passes when its command exits 0.
"""

from __future__ import annotations

import json
import logging
import shutil
import sqlite3
import uuid
from pathlib import Path
from typing import Any, Optional

from hermes_cli.kanban_epic_snapshot import MANIFEST_NAME, Snapshot, get_snapshot, run_dir, verify_snapshot
from hermes_cli.kanban_run_drop import issue_dropped
from hermes_cli.kanban_run_handoff import (STAMPED, _loads, accept_in_txn, get_handoff, list_handoffs,
                                           reject_in_txn)
from hermes_cli.kanban_run_verify_context import (SealedContainer, VerifyContextError, host_git,
                                                  load_context_config, make_clone)

_log = logging.getLogger(__name__)

VERIFY_KIND = "verify"
VERIFY_KEY_PREFIX = "verify:"
BLOCKED_QUESTION_PREFIX = "verify_blocked:"
# Rounds that ended without a verdict (the context could not run) before the run asks.
MAX_VERIFY_ROUNDS = 3
_OUTSTANDING = ("reserved", "running", "finished", "unknown")
_CHECKS_PREFIX = "checks/"
_COMMANDS_FILE = "checks/commands.json"
_TAIL = 800

# The sealed context; tests substitute a local one.
open_context = SealedContainer


# --------------------------------------------------------------------------
# The run phase
# --------------------------------------------------------------------------

def _verify_rounds(conn: sqlite3.Connection, run_id: str, handoff_id: str) -> list[sqlite3.Row]:
    return conn.execute(
        "SELECT * FROM epic_run_actions WHERE run_id = ? AND kind = ? AND action_key LIKE ? ORDER BY id",
        (run_id, VERIFY_KIND, f"{VERIFY_KEY_PREFIX}{handoff_id}:%"),
    ).fetchall()


def _board_root(conn: sqlite3.Connection) -> Optional[str]:
    for row in conn.execute("PRAGMA database_list").fetchall():
        if row[1] == "main" and row[2]:
            return str(Path(row[2]).resolve().parent)
    return None


def _issue_id(conn: sqlite3.Connection, run_id: str, task_id: str) -> Optional[str]:
    # A repair card (hermes-agent-dkt.21) is judged by the probes of the issue it repairs.
    row = conn.execute("SELECT COALESCE(repair_of, issue_id) AS issue_id FROM epic_run_requirements "
                       "WHERE run_id = ? AND task_id = ? ORDER BY id DESC LIMIT 1", (run_id, task_id)).fetchone()
    return row["issue_id"] if row is not None else None


def verify_phase(ctx) -> None:
    """Reserve a ``verify`` action for each stamped handoff of the run that has none outstanding."""
    from hermes_cli import kanban_run_question_retry as retry
    from hermes_cli.kanban_epic_runs import record_question
    snapshot = get_snapshot(ctx.conn, ctx.run_id)
    for req in list_handoffs(ctx.conn, run_id=ctx.run_id, statuses=(STAMPED,)):
        if issue_dropped(ctx.conn, ctx.run_id, req["task_id"]):
            continue  # out of scope: never verified (hermes-agent-dkt.72)
        handoff_id = req["handoff_id"]
        rounds = _verify_rounds(ctx.conn, ctx.run_id, handoff_id)
        if any(r["status"] in _OUTSTANDING for r in rounds):
            continue
        # An answer to the question below grants a fresh budget of rounds (hermes-agent-dkt.58).
        base = f"{BLOCKED_QUESTION_PREFIX}{handoff_id}"
        retried, after = retry.retries(ctx.conn, ctx.run_id, base)
        counted = retry.since(rounds, after)
        if len(counted) >= MAX_VERIFY_ROUNDS or snapshot is None:
            last = counted[-1]["reason"] if counted else "the run has no frozen snapshot"
            record_question(ctx.conn, ctx.run_id, retry.ask_key(base, retried), (
                f"Verification of card {req['task_id']} (handoff {handoff_id}) could not run "
                f"after {len(counted)} tries: {last}. The card stays in review until it is verified; "
                "answer once the cause is fixed and verification runs again."),
                task_id=str(req["task_id"]), issue_id=_issue_id(ctx.conn, ctx.run_id, req["task_id"]))
            continue
        boundary = _loads(req["boundary"], {})
        ctx.reserve(
            VERIFY_KIND,
            inputs={
                "handoff_id": handoff_id, "task_id": req["task_id"],
                "issue_id": _issue_id(ctx.conn, ctx.run_id, req["task_id"]),
                "candidate_sha": req["candidate_commit"],
                # The attempt's own base once attempts record one; until then the run's base, which
                # every candidate of the run descends from.
                "expected_base": boundary.get("expected_base") or ctx.run["base_sha"],
                "source_git_dir": boundary.get("git_common_dir"),
                "snapshot": str(snapshot.path), "probe_digest": snapshot.digest,
                "image": boundary.get("image"), "board_root": _board_root(ctx.conn),
                "round": len(rounds) + 1,
            },
            expected_head=None,
            key=f"{VERIFY_KEY_PREFIX}{handoff_id}:{len(rounds) + 1}",
        )


# --------------------------------------------------------------------------
# What to run, read from the snapshot
# --------------------------------------------------------------------------

def _probe(raw: Any, criterion: str) -> Optional[dict]:
    if isinstance(raw, str):
        raw = {"command": raw}
    if not isinstance(raw, dict):
        return None
    where = str(raw.get("where") or raw.get("runs_on") or "checkout").strip().lower()
    command = str(raw.get("command") or "").strip()
    if where != "checkout" or not command:
        return None
    return {"criterion": str(raw.get("criterion") or criterion), "command": command}


def checkout_probes(rows: Any, issue_id: Optional[str]) -> list[dict]:
    """The checkout probes of ``issue_id``'s criteria (see the module doc for the shape)."""
    probes: list[dict] = []
    for row in rows if isinstance(rows, list) else []:
        if not isinstance(row, dict) or row.get("issue_id") != issue_id:
            continue
        criteria = row.get("criteria") if isinstance(row.get("criteria"), list) else []
        texts = [str(c.get("text") or c.get("criterion") or "") if isinstance(c, dict) else str(c) for c in criteria]
        for i, criterion in enumerate(criteria):
            if isinstance(criterion, dict) and criterion.get("probe") is not None:
                found = _probe(criterion["probe"], texts[i] or f"criterion {i + 1}")
                probes.extend([found] if found else [])
        for i, raw in enumerate(row.get("probes") if isinstance(row.get("probes"), list) else []):
            found = _probe(raw, (texts[i] if i < len(texts) else "") or f"probe {i + 1}")
            probes.extend([found] if found else [])
    return probes


def _plan(snapshot: Path, issue_id: Optional[str]) -> tuple[list[str], list[str], list[dict]]:
    """``(check commands, frozen check files, checkout probes)``."""
    try:
        manifest = json.loads((snapshot / MANIFEST_NAME).read_text(encoding="utf-8-sig"))
        rows = json.loads((snapshot / "required-set.json").read_text(encoding="utf-8-sig"))
        commands_file = snapshot / _COMMANDS_FILE
        commands = json.loads(commands_file.read_text(encoding="utf-8-sig")).get("commands") if commands_file.is_file() else []
    except (OSError, ValueError, AttributeError) as exc:
        raise VerifyContextError(f"the snapshot cannot be read: {exc}") from exc
    files = sorted(k[len(_CHECKS_PREFIX):] for k in manifest.get("files", {})
                   if k.startswith(_CHECKS_PREFIX) and k != _COMMANDS_FILE)
    return [str(c) for c in commands or [] if str(c).strip()], files, checkout_probes(rows, issue_id)


# --------------------------------------------------------------------------
# The executor side (outside the board lock)
# --------------------------------------------------------------------------

def _fail(verdict: dict, failed: str, reason: str) -> dict:
    return {**verdict, "passed": False, "failed": failed, "reason": reason}


def _changed_frozen_file(clone: Path, snapshot: Path, files: list[str]) -> Optional[str]:
    for rel in files:
        mine = clone / rel
        if not mine.is_file() or mine.read_bytes() != (snapshot / "checks" / rel).read_bytes():
            return rel
    return None


def _run_checks(clone: Path, verdict: dict, run_id: str, commands: list[str], probes: list[dict],
                context) -> dict:
    from agent.verify.handoff import HandoffContract, gate_handoff
    labels = [f"check `{c}`" for c in commands] + [f"probe for '{p['criterion']}' (`{p['command']}`)" for p in probes]
    required = tuple(commands) + tuple(p["command"] for p in probes)
    decision = gate_handoff(clone, HandoffContract(verdict["candidate_sha"], required),
                            session_id=f"epic-run:{run_id}", execute=context.execute)
    phases = decision.required.phases if decision.required is not None else []
    checks, outputs = {}, {}
    for label, phase in zip(labels, phases):
        checks[label] = phase.ok
        outputs[label] = {"exit_code": phase.exit_code, "timed_out": phase.timed_out,
                          "output_tail": phase.output_tail[-_TAIL:]}
    verdict = {**verdict, "checks": checks, "outputs": outputs,
               "probes": [{**p, "passed": checks.get(lbl)} for p, lbl in zip(probes, labels[len(commands):])]}
    if decision.allowed:
        return {**verdict, "passed": True, "failed": None, "reason": "verification passed"}
    failed = next((lbl for lbl, phase in zip(labels, phases) if not phase.ok), None)
    if failed is None:  # the gate's own refusal: unreadable status, tracked changes, wrong HEAD
        return _fail(verdict, "git status", decision.reason.splitlines()[0])
    phase = phases[labels.index(failed)]
    how = "timed out" if phase.timed_out else f"exit {phase.exit_code}"
    return _fail(verdict, failed, f"{failed} failed ({how})")


def _verify(inputs: dict, run_id: str, attempt: int) -> dict:
    candidate, base = str(inputs.get("candidate_sha") or ""), str(inputs.get("expected_base") or "")
    source, snapshot_path = inputs.get("source_git_dir"), inputs.get("snapshot")
    if not (candidate and base and source and snapshot_path and inputs.get("probe_digest")):
        raise VerifyContextError("the verify action is missing its candidate, base, repository or snapshot")
    snapshot = Snapshot(Path(snapshot_path), str(inputs["probe_digest"]))
    if not verify_snapshot(snapshot):
        raise VerifyContextError("the run's snapshot no longer matches its digest")
    commands, frozen, probes = _plan(snapshot.path, inputs.get("issue_id"))
    if not commands and not probes:
        raise VerifyContextError("the snapshot names no check commands and the issue has no checkout probe")
    default_root = run_dir(inputs.get("board_root") or ".", run_id) / "verify"
    config = load_context_config(default_image=inputs.get("image"), default_root=default_root)
    work = config.root / f"{inputs.get('handoff_id')}-{attempt}-{uuid.uuid4().hex[:6]}"
    verdict = {"candidate_sha": candidate, "expected_base": base, "probe_digest": snapshot.digest,
               "image": config.image, "context": "sealed-container", "ancestry": None,
               "changed_paths": [], "checks": {}, "outputs": {}, "probes": []}
    try:
        clone = make_clone(source, work / "clone", (candidate, base))
        ancestry = host_git(clone, "merge-base", "--is-ancestor", base, candidate, check=False)
        if ancestry.returncode not in (0, 1):
            raise VerifyContextError(f"ancestry could not be read: {ancestry.stderr.strip()[-300:]}")
        verdict["ancestry"] = ancestry.returncode == 0
        if not verdict["ancestry"]:
            return _fail(verdict, "ancestry",
                         f"candidate {candidate[:12]} does not descend from its expected base {base[:12]}")
        out = host_git(clone, "diff", "--no-renames", "--name-only", "-z", base, candidate).stdout
        verdict["changed_paths"] = [p for p in out.split("\0") if p]
        changed = _changed_frozen_file(clone, snapshot.path, frozen)
        if changed is not None:
            return _fail(verdict, f"frozen check file {changed}",
                         f"the candidate changed {changed}, a check file frozen from the base")
        with open_context(config, clone, label=str(inputs.get("handoff_id") or "")) as context:
            context.preflight()
            return _run_checks(clone, verdict, run_id, commands, probes, context)
    finally:
        shutil.rmtree(work, ignore_errors=True)


def run_verification(inputs: dict, *, run_id: str, attempt: int = 1) -> tuple[str, dict, Optional[str]]:
    """Verify one stamped handoff: ``(outcome, verdict, reason)``. ``succeeded`` means
    verification ran (the verdict says whether it passed); ``failed`` means it could not run."""
    try:
        verdict = _verify(inputs, run_id, attempt)
    except VerifyContextError as exc:
        return "failed", {"error": str(exc)}, f"verification could not run: {exc}"
    return "succeeded", verdict, None if verdict["passed"] else verdict["reason"]


# --------------------------------------------------------------------------
# Accepting the result (inside the run step)
# --------------------------------------------------------------------------

def _binding_problem(conn: sqlite3.Connection, req: sqlite3.Row, inputs: dict, verdict: dict) -> Optional[str]:
    """Why the verdict does not bind to this handoff and the run's snapshot, or None."""
    snapshot = get_snapshot(conn, req["run_id"])
    if verdict.get("candidate_sha") != req["candidate_commit"] or inputs.get("candidate_sha") != req["candidate_commit"]:
        return "the verdict is for another candidate commit"
    if verdict.get("expected_base") != inputs.get("expected_base"):
        return "the verdict is for another expected base"
    if snapshot is None or verdict.get("probe_digest") != snapshot.digest:
        return "the verdict is for another probe digest"
    return None


def on_verify_accepted(ctx, action: sqlite3.Row) -> None:
    """``on_accept`` for ``verify`` actions: accept or reject the handoff on a bound verdict."""
    from hermes_cli.kanban_epic_runs import action_inputs, action_result
    from hermes_cli.kanban_run_delivery import is_final_check
    if is_final_check(action["kind"], action["action_key"]):
        return  # delivery's final combined check settles no handoff; delivery reads it (hermes-agent-dkt.23)
    inputs, verdict = action_inputs(action), action_result(action)
    req = get_handoff(ctx.conn, str(inputs.get("handoff_id") or ""))
    if req is None or req["status"] != STAMPED:
        ctx.event("verify_ignored", {"handoff_id": inputs.get("handoff_id"),
                                     "reason": "no stamped handoff to settle"}, action_id=action["id"])
        return
    if issue_dropped(ctx.conn, ctx.run_id, req["task_id"]):
        ctx.event("verify_ignored", {"handoff_id": req["handoff_id"], "reason": "its issue was dropped"},
                  action_id=action["id"])
        return
    if action["outcome"] != "succeeded" or not isinstance(verdict.get("passed"), bool):
        ctx.event("verify_could_not_run", {"handoff_id": req["handoff_id"],
                                           "reason": action["reason"] or verdict.get("error")},
                  action_id=action["id"])
        return  # the next phase pass tries another round
    problem = _binding_problem(ctx.conn, req, inputs, verdict)
    if problem is not None:
        ctx.event("verify_unbound", {"handoff_id": req["handoff_id"], "reason": problem}, action_id=action["id"])
        return
    if verdict["passed"]:
        accept_in_txn(ctx.conn, req["handoff_id"], verdict=verdict)
    else:
        reject_in_txn(ctx.conn, req["handoff_id"], str(verdict.get("reason") or "verification failed"),
                      verdict=verdict)


def install() -> None:
    """Register the run phase, the ``verify`` result rule and the answer consumer for
    ``verify_blocked:`` questions (idempotent)."""
    from hermes_cli import kanban_epic_runs as runs
    from hermes_cli.kanban_epic_run_chat import register_answer_consumer
    from hermes_cli.kanban_run_phases import PHASE_ORDER
    from hermes_cli.kanban_run_question_retry import grant_retry
    runs.register_run_phase("run_verify", verify_phase, order=PHASE_ORDER["run_verify"])
    runs.register_action_rules(VERIFY_KIND, on_accept=on_verify_accepted)
    register_answer_consumer(BLOCKED_QUESTION_PREFIX, grant_retry)


__all__ = [
    "BLOCKED_QUESTION_PREFIX",
    "MAX_VERIFY_ROUNDS",
    "VERIFY_KIND",
    "checkout_probes",
    "install",
    "on_verify_accepted",
    "run_verification",
    "verify_phase",
]
