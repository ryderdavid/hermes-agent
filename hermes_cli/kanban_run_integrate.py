"""Integration of accepted run handoffs (beads-epic-runner Decision 8; hermes-agent-dkt.21, task 4.1).

The integration branch moves only after the combined commit passes.

1. **The run phase** (:func:`integrate_phase`) reserves at most one ``integrate`` action per run at
   a time, for the oldest accepted handoff that may integrate now, under the key
   ``integrate:<handoff>:<expected head>:<round>``. The action carries the run's expected head, so
   a result for an older head is rejected as stale. The integration ref is ``terms["integration_ref"]``:
   the run's own branch, created at confirmation (:mod:`hermes_cli.kanban_run_branches`), never the
   fork branch. The action also lists the run's settled integrate actions whose proposal refs may go.
2. **The executor** runs :func:`run_integration` outside the board lock:

   * the settled proposal refs it lists are pruned (keeping the one the head came from);
   * the ref must still hold the expected head, else the run is held for inspection;
   * the ref must not be checked out in any worktree (checked here and again just before the
     swap): ``update-ref`` would move it under that checkout. A refusal holds the run with a
     question and moves nothing;
   * the combined commit is built in a fresh, self-contained clone
     (:func:`~hermes_cli.kanban_run_verify_context.make_clone`), never in the repository: a
     fast-forward to the candidate when it descends from the head, otherwise a merge that keeps
     both commits;
   * the snapshot's check commands and the issue's checkout probes run on it through the
     verification context (3.3: :func:`~hermes_cli.kanban_run_verify._run_checks` in the sealed
     container);
   * only then is the combined commit fetched into the repository under a **proposal ref**
     (``refs/hermes-epic/<run>/proposals/<action id>``), and the integration ref advanced by
     compare-and-swap: ``git update-ref <ref> <new> <expected old>``.

3. **Accepting the result** (:func:`on_integrate_accepted`), in the run step's transaction:

   * integrated: the run's ``expected_head`` becomes the new SHA, the card becomes done with its
     ``integrated_sha`` (:func:`~hermes_cli.kanban_run_handoff.integrate_in_txn`), and every hook
     registered with :func:`register_integrated_hook` runs (bead 4.2 releases dependants and
     closes the Beads issue there);
   * a conflict or a failing combined check: the ref did not move, and one **repair card** is
     created per signature (the conflicting commits and the expected head). A repeated conflict
     finds the same card. The repair card is a run card: a requirement row
     ``<issue>#repair-<signature>`` whose ``repair_of`` names the issue, so it works under that
     issue's Beads claim and probes. While it is open the original handoff waits; when the
     repair's own handoff integrates, the original (and any earlier repair of the issue) is
     integrated with it;
   * the ref held another SHA, or is checked out in a worktree: a question, and no further
     integration until it is answered. A checked-out refusal is retried as a new round then. Another
     SHA settles that handoff and head until the answer is consumed (:func:`consume_held`): ``accept``
     makes it the run's head, so integration continues from it; any other answer retries on the
     expected head (the owner reset the branch);
   * the integration could not run: the next pass tries a new round, and after
     :data:`MAX_INTEGRATE_ROUNDS` the run asks. An answer grants a fresh budget of rounds
     (:mod:`hermes_cli.kanban_run_question_retry`, hermes-agent-dkt.58).

**Recovery by SHA** (:func:`observe_integration`). An integrate interrupted by a crash is held as
unknown, never run again, and settled by reading the repository: the ref at the proposal ref's
SHA is success, recorded without a second merge; the ref at the old SHA means not applied, so a new
round retries; any other SHA is held for inspection with a question.
"""

from __future__ import annotations

import hashlib
import logging
import re
import shutil
import sqlite3
import subprocess
import uuid
from pathlib import Path
from typing import Callable, Optional

from hermes_cli import kanban_run_branches as branches
from hermes_cli.kanban_epic_snapshot import Snapshot, get_snapshot, run_dir, verify_snapshot
from hermes_cli.kanban_run_drop import issue_dropped
from hermes_cli.kanban_run_handoff import ACCEPTED, _loads, get_handoff, integrate_in_txn, list_handoffs
from hermes_cli.kanban_run_verify import _board_root, _changed_frozen_file, _plan, _run_checks
from hermes_cli.kanban_run_verify_context import (_SAFE_GIT_CONFIG, SealedContainer, VerifyContextError, _git_env,
                                                  host_git, load_context_config, make_clone)

_log = logging.getLogger(__name__)

INTEGRATE_KIND = "integrate"
INTEGRATE_KEY_PREFIX = "integrate:"
# Rounds for one handoff and head that ended without a result (could not run, or observed not
# applied after a crash) before the run asks.
MAX_INTEGRATE_ROUNDS = 3
PROPOSAL_REF_PREFIX = "refs/hermes-epic/"
REPAIR_MARK = "#repair-"
INTEGRATED_EVENT = "run_integrated"
REPAIR_EVENT = "integration_repair"
HELD_QUESTION_PREFIX = "integration_held:"
BLOCKED_QUESTION_PREFIX = "integrate_blocked:"
# An answer to a foreign-head hold that makes the branch's SHA the run's head.
_ACCEPT = re.compile(r"^\s*(accept|adopt|use|keep)\b", re.IGNORECASE)
INTEGRATE_TRAILER = "Hermes-Epic-Integrate"

# Result statuses.
INTEGRATED = "integrated"
CONFLICT = "conflict"
CHECKS_FAILED = "checks_failed"
FOREIGN_HEAD = "foreign_head"
BRANCH_CHECKED_OUT = "branch_checked_out"
# A result with one of these settles its handoff and head: the phase does not try that pair again.
_FINAL_STATUSES = (INTEGRATED, CONFLICT, CHECKS_FAILED, FOREIGN_HEAD)

_OUTSTANDING = ("reserved", "running", "finished", "unknown")
_CLOSED_CARD = ("done", "archived")
_GIT_TIMEOUT = 600
_COMBINED_REF = "refs/heads/hermes-combined"

# The sealed context; tests substitute a local one.
open_context = SealedContainer

IntegratedHook = Callable[[object, sqlite3.Row, str], None]
_INTEGRATED_HOOKS: dict[str, IntegratedHook] = {}


def register_integrated_hook(name: str, hook: IntegratedHook) -> None:
    """Add (or replace) a hook run for each handoff that becomes integrated: ``hook(ctx, handoff,
    integrated_sha)``, inside the run step's transaction, after the card is done. Bead 4.2 releases
    dependants and reserves the Beads ``close`` here. A hook must only read and write the board."""
    _INTEGRATED_HOOKS[name] = hook


def unregister_integrated_hook(name: str) -> None:
    _INTEGRATED_HOOKS.pop(name, None)


def proposal_ref(run_id: str, action_id: int) -> str:
    return f"{PROPOSAL_REF_PREFIX}{run_id}/proposals/{int(action_id)}"


def repair_signature(kind: str, candidate: str, head: str) -> str:
    """The key of a repair card: the failure kind, the conflicting commits and the expected head."""
    return hashlib.sha256(f"{kind}\0{candidate}\0{head}".encode()).hexdigest()[:12]


def _terms(run: sqlite3.Row) -> dict:
    terms = _loads(run["terms"], {})
    return terms if isinstance(terms, dict) else {}


def integration_ref(run: sqlite3.Row) -> Optional[str]:
    """The run's own integration branch, as a full ref name. Never the fork branch: a run whose
    terms name none is asked about, not integrated onto the branch a person may have checked out."""
    ref = str(_terms(run).get("integration_ref") or "").strip()
    return ref or None


def _repo_path(run: sqlite3.Row) -> Optional[str]:
    repo = _terms(run).get("repo")
    return (repo.get("path") if isinstance(repo, dict) else None) or run["repo"]


# --------------------------------------------------------------------------
# Board reads
# --------------------------------------------------------------------------

def _member(conn: sqlite3.Connection, run_id: str, task_id: str) -> Optional[sqlite3.Row]:
    return conn.execute(
        "SELECT id, issue_id, repair_of, scope, COALESCE(repair_of, issue_id) AS root_issue "
        "FROM epic_run_requirements WHERE run_id = ? AND task_id = ? ORDER BY id DESC LIMIT 1",
        (run_id, task_id),
    ).fetchone()


def open_repair(conn: sqlite3.Connection, run_id: str, root_issue: str, after_id: int = 0) -> Optional[sqlite3.Row]:
    """An open repair card of ``root_issue`` made after requirement row ``after_id``."""
    return conn.execute(
        "SELECT r.issue_id AS issue_id, r.task_id AS task_id, t.status AS status "
        "FROM epic_run_requirements r JOIN tasks t ON t.id = r.task_id "
        f"WHERE r.run_id = ? AND r.repair_of = ? AND r.id > ? AND t.status NOT IN ({','.join('?' * len(_CLOSED_CARD))}) "
        "ORDER BY r.id LIMIT 1", (run_id, root_issue, int(after_id), *_CLOSED_CARD),
    ).fetchone()


def repair_cards(conn: sqlite3.Connection, run_id: str) -> list[sqlite3.Row]:
    """Every repair card row of the run, oldest first."""
    return conn.execute(
        "SELECT * FROM epic_run_requirements WHERE run_id = ? AND repair_of IS NOT NULL ORDER BY id", (run_id,),
    ).fetchall()


def _rounds(conn: sqlite3.Connection, run_id: str, handoff_id: str, head: str) -> list[sqlite3.Row]:
    return conn.execute(
        "SELECT * FROM epic_run_actions WHERE run_id = ? AND kind = ? AND action_key LIKE ? ORDER BY id",
        (run_id, INTEGRATE_KIND, f"{INTEGRATE_KEY_PREFIX}{handoff_id}:{head}:%"),
    ).fetchall()


def _result(action: sqlite3.Row) -> dict:
    """The action's result, with a settling observation's reading on top."""
    from hermes_cli.kanban_epic_runs import action_result
    result = action_result(action)
    if isinstance(result.get("observation"), dict):
        result = {**result, **result["observation"]}
    return result


def _final(action: sqlite3.Row) -> bool:
    return (action["status"] == "accepted" and action["outcome"] == "succeeded"
            and _result(action).get("status") in _FINAL_STATUSES)


def _settles(conn: sqlite3.Connection, run_id: str, action: sqlite3.Row) -> bool:
    """A final result settles its handoff and head; a foreign head only until its hold question is
    consumed: the answer said how to go on (hermes-agent-dkt.58)."""
    if not _final(action):
        return False
    if _result(action).get("status") != FOREIGN_HEAD:
        return True
    return conn.execute("SELECT 1 FROM epic_run_questions WHERE run_id = ? AND question_key = ? AND status = 'consumed'",
                        (run_id, f"{HELD_QUESTION_PREFIX}{action['id']}")).fetchone() is None


def _prunable(conn: sqlite3.Connection, run: sqlite3.Row) -> list[int]:
    """Integrate actions whose outcome is settled and recorded (accepted on the board), except the
    one the run's head came from: their proposal refs may be pruned."""
    settled = []
    for action in conn.execute("SELECT * FROM epic_run_actions WHERE run_id = ? AND kind = ? AND status = 'accepted' "
                               "ORDER BY id", (run["id"], INTEGRATE_KIND)).fetchall():
        if _result(action).get("new_sha") and _result(action).get("new_sha") == run["expected_head"]:
            continue  # the accepted one: kept until the run ends
        settled.append(int(action["id"]))
    return settled


def _held(conn: sqlite3.Connection, run_id: str) -> bool:
    return conn.execute(
        "SELECT 1 FROM epic_run_questions WHERE run_id = ? AND question_key LIKE ? AND status = 'pending' LIMIT 1",
        (run_id, f"{HELD_QUESTION_PREFIX}%"),
    ).fetchone() is not None


# --------------------------------------------------------------------------
# The run phase
# --------------------------------------------------------------------------

def integrate_phase(ctx) -> None:
    """Reserve one ``integrate`` for the oldest accepted handoff that may integrate now."""
    from hermes_cli import kanban_run_question_retry as retry
    from hermes_cli.kanban_epic_runs import record_question
    conn, run_id = ctx.conn, ctx.run_id
    if conn.execute(
        f"SELECT 1 FROM epic_run_actions WHERE run_id = ? AND kind = ? AND status IN ({','.join('?' * len(_OUTSTANDING))}) "
        "LIMIT 1", (run_id, INTEGRATE_KIND, *_OUTSTANDING),
    ).fetchone() or _held(conn, run_id):
        return
    head, ref = ctx.run["expected_head"], integration_ref(ctx.run)
    snapshot = get_snapshot(conn, run_id)
    for req in list_handoffs(conn, run_id=run_id, statuses=(ACCEPTED,)):
        member = _member(conn, run_id, req["task_id"])
        if member is None or open_repair(conn, run_id, member["root_issue"], member["id"]) is not None:
            continue
        if issue_dropped(conn, run_id, req["task_id"]):
            continue  # out of scope: never integrated (hermes-agent-dkt.72)
        handoff_id = req["handoff_id"]
        rounds = _rounds(conn, run_id, handoff_id, head or "")
        if any(_settles(conn, run_id, r) for r in rounds):
            continue  # this candidate already failed on this head: it waits for a repair or a new head
        # An answer to the question below grants a fresh budget of rounds (hermes-agent-dkt.58).
        base = f"{BLOCKED_QUESTION_PREFIX}{handoff_id}:{head}"
        retried, after = retry.retries(conn, run_id, base)
        counted = retry.since(rounds, after)
        problem = None
        if not head or not ref:
            problem = "the run's terms name no integration branch" if head else "the run has no expected head"
        elif snapshot is None:
            problem = "the run has no frozen snapshot"
        elif len(counted) >= MAX_INTEGRATE_ROUNDS:
            problem = counted[-1]["reason"] or "the integration could not run"
        if problem is not None:
            record_question(conn, run_id, retry.ask_key(base, retried), (
                f"Integration of card {req['task_id']} (handoff {handoff_id}) could not run after "
                f"{len(counted)} tries: {problem}. The card stays in review and the branch has not moved; "
                "answer once the cause is fixed and the run tries again."))
            continue
        boundary = _loads(req["boundary"], {})
        ctx.reserve(
            INTEGRATE_KIND,
            inputs={
                "handoff_id": handoff_id, "task_id": req["task_id"], "issue_id": member["root_issue"],
                "candidate_sha": req["candidate_commit"], "old_sha": head, "ref": ref,
                "repo": _repo_path(ctx.run), "git_dir": boundary.get("git_common_dir"),
                "snapshot": str(snapshot.path), "probe_digest": snapshot.digest,
                "image": boundary.get("image"), "board_root": _board_root(conn), "round": len(rounds) + 1,
                "prune_proposals": _prunable(conn, ctx.run),
            },
            key=f"{INTEGRATE_KEY_PREFIX}{handoff_id}:{head}:{len(rounds) + 1}",
        )
        return  # one at a time: the next one integrates onto the new head


# --------------------------------------------------------------------------
# The executor side (outside the board lock)
# --------------------------------------------------------------------------

def _repo_git(git_dir: str, *args: str, check: bool = True) -> subprocess.CompletedProcess:
    """Git against the repository itself: no hooks (``update-ref`` and ``fetch`` run the
    reference-transaction hook), no auto gc, no user or system config."""
    cmd = ["git", *_SAFE_GIT_CONFIG, "-c", "gc.auto=0", "-c", "maintenance.auto=false",
           f"--git-dir={git_dir}", *args]
    try:
        result = subprocess.run(cmd, cwd=git_dir, env=_git_env(Path(git_dir)), capture_output=True, text=True,
                                errors="replace", timeout=_GIT_TIMEOUT, stdin=subprocess.DEVNULL, check=False)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise VerifyContextError(f"git {' '.join(args[:1])} could not run in the repository: {exc}") from exc
    if check and result.returncode != 0:
        raise VerifyContextError(f"git {' '.join(args[:1])} failed in the repository: "
                                 f"{(result.stderr or result.stdout).strip()[-300:]}")
    return result


def _git_dir(inputs: dict) -> str:
    if inputs.get("git_dir") and Path(str(inputs["git_dir"])).is_dir():
        return str(inputs["git_dir"])
    repo = str(inputs.get("repo") or "")
    if not repo or not Path(repo).is_dir():
        raise VerifyContextError("the integrate action names no repository")
    try:
        found = subprocess.run(["git", "-C", repo, "rev-parse", "--path-format=absolute", "--git-common-dir"],
                               env=_git_env(Path(repo)), capture_output=True, text=True, timeout=60,
                               stdin=subprocess.DEVNULL, check=False)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise VerifyContextError(f"the repository cannot be read: {exc}") from exc
    if found.returncode != 0:
        raise VerifyContextError(f"{repo} is not a Git repository")
    return found.stdout.strip()


def read_ref(git_dir: str, ref: str) -> Optional[str]:
    """The commit ``ref`` holds, or None when it does not exist."""
    found = _repo_git(git_dir, "rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}", check=False)
    if found.returncode == 0:
        return found.stdout.strip()
    if found.returncode == 1 and not found.stderr.strip():
        return None
    raise VerifyContextError(f"{ref} cannot be read: {(found.stderr or found.stdout).strip()[-300:]}")


def _combine(clone: Path, old: str, candidate: str, message: str) -> tuple[str, list[str]]:
    """``(combined SHA, conflicting paths)`` built in the clone, which is at ``old``."""
    ff = host_git(clone, "merge-base", "--is-ancestor", old, candidate, check=False)
    if ff.returncode == 0:
        host_git(clone, "checkout", "-q", "--detach", candidate)
        return candidate, []
    if ff.returncode != 1:
        raise VerifyContextError(f"ancestry could not be read: {ff.stderr.strip()[-300:]}")
    from hermes_cli.kanban_run_worker import _RUNNER_EMAIL, _RUNNER_NAME
    merged = host_git(clone, "-c", f"user.name={_RUNNER_NAME}", "-c", f"user.email={_RUNNER_EMAIL}",
                      "merge", "--no-ff", "--no-edit", "-m", message, candidate, check=False)
    if merged.returncode != 0:
        unmerged = host_git(clone, "diff", "--name-only", "--diff-filter=U", "-z", check=False).stdout
        conflicts = sorted(p for p in unmerged.split("\0") if p)
        if conflicts:
            return "", conflicts
        raise VerifyContextError(f"git merge failed: {(merged.stderr or merged.stdout).strip()[-300:]}")
    return host_git(clone, "rev-parse", "HEAD").stdout.strip(), []


def _integrate(inputs: dict, run_id: str, action_id: int, attempt: int) -> dict:
    candidate, old = str(inputs.get("candidate_sha") or ""), str(inputs.get("old_sha") or "")
    ref, snapshot_path = str(inputs.get("ref") or ""), inputs.get("snapshot")
    if not (candidate and old and ref and snapshot_path and inputs.get("probe_digest")):
        raise VerifyContextError("the integrate action is missing its candidate, head, ref or snapshot")
    git_dir = _git_dir(inputs)
    result = {"candidate_sha": candidate, "old_sha": old, "ref": ref, "new_sha": None,
              "probe_digest": str(inputs["probe_digest"]), "conflict_paths": [], "checks": {}}
    result["pruned"] = _prune(git_dir, run_id, inputs.get("prune_proposals"), action_id)
    actual = read_ref(git_dir, ref)
    if actual != old:
        return {**result, "status": FOREIGN_HEAD, "actual": actual,
                "reason": f"{ref} holds {actual or 'nothing'}, not the expected head {old}"}
    refusal = branches.checked_out_reason(git_dir, ref, what="integration branch")
    if refusal is not None:
        return {**result, "status": BRANCH_CHECKED_OUT, "reason": refusal}
    snapshot = Snapshot(Path(snapshot_path), str(inputs["probe_digest"]))
    if not verify_snapshot(snapshot):
        raise VerifyContextError("the run's snapshot no longer matches its digest")
    commands, frozen, probes = _plan(snapshot.path, inputs.get("issue_id"))
    if not commands and not probes:
        raise VerifyContextError("the snapshot names no check commands and the issue has no checkout probe")
    default_root = run_dir(inputs.get("board_root") or ".", run_id) / "integrate"
    config = load_context_config(default_image=inputs.get("image"), default_root=default_root)
    work = config.root / f"{inputs.get('handoff_id')}-{action_id}-{attempt}-{uuid.uuid4().hex[:6]}"
    message = (f"Integrate {inputs.get('task_id')} (run handoff {inputs.get('handoff_id')})\n\n"
               f"{INTEGRATE_TRAILER}: {run_id}/{action_id}")
    try:
        clone = make_clone(git_dir, work / "clone", (old, candidate))
        combined, conflicts = _combine(clone, old, candidate, message)
        if conflicts:
            return {**result, "status": CONFLICT, "conflict_paths": conflicts,
                    "reason": f"merging {candidate[:12]} onto {old[:12]} conflicts in {', '.join(conflicts[:10])}"}
        result["combined_sha"] = combined
        changed = _changed_frozen_file(clone, snapshot.path, frozen)
        if changed is not None:
            return {**result, "status": CHECKS_FAILED, "failed": f"frozen check file {changed}",
                    "reason": f"the combined commit changed {changed}, a check file frozen from the base"}
        with open_context(config, clone, label=f"integrate-{inputs.get('handoff_id')}") as context:
            context.preflight()
            verdict = _run_checks(clone, {"candidate_sha": combined}, run_id, commands, probes, context)
        result.update(checks=verdict["checks"], outputs=verdict["outputs"], probes=verdict["probes"])
        if not verdict["passed"]:
            return {**result, "status": CHECKS_FAILED, "failed": verdict["failed"],
                    "reason": f"combined {verdict['reason']}"}
        # Durable before the swap: recovery reads the proposal to tell our move from anyone else's.
        proposal = proposal_ref(run_id, action_id)
        host_git(clone, "update-ref", _COMBINED_REF, combined)
        _repo_git(git_dir, "fetch", "-q", "--no-tags", "--no-write-fetch-head", str(clone),
                  f"+{_COMBINED_REF}:{proposal}")
        refusal = branches.checked_out_reason(git_dir, ref, what="integration branch")
        if refusal is not None:  # checked out while the combined commit was built and checked
            return {**result, "status": BRANCH_CHECKED_OUT, "reason": refusal}
        swap = _repo_git(git_dir, "update-ref", "-m", f"hermes epic run {run_id}: integrate {inputs.get('handoff_id')}",
                         ref, combined, old, check=False)
        if swap.returncode != 0:
            actual = read_ref(git_dir, ref)
            if actual != combined:
                return {**result, "status": FOREIGN_HEAD, "actual": actual,
                        "reason": f"{ref} moved to {actual or 'nothing'} during the integration; it was not advanced"}
        return {**result, "status": INTEGRATED, "new_sha": combined, "reason": "integrated"}
    finally:
        shutil.rmtree(work, ignore_errors=True)


def _prune(git_dir: str, run_id: str, settled, action_id: int) -> list[str]:
    """Prune the listed settled proposal refs (never this action's). Cleanup never stops the
    integration: a failure is logged and the refs wait for the next round or the run's end."""
    if not settled:
        return []
    try:
        return branches.prune_proposal_refs(git_dir, run_id, settled, keep=(action_id,))
    except VerifyContextError as exc:
        _log.warning("epic run %s: proposal refs not pruned: %s", run_id, exc)
        return []


def run_integration(inputs: dict, *, run_id: str, action_id: int, attempt: int = 1) -> tuple[str, dict, Optional[str]]:
    """Integrate one accepted handoff: ``(outcome, result, reason)``. ``succeeded`` means the
    integration ran to a result (``result["status"]`` says which); ``failed`` means it could not
    run, and the ref did not move."""
    try:
        result = _integrate(inputs, run_id, int(action_id), attempt)
    except VerifyContextError as exc:
        return "failed", {"error": str(exc)}, f"integration could not run: {exc}"
    return "succeeded", result, None if result["status"] == INTEGRATED else result["reason"]


def observe_integration(inputs: dict, *, run_id: str, action_id: int) -> tuple[str, dict, Optional[str]]:
    """Settle an interrupted integrate by reading the ref: ``(verdict, result, reason)``."""
    old, ref = str(inputs.get("old_sha") or ""), str(inputs.get("ref") or "")
    try:
        git_dir = _git_dir(inputs)
        actual = read_ref(git_dir, ref)
        proposed = read_ref(git_dir, proposal_ref(run_id, action_id))
    except VerifyContextError as exc:
        return "pending", {}, f"could not read the integration ref: {exc}"
    base = {"old_sha": old, "ref": ref, "actual": actual, "proposed": proposed, "recovered": True}
    if proposed and actual == proposed:
        return "succeeded", {**base, "status": INTEGRATED, "new_sha": proposed}, (
            f"{ref} holds the proposed {proposed[:12]}: integrated before the restart")
    if actual == old:
        return "failed", {**base, "not_applied": True}, f"{ref} still holds the old {old[:12]}: not applied"
    return "succeeded", {**base, "status": FOREIGN_HEAD}, (
        f"{ref} holds {actual or 'nothing'}, neither the old {old[:12]} nor the proposed SHA")


# --------------------------------------------------------------------------
# Accepting the result (inside the run step)
# --------------------------------------------------------------------------

def on_integrate_accepted(ctx, action: sqlite3.Row) -> None:
    """``on_accept`` for ``integrate`` actions (see the module doc)."""
    from hermes_cli.kanban_epic_runs import action_inputs, record_question
    inputs, result = action_inputs(action), _result(action)
    status = result.get("status") if action["outcome"] == "succeeded" else None
    if status == INTEGRATED and result.get("new_sha"):
        _record_integration(ctx, action, inputs, result)
    elif status in (CONFLICT, CHECKS_FAILED):
        _repair(ctx, action, inputs, result, status)
    elif status == BRANCH_CHECKED_OUT:
        record_question(ctx.conn, ctx.run_id, f"{HELD_QUESTION_PREFIX}{action['id']}", (
            f"{result.get('reason')} Nothing more is integrated until you answer this question; then the "
            f"run tries again. Card {inputs.get('task_id')} stays in review."))
        ctx.event("integration_refused", {"handoff_id": inputs.get("handoff_id"), "ref": inputs.get("ref"),
                                          "reason": result.get("reason")}, action_id=action["id"])
    elif status == FOREIGN_HEAD:
        record_question(ctx.conn, ctx.run_id, f"{HELD_QUESTION_PREFIX}{action['id']}", (
            f"The integration branch {inputs.get('ref')} holds {result.get('actual') or 'nothing'}, not the "
            f"run's expected head {inputs.get('old_sha')}, so nothing more is integrated until you say how "
            f"to treat it. Card {inputs.get('task_id')} stays in review. Answer accept to continue from "
            f"{result.get('actual') or 'what it holds'}, or reset the branch to {inputs.get('old_sha')} and "
            "answer retry."))
        ctx.event("integration_held", {"handoff_id": inputs.get("handoff_id"), "ref": inputs.get("ref"),
                                       "expected": inputs.get("old_sha"), "actual": result.get("actual")},
                  action_id=action["id"])
    else:
        ctx.event("integrate_could_not_run", {"handoff_id": inputs.get("handoff_id"),
                                              "reason": action["reason"] or result.get("error")},
                  action_id=action["id"])  # the next phase pass tries another round


def _record_integration(ctx, action: sqlite3.Row, inputs: dict, result: dict) -> None:
    from hermes_cli.kanban_epic_runs import get_run
    conn, new = ctx.conn, str(result["new_sha"])
    # The ref really moved: the run's head follows it whatever happened to the card.
    conn.execute("UPDATE epic_runs SET expected_head = ?, updated_at = ? WHERE id = ?", (new, ctx.now, ctx.run_id))
    ctx.event("head_moved", {"expected_head": new, "from": inputs.get("old_sha")}, action_id=action["id"])
    ctx.run = get_run(conn, ctx.run_id)
    ctx.event(INTEGRATED_EVENT, {"handoff_id": inputs.get("handoff_id"), "task_id": inputs.get("task_id"),
                                 "candidate_sha": inputs.get("candidate_sha"), "integrated_sha": new,
                                 "ref": inputs.get("ref"), "recovered": bool(result.get("recovered"))},
              action_id=action["id"])
    req = get_handoff(conn, str(inputs.get("handoff_id") or ""))
    if req is None:
        return
    targets = [req]
    member = _member(conn, ctx.run_id, req["task_id"])
    if member is not None and member["repair_of"]:
        # A repair carries the change it repaired: the issue's other accepted handoffs integrate with it.
        for other in list_handoffs(conn, run_id=ctx.run_id, statuses=(ACCEPTED,)):
            row = _member(conn, ctx.run_id, other["task_id"])
            if other["handoff_id"] != req["handoff_id"] and row is not None and row["root_issue"] == member["root_issue"]:
                targets.append(other)
    for target in targets:
        if not integrate_in_txn(conn, target["handoff_id"], integrated_sha=new):
            ctx.event("integrated_card_not_moved", {"handoff_id": target["handoff_id"], "task_id": target["task_id"],
                                                    "status": target["status"]}, action_id=action["id"])
            continue
        done = get_handoff(conn, target["handoff_id"])
        for hook in list(_INTEGRATED_HOOKS.values()):
            hook(ctx, done, new)


def _repair_body(inputs: dict, result: dict, status: str, root: str) -> str:
    candidate, head = inputs.get("candidate_sha"), inputs.get("old_sha")
    if status == CONFLICT:
        what = "Merging it onto the integration head conflicts in:\n" + "\n".join(
            f"- {p}" for p in result.get("conflict_paths") or [])
    else:
        failed = result.get("failed") or "a check"
        tail = ((result.get("outputs") or {}).get(failed) or {}).get("output_tail") or ""
        what = f"The combined commit fails {failed}." + (f"\n\nOutput:\n```\n{tail}\n```" if tail else "")
    return (f"Repair the integration of issue {root}: card {inputs.get('task_id')}'s accepted change "
            f"(commit {candidate}, run handoff {inputs.get('handoff_id')}) does not integrate onto the "
            f"integration head {head}.\n\n{what}\n\nYour checkout starts at the integration head. Bring that "
            f"commit's change onto it (for example `git merge --no-commit --no-ff {candidate}`), resolve it so "
            f"the checks and the issue's criteria pass, and end with the run handoff. When this card "
            f"integrates, card {inputs.get('task_id')} integrates with it.")


def _repair(ctx, action: sqlite3.Row, inputs: dict, result: dict, status: str) -> None:
    from hermes_cli import kanban_db as kb
    from hermes_cli.kanban_run_cards import create_run_card
    conn = ctx.conn
    member = _member(conn, ctx.run_id, str(inputs.get("task_id") or ""))
    root = member["root_issue"] if member is not None else str(inputs.get("issue_id") or "")
    signature = repair_signature(status, str(inputs.get("candidate_sha")), str(inputs.get("old_sha")))
    issue_id = f"{root}{REPAIR_MARK}{signature}"
    existing = conn.execute("SELECT task_id FROM epic_run_requirements WHERE run_id = ? AND issue_id = ?",
                            (ctx.run_id, issue_id)).fetchone()
    created, task_id = False, existing["task_id"] if existing is not None else None
    if not task_id:
        conn.execute(
            "INSERT OR IGNORE INTO epic_run_requirements (run_id, issue_id, title, repair_of, scope, "
            "created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
            (ctx.run_id, issue_id, f"Repair integration of {root}", root,
             member["scope"] if member is not None else None, ctx.now, ctx.now))
        original = kb.get_task(conn, str(inputs.get("task_id") or ""))
        try:
            task_id = create_run_card(
                conn, run_id=ctx.run_id, issue_id=issue_id, title=f"Repair integration of {root} ({status})",
                body=_repair_body(inputs, result, status, root),
                assignee=original.assignee if original is not None else None,
                workspace_kind="worktree", workspace_path=original.workspace_path if original is not None else None)
            created = True
        except ValueError as exc:  # the run ended: record the failure, make no card
            ctx.event(REPAIR_EVENT, {"handoff_id": inputs.get("handoff_id"), "status": status,
                                     "repair_issue_id": issue_id, "error": str(exc)}, action_id=action["id"])
            return
    ctx.event(REPAIR_EVENT, {
        "handoff_id": inputs.get("handoff_id"), "task_id": inputs.get("task_id"), "status": status,
        "candidate_sha": inputs.get("candidate_sha"), "expected_head": inputs.get("old_sha"),
        "repair_issue_id": issue_id, "repair_task_id": task_id, "created": created,
        "conflict_paths": result.get("conflict_paths") or [], "failed": result.get("failed"),
    }, action_id=action["id"])


# --------------------------------------------------------------------------
# Answers (hermes-agent-dkt.58)
# --------------------------------------------------------------------------

def consume_held(ctx, question: sqlite3.Row) -> None:
    """Answer consumer for ``integration_held:`` questions. The hold lifts once the question is no
    longer pending, so a checked-out refusal is simply tried again. For a foreign head, ``accept``
    makes the branch's SHA the run's head (a move readiness does not trust: it asks Git whether earlier
    integrations survived it); any other answer retries on the expected head."""
    from hermes_cli.kanban_epic_runs import action_inputs, get_run, record_message
    action = ctx.conn.execute("SELECT * FROM epic_run_actions WHERE run_id = ? AND id = ?", (
        ctx.run_id, int(str(question["question_key"])[len(HELD_QUESTION_PREFIX):]))).fetchone()
    if action is None:
        return
    inputs, result = action_inputs(action), _result(action)
    actual, old = result.get("actual"), inputs.get("old_sha")
    adopt = (result.get("status") == FOREIGN_HEAD and actual and _ACCEPT.match(question["answer"] or "")
             and get_run(ctx.conn, ctx.run_id)["expected_head"] == old)
    if adopt:
        ctx.conn.execute("UPDATE epic_runs SET expected_head = ?, updated_at = ? WHERE id = ?",
                         (actual, ctx.now, ctx.run_id))
        ctx.event("head_moved", {"expected_head": actual, "from": old, "contains_from": False,
                                 "question_id": int(question["id"])}, action_id=action["id"])
        ctx.run = get_run(ctx.conn, ctx.run_id)
        body = f"Run {ctx.run_id}: integration continues from {actual}, the SHA the branch holds."
    else:
        body = f"Run {ctx.run_id}: integration of card {inputs.get('task_id')} is tried again."
    ctx.event("integration_hold_answered", {"question_id": int(question["id"]), "adopted": bool(adopt),
                                            "handoff_id": inputs.get("handoff_id")}, action_id=action["id"])
    record_message(ctx.conn, ctx.run_id, f"integration_held_answer:{question['id']}", body, kind="notice")


def install() -> None:
    """Register the run phase, the ``integrate`` result rule and the answer consumers for its
    questions (idempotent)."""
    from hermes_cli import kanban_epic_runs as runs
    from hermes_cli.kanban_epic_run_chat import register_answer_consumer
    from hermes_cli.kanban_run_phases import PHASE_ORDER
    from hermes_cli.kanban_run_question_retry import grant_retry
    runs.register_run_phase("run_integrate", integrate_phase, order=PHASE_ORDER["run_integrate"])
    runs.register_action_rules(INTEGRATE_KIND, on_accept=on_integrate_accepted)
    register_answer_consumer(HELD_QUESTION_PREFIX, consume_held)
    register_answer_consumer(BLOCKED_QUESTION_PREFIX, grant_retry)


__all__ = [
    "BLOCKED_QUESTION_PREFIX",
    "BRANCH_CHECKED_OUT",
    "CHECKS_FAILED",
    "CONFLICT",
    "FOREIGN_HEAD",
    "INTEGRATED",
    "INTEGRATE_KIND",
    "MAX_INTEGRATE_ROUNDS",
    "consume_held",
    "install",
    "integrate_phase",
    "integration_ref",
    "observe_integration",
    "on_integrate_accepted",
    "open_repair",
    "proposal_ref",
    "read_ref",
    "register_integrated_hook",
    "repair_cards",
    "repair_signature",
    "run_integration",
    "unregister_integrated_hook",
]
