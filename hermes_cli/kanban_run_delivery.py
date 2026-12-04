"""Delivery: publication authorised by checkout evidence, delivery confirmed on staging
(beads-epic-runner Decision 9; hermes-agent-dkt.23, task 4.2a).

Permission to publish and deploy is separate from proof of delivery. The ``run_delivery`` run phase
(:func:`delivery_phase`) is the run-level state machine. Every step is keyed to the run's integrated
SHA (its ``expected_head``), so a moved head makes every earlier step stale.

1. **Ready to publish** (:func:`publish_blockers` is empty) once:

   * every required issue (the confirmed set, not repair rows and not dropped) is integrated, and
     no card, handoff, commit, verification or integration of the run is outstanding;
   * no handoff of the run has unsettled discoveries
     (:func:`~hermes_cli.kanban_run_discoveries.unsettled_discoveries`). A filed follow-up or an
     asked obligation is settled: follow-ups never block;
   * no required issue is parked (:mod:`hermes_cli.kanban_run_incomplete`): a parked issue stays in
     the required set, blocks publication and is never counted as dropped;
   * no question blocks a required issue (one naming the issue, an integration hold, or a
     requirement closed elsewhere);
   * every checkout criterion has accepted evidence on the integrated SHA: the issue's own
     ``integrate`` action passed the checks and its checkout probes on exactly that SHA with the
     snapshot's probe digest. When any issue's evidence is on an older SHA (a sibling integrated
     after it) or missing, a **final combined check** runs first: a ``verify`` action under the key
     ``verify:final:<sha>:<round>`` that runs the check commands and every required issue's
     checkout probes on the integrated SHA (:func:`run_final_check`). Only a passing one authorises.

2. **Publish**: one ``publish`` action, key ``publish:<sha>:<round>``, pushing the run's integration
   ref (:func:`delivery_ref`) to the fork as a PR branch and opening or updating the PR into the
   fork branch. A fork without pull requests (not GitHub) publishes the branch alone, and says so.
3. **Deploy**, with a grant: once publication is accepted, one ``deploy`` of that SHA to the staging
   target (the executor passes the action's operation ID), then one ``smoke`` running the target's
   own checks and the staging probes against it; every probe must pass on that SHA. A run holds its staging target from its first deploy until the run ends
   (delivered or abandoned), so through every owner observation; another run waits.
4. **Named observations**: after the smoke passes (or after publication without a grant), each
   criterion whose probe is an ``observation`` becomes one durable question for the owner, keyed
   ``observation:<sha>:<criterion>``. An affirmative answer confirms it for that SHA only.
5. **Closeout** (hermes-agent-dkt.55): once the staging probes and every named observation confirm
   that SHA and nothing of the run is outstanding, one ``closeout`` action, key
   ``closeout:<sha>:<round>``, removes the run's attempt checkouts and ``wt/`` branches and tidies its
   Beads audit lines (:mod:`hermes_cli.kanban_run_closeout`).
6. **Delivered** once the closeout is accepted: the run's
   status becomes ``delivered``, it ends, one ``run_delivered`` event records the PR, the deployed
   revision, the probe results, the observations and the follow-ups, and every hook registered with
   :func:`register_delivered_hook` runs in the same transaction: the receipt
   (:mod:`hermes_cli.kanban_run_receipt`) is one of them.

A failed smoke, or an observation the owner does not confirm, leaves delivery open and tells the
chat which revision staging is running. A step that could not run is tried again after a back-off,
and after :data:`MAX_ROUNDS` the run asks (``delivery_blocked:<step>:<sha>``).

**Answers that unblock delivery** (hermes-agent-dkt.58). Any answer to ``delivery_blocked:`` or
``final_check_failed:`` is a retry (:mod:`hermes_cli.kanban_run_question_retry`): the step gets a
fresh budget of rounds, or the final check runs again and only its new verdict counts. An answer to
``verify_elsewhere_failed:`` drops the issue from the required set when it says ``drop``
(:func:`consume_verify_elsewhere_failed`), and otherwise runs its early check again. A named
observation needs no consumer: this phase reads its answer, and it never blocks publication. An
observation the owner did not confirm can be asked again on the same revision with
``/epic answer <n> recheck`` (:func:`request_observation_recheck`, hermes-agent-dkt.60): it is asked
under ``observation:<sha>:<criterion>:recheck<k>`` and only its new answer counts.

**A requirement closed elsewhere.** A Beads claim that finds a required issue closed, while the run
has not integrated it, does not count. The run asks whether to verify it, re-run it, or drop it
(question key ``closed_elsewhere:<issue>:<claim action id>``), and does not deliver meanwhile.
``drop`` takes it out of the required set; ``verify`` counts it once the final combined check passes
its checkout probes on the integrated SHA; anything else waits for the issue to be reopened. Both
``drop`` and ``verify`` retire the run's own work for it, stopping a running attempt
(:func:`hermes_cli.kanban_run_drop.retire_issue`), and both wait while an integration of it is
already in flight; if that integration lands, the run's evidence counts and a drop is refused with a
question (hermes-agent-dkt.73).

A verify-elsewhere issue never gets an ``integrated_sha``, so its dependants cannot wait for one. While
any of them waits on it, the phase runs an **early check** of that issue alone on the run's head: a
final combined check (``run_final_check``) of the check commands and the issue's checkout probes,
under the key ``verify:final:elsewhere:<issue>:<sha>:<round>``, before the rest of the run is ready to
publish. Once a passing final combined check (the early one or the full one) names the issue on a
revision the head contains (:func:`verified_elsewhere`), readiness treats it as met
(:mod:`hermes_cli.kanban_run_release`) and its dependants are released. A failing early check asks
the owner and the dependants keep waiting (hermes-agent-dkt.50).

The executor side (the handler contract and result shapes for ``publish``, ``deploy`` and
``smoke``) is :mod:`gateway.epic_run_delivery`; the real adapters are :mod:`gateway.epic_run_adapters`.
"""

from __future__ import annotations

import logging
import re
import shutil
import sqlite3
import uuid
from pathlib import Path
from typing import Any, Callable, Optional

from hermes_cli import kanban_epic_runs as runs
from hermes_cli import kanban_run_closeout as closeout
from hermes_cli import kanban_run_drop as drop
from hermes_cli import kanban_run_question_retry as retry
from hermes_cli.kanban_epic_snapshot import Snapshot, get_snapshot, run_dir, verify_snapshot
from hermes_cli.kanban_run_verify_context import (SealedContainer, VerifyContextError, host_git,
                                                  load_context_config, make_clone)

_log = logging.getLogger(__name__)

PHASE_NAME = "run_delivery"
PUBLISH_KIND = "publish"
DEPLOY_KIND = "deploy"
SMOKE_KIND = "smoke"
CLOSEOUT_KIND = closeout.CLOSEOUT_KIND
FINAL_CHECK_PREFIX = "verify:final:"
# The early check of one verify-elsewhere issue (hermes-agent-dkt.50); a final check by its prefix.
ELSEWHERE_CHECK_PREFIX = FINAL_CHECK_PREFIX + "elsewhere:"
OBSERVATION_PREFIX = "observation:"
CLOSED_ELSEWHERE_PREFIX = "closed_elsewhere:"
DELIVERY_BLOCKED_PREFIX = "delivery_blocked:"
FINAL_CHECK_FAILED_PREFIX = "final_check_failed:"
VERIFY_ELSEWHERE_FAILED_PREFIX = "verify_elsewhere_failed:"
OBSERVATION_KIND = "observation"
DELIVERED = "delivered"
DELIVERED_EVENT = "run_delivered"
# Requirement statuses set by the answer to a closed-elsewhere question.
DROPPED = "dropped"
VERIFY_ELSEWHERE = "verify_elsewhere"
# Rounds of one step on one SHA that ended without a result before the run asks.
MAX_ROUNDS = 3
RETRY_SECONDS = 60
RETRY_MAX_SECONDS = 600

_OUTSTANDING = ("reserved", "running", "finished", "unknown")
_OPEN_QUESTION = ("pending", "answered")
_ANSWERED = ("answered", "consumed")
_DONE_CARD = ("done", "archived")
_OPEN_HANDOFF = ("requested", "stamped", "accepted")
_PROCESSED_HANDOFF = ("stamped", "accepted", "rejected", "integrated", "blocked", "resumed")
_BEADS_CLOSED = ("closed", "tombstone")
# Questions that block a required issue whatever issue they name. A proposed addition to the
# required set the owner has not settled blocks too (hermes-agent-dkt.45).
_BLOCKING_PREFIXES = ("integration_held:", "integrate_blocked:", CLOSED_ELSEWHERE_PREFIX, "requirement_add:")
# The owner asks for an unconfirmed observation to be asked again (hermes-agent-dkt.60).
OBSERVATION_RECHECK_EVENT = "observation_recheck"
RECHECK_SUFFIX = ":recheck"
_RECHECK = re.compile(r"^\s*re-?check\b", re.IGNORECASE)
_RECHECK_KEY = re.compile(r":recheck\d+$")
_AFFIRMATIVE = re.compile(
    r"^\s*(yes|y|yep|yeah|confirm|confirmed|ok|okay|pass|passed|passes|lgtm|looks good|works|good|done)\b",
    re.IGNORECASE)

# The sealed context for the final combined check; tests substitute a local one.
open_context = SealedContainer

DeliveredHook = Callable[[runs.RunStepContext, dict], None]
_DELIVERED_HOOKS: dict[str, DeliveredHook] = {}


def register_delivered_hook(name: str, hook: DeliveredHook) -> None:
    """Add (or replace) a hook run once when a run is delivered: ``hook(ctx, delivery)``, inside the
    run step's transaction, with the ``run_delivered`` payload. Bead 4.4 sends the receipt here."""
    _DELIVERED_HOOKS[name] = hook


def unregister_delivered_hook(name: str) -> None:
    _DELIVERED_HOOKS.pop(name, None)


def step_key(kind: str, sha: str, round_: int) -> str:
    """``publish:<sha>:<n>``, ``deploy:<sha>:<n>``, ``smoke:<sha>:<n>``, ``verify:final:<sha>:<n>``, and
    ``verify:final:elsewhere:<issue>:<sha>:<n>`` for kind ``elsewhere:<issue>``."""
    if _is_elsewhere(kind):
        prefix = f"{ELSEWHERE_CHECK_PREFIX}{kind[len(_ELSEWHERE):]}:"
    else:
        prefix = FINAL_CHECK_PREFIX if kind == "final" else f"{kind}:"
    return f"{prefix}{sha}:{int(round_)}"


_ELSEWHERE = "elsewhere:"


def _is_elsewhere(kind: str) -> bool:
    return kind.startswith(_ELSEWHERE)


def _is_check(kind: str) -> bool:
    """A step that reserves a final combined check (a ``verify`` action)."""
    return kind == "final" or _is_elsewhere(kind)


def is_final_check(kind: str, key: str) -> bool:
    return kind == "verify" and str(key or "").startswith(FINAL_CHECK_PREFIX)


def _terms(run: sqlite3.Row) -> dict:
    terms = runs._loads(run["terms"]) or {}
    return terms if isinstance(terms, dict) else {}


def _repo_terms(run: sqlite3.Row) -> dict:
    repo = _terms(run).get("repo")
    return repo if isinstance(repo, dict) else {}


def delivery_ref(run: sqlite3.Row) -> Optional[str]:
    """The ref publication pushes from: the run's integration ref. The one place delivery reads it,
    so a dedicated per-run integration branch (hermes-agent-dkt.43) changes only this helper."""
    from hermes_cli.kanban_run_integrate import integration_ref
    return integration_ref(run)


def staging_target(run: sqlite3.Row) -> Optional[str]:
    target = _repo_terms(run).get("staging_target") or _terms(run).get("staging_target")
    return (str(target).strip() or None) if target else None


def deploy_granted(run: sqlite3.Row) -> bool:
    return _terms(run).get("deploy_grant") is True


def _repo_path(run: sqlite3.Row) -> Optional[str]:
    return _repo_terms(run).get("path") or run["repo"]


# --------------------------------------------------------------------------
# The confirmed required set
# --------------------------------------------------------------------------

def _requirement_rows(conn: sqlite3.Connection, run_id: str) -> list[sqlite3.Row]:
    return conn.execute(
        "SELECT r.*, t.status AS card FROM epic_run_requirements r LEFT JOIN tasks t ON t.id = r.task_id "
        "WHERE r.run_id = ? ORDER BY r.id", (run_id,)).fetchall()


def required_issues(conn: sqlite3.Connection, run_id: str) -> list[sqlite3.Row]:
    """The confirmed required set still in force: no repair rows, nothing dropped."""
    return [r for r in _requirement_rows(conn, run_id) if r["repair_of"] is None and r["status"] != DROPPED]


def criteria(run: sqlite3.Row, where: str, issue_ids) -> list[dict]:
    """The confirmed criteria of ``issue_ids`` whose probe runs ``where`` (``staging`` or
    ``observation``), as ``{criterion_id, issue_id, text, check, expected, command, observer}``."""
    wanted, out = set(issue_ids), []
    for req in _terms(run).get("required") or []:
        if not isinstance(req, dict) or req.get("issue_id") not in wanted:
            continue
        for crit in req.get("criteria") or []:
            probe = crit.get("probe") if isinstance(crit, dict) else None
            if isinstance(probe, dict) and probe.get("where") == where:
                out.append({"criterion_id": str(crit.get("id") or ""), "issue_id": str(req["issue_id"]),
                            "text": str(crit.get("text") or ""), "check": probe.get("check"),
                            "expected": probe.get("expected"), "command": probe.get("command"),
                            "observer": probe.get("observer")})
    return out


# --------------------------------------------------------------------------
# Ready to publish
# --------------------------------------------------------------------------

def _blocking_questions(conn: sqlite3.Connection, run_id: str, issues: set[str]) -> list[sqlite3.Row]:
    rows = conn.execute(
        f"SELECT * FROM epic_run_questions WHERE run_id = ? AND status IN ({','.join('?' * len(_OPEN_QUESTION))}) "
        "ORDER BY id", (run_id, *_OPEN_QUESTION)).fetchall()
    return [q for q in rows if q["kind"] != OBSERVATION_KIND and (
        q["issue_id"] in issues or str(q["question_key"]).startswith(_BLOCKING_PREFIXES))]


def publish_blockers(conn: sqlite3.Connection, run: sqlite3.Row) -> list[str]:
    """Why the run may not publish yet, in plain words (empty: everything but the checkout evidence
    on the integrated SHA holds; :func:`missing_evidence` is that last part)."""
    from hermes_cli.kanban_run_discoveries import unsettled_discoveries
    from hermes_cli.kanban_run_incomplete import _blocked_issues
    run_id, out = run["id"], []
    parked = {p["issue_id"]: p for p in _blocked_issues(conn, run_id)}
    rows = _requirement_rows(conn, run_id)
    required = [r for r in rows if r["repair_of"] is None and r["status"] != DROPPED]
    if not required:
        out.append("the run has no required issue left")
    for r in rows:
        if r["status"] in (DROPPED, VERIFY_ELSEWHERE):
            if r["card"] == "running":
                out.append(f"card {r['task_id']} ({r['issue_id']}) is still running")
            continue
        if r["repair_of"] is None and not r["integrated_sha"]:
            # A parked requirement is still required: it blocks, and it is never counted as dropped.
            held = parked.get(r["issue_id"])
            out.append(f"{r['issue_id']} is {'parked' if held['parked'] else 'blocked'}: {held['why']}" if held
                       else f"{r['issue_id']} is not integrated")
        elif r["task_id"] and r["card"] not in _DONE_CARD:
            out.append(f"card {r['task_id']} ({r['issue_id']}) is {r['card'] or 'missing'}")
    for h in conn.execute(
        f"SELECT handoff_id, task_id, status FROM epic_run_handoffs WHERE run_id = ? AND status IN "
        f"({','.join('?' * len(_OPEN_HANDOFF))}) ORDER BY requested_at", (run_id, *_OPEN_HANDOFF)):
        out.append(f"handoff {h['handoff_id']} of card {h['task_id']} is still {h['status']}")
    for a in conn.execute(
        f"SELECT kind, action_key, status FROM epic_run_actions WHERE run_id = ? AND kind IN "
        f"('integrate', 'commit', 'verify') AND status IN ({','.join('?' * len(_OUTSTANDING))}) ORDER BY id",
        (run_id, *_OUTSTANDING)):
        if not is_final_check(a["kind"], a["action_key"]):
            out.append(f"a {a['kind']} action is still {a['status']}")
    for h in conn.execute(
        f"SELECT handoff_id FROM epic_run_handoffs WHERE run_id = ? AND status IN "
        f"({','.join('?' * len(_PROCESSED_HANDOFF))}) ORDER BY requested_at", (run_id, *_PROCESSED_HANDOFF)):
        unsettled = unsettled_discoveries(conn, h["handoff_id"])
        if unsettled:
            out.append(f"discoveries {', '.join(unsettled)} of handoff {h['handoff_id']} are not yet filed or asked")
    issues = {r["issue_id"] for r in required}
    for q in _blocking_questions(conn, run_id, issues):
        about = f" about {q['issue_id']}" if q["issue_id"] else ""
        out.append(f"question #{q['id']}{about} is unanswered")
    return out


def _integrate_evidence(conn: sqlite3.Connection, run_id: str, issue_id: str, sha: str, digest: str) -> bool:
    """True when an accepted ``integrate`` of ``issue_id`` passed its checks and checkout probes on
    exactly ``sha`` with the snapshot's probe digest (a recovered one proved it by its proposal ref,
    which is written only after the checks pass)."""
    from hermes_cli.kanban_run_integrate import INTEGRATED, _result
    for action in conn.execute(
        "SELECT * FROM epic_run_actions WHERE run_id = ? AND kind = 'integrate' AND status = 'accepted' "
        "AND outcome = 'succeeded' ORDER BY id DESC", (run_id,)):
        inputs, result = runs.action_inputs(action), _result(action)
        if (inputs.get("issue_id") == issue_id and result.get("status") == INTEGRATED
                and result.get("new_sha") == sha and inputs.get("probe_digest") == digest):
            return True
    return False


def missing_evidence(conn: sqlite3.Connection, run: sqlite3.Row, digest: str) -> list[str]:
    """Required issues without their own accepted checkout evidence on the integrated SHA."""
    sha = run["expected_head"]
    return [r["issue_id"] for r in required_issues(conn, run["id"])
            if r["status"] == VERIFY_ELSEWHERE or r["integrated_sha"] != sha
            or not _integrate_evidence(conn, run["id"], r["issue_id"], sha, digest)]


# --------------------------------------------------------------------------
# Steps keyed to the SHA
# --------------------------------------------------------------------------

def _rounds(conn: sqlite3.Connection, run_id: str, kind: str, sha: str) -> list[sqlite3.Row]:
    action_kind = "verify" if _is_check(kind) else kind
    prefix = step_key(kind, sha, 0)[:-1]
    return conn.execute(
        "SELECT * FROM epic_run_actions WHERE run_id = ? AND kind = ? AND action_key LIKE ? ORDER BY id",
        (run_id, action_kind, f"{prefix}%")).fetchall()


def _valid(ctx: runs.RunStepContext, kind: str, action: sqlite3.Row, sha: str, digest: str) -> Optional[str]:
    """Why an accepted, succeeded result of ``kind`` does not confirm ``sha``, or None."""
    result = runs.action_result(action)
    if isinstance(result.get("observation"), dict):
        result = {**result, **result["observation"]}
    if kind == PUBLISH_KIND:
        if result.get("published_sha") != sha:
            return f"the fork branch was published at {result.get('published_sha')}, not {sha}"
        if not result.get("pr_url") and not (result.get("no_pr_reason") and result.get("published_ref")):
            return "publication named no pull request"
    elif kind == DEPLOY_KIND:
        if result.get("deployed_revision") != sha:
            return f"staging was deployed at {result.get('deployed_revision')}, not {sha}"
        if result.get("operation_id") != runs.operation_id(ctx.run_id, action["action_key"]):
            return "the deploy reported another operation ID"
    elif _is_check(kind):
        if result.get("sha") != sha or result.get("probe_digest") != digest:
            return "the final check is for another revision or probe digest"
        if _is_elsewhere(kind) and kind[len(_ELSEWHERE):] not in (result.get("issues") or []):
            return "the early check did not run the issue's probes"
    return None


def _ask_blocked(ctx: runs.RunStepContext, kind: str, sha: str, rounds: list[sqlite3.Row], retried: int) -> None:
    what = (f"The early check of {kind[len(_ELSEWHERE):]}" if _is_elsewhere(kind) else
            {"final": "The final combined check", PUBLISH_KIND: "Publication", DEPLOY_KIND: "The staging deploy",
             SMOKE_KIND: "The staging smoke", CLOSEOUT_KIND: "The cleanup after delivery"}[kind])
    last = rounds[-1]["reason"] if rounds else None
    runs.record_question(ctx.conn, ctx.run_id, retry.ask_key(f"{DELIVERY_BLOCKED_PREFIX}{kind}:{sha}", retried), (
        f"{what} of {sha[:12]} could not run after {len(rounds)} tries"
        f"{': ' + last if last else ''}. Delivery is waiting; answer once the cause is fixed and it is "
        "tried again."))


def _has_event(ctx: runs.RunStepContext, kind: str, action_id: int) -> bool:
    return ctx.conn.execute("SELECT 1 FROM epic_run_events WHERE run_id = ? AND kind = ? AND action_id = ? LIMIT 1",
                            (ctx.run_id, kind, action_id)).fetchone() is not None


def _step(ctx: runs.RunStepContext, kind: str, sha: str, digest: str,
          inputs: Callable[[], dict], after: int = 0) -> Optional[sqlite3.Row]:
    """Advance one step on ``sha``: the accepted action whose result confirms it, else None after
    reserving the next round when one is due (or asking, once the rounds are spent). Only rounds
    after action ``after``, and after the last retry granted by an answer, count."""
    every = _rounds(ctx.conn, ctx.run_id, kind, sha)
    if any(r["status"] in _OUTSTANDING for r in every):
        return None
    retried, granted_after = retry.retries(ctx.conn, ctx.run_id, f"{DELIVERY_BLOCKED_PREFIX}{kind}:{sha}")
    rounds = retry.since(every, max(after, granted_after))
    for r in rounds:
        if r["status"] == "accepted" and r["outcome"] == "succeeded":
            problem = _valid(ctx, kind, r, sha, digest)
            if problem is None:
                return r
            if not _has_event(ctx, "delivery_result_mismatch", r["id"]):
                ctx.event("delivery_result_mismatch", {"kind": kind, "sha": sha, "reason": problem}, action_id=r["id"])
    if len(rounds) >= MAX_ROUNDS:
        _ask_blocked(ctx, kind, sha, rounds, retried)
        return None
    if rounds:
        wait = min(RETRY_SECONDS * 2 ** (len(rounds) - 1), RETRY_MAX_SECONDS)
        if ctx.now < (rounds[-1]["settled_at"] or 0) + wait:
            return None
    round_ = len(every) + 1
    ctx.reserve("verify" if _is_check(kind) else kind, inputs={**inputs(), "sha": sha, "round": round_},
                expected_head=sha, key=step_key(kind, sha, round_))
    return None


def _image(conn: sqlite3.Connection, run_id: str) -> Optional[str]:
    for h in conn.execute("SELECT boundary FROM epic_run_handoffs WHERE run_id = ? ORDER BY requested_at DESC",
                          (run_id,)):
        image = (runs._loads(h["boundary"]) or {}).get("image")
        if image:
            return str(image)
    return None


def _final_check(ctx: runs.RunStepContext, sha: str, snapshot: Snapshot) -> bool:
    """True once a final combined check passed on ``sha``; else advance it (and ask on failure)."""
    issues = [r["issue_id"] for r in required_issues(ctx.conn, ctx.run_id)]
    # An answer to the question below runs the check again; only verdicts after it count.
    base = f"{FINAL_CHECK_FAILED_PREFIX}{sha}"
    retried, after = retry.retries(ctx.conn, ctx.run_id, base)
    rounds = retry.since(_rounds(ctx.conn, ctx.run_id, "final", sha), after)
    ran = [r for r in rounds if r["status"] == "accepted" and r["outcome"] == "succeeded"
           and _valid(ctx, "final", r, sha, snapshot.digest) is None]
    if ran:
        verdict = runs.action_result(ran[-1])
        if verdict.get("passed") is True:
            return True
        _, created = runs.record_question(ctx.conn, ctx.run_id, retry.ask_key(base, retried), (
            f"The integrated revision {sha[:12]} fails the final combined check: "
            f"{verdict.get('reason') or verdict.get('failed') or 'a check failed'}. Nothing is published. "
            "A repair that moves the head is checked again by itself; answer to run this check again "
            "on the same revision."))
        if created:
            ctx.event("final_check_failed", {"sha": sha, "failed": verdict.get("failed")}, action_id=ran[-1]["id"])
        return False
    _step(ctx, "final", sha, snapshot.digest, lambda: _check_inputs(ctx, issues, snapshot), after=after)
    return False


def _check_inputs(ctx: runs.RunStepContext, issues: list[str], snapshot: Snapshot) -> dict:
    from hermes_cli.kanban_run_verify import _board_root
    return {"repo": _repo_path(ctx.run), "issues": issues, "snapshot": str(snapshot.path),
            "probe_digest": snapshot.digest, "image": _image(ctx.conn, ctx.run_id),
            "board_root": _board_root(ctx.conn)}


# --------------------------------------------------------------------------
# A verify-elsewhere issue releases its dependants (hermes-agent-dkt.50)
# --------------------------------------------------------------------------

def verified_elsewhere(conn: sqlite3.Connection, run: sqlite3.Row, issue_id: str) -> list[str]:
    """The SHAs, newest first, on which a passing final combined check (the full one or an early
    check) ran ``issue_id``'s checkout probes with the run's probe digest. Read-only."""
    snapshot = get_snapshot(conn, run["id"])
    if snapshot is None:
        return []
    out: list[str] = []
    for action in conn.execute(
            "SELECT * FROM epic_run_actions WHERE run_id = ? AND kind = 'verify' AND status = 'accepted' "
            "AND outcome = 'succeeded' AND action_key LIKE ? ORDER BY id DESC", (run["id"], f"{FINAL_CHECK_PREFIX}%")):
        sha, verdict = runs.action_inputs(action).get("sha"), runs.action_result(action)
        if (sha and verdict.get("passed") is True and verdict.get("sha") == sha
                and verdict.get("probe_digest") == snapshot.digest and issue_id in (verdict.get("issues") or [])
                and sha not in out):
            out.append(str(sha))
    return out


def _check_elsewhere(ctx: runs.RunStepContext, sha: str, snapshot: Snapshot) -> None:
    """Run the early check of each verify-elsewhere issue that a waiting dependant needs, on ``sha``,
    unless a passing check already covers it in the head; ask once if it fails."""
    from hermes_cli import kanban_run_release as release
    rows = release._required_rows(ctx.conn, ctx.run_id)
    lineage = release.head_lineage(ctx.conn, ctx.run)
    needed = sorted({dep for issue, r in rows.items() if r["status"] != VERIFY_ELSEWHERE and not r["integrated_sha"]
                     for dep in release.prerequisites(ctx.conn, ctx.run, issue, rows)
                     if rows[dep]["status"] == VERIFY_ELSEWHERE})
    for issue in needed:
        card = ctx.conn.execute("SELECT status FROM tasks WHERE id = ?", (rows[issue]["task_id"],)).fetchone()
        if card is not None and card["status"] == "running":
            continue  # its card is still running: nothing to verify until it stops
        if any(release.in_head(ctx.run, s, lineage) for s in verified_elsewhere(ctx.conn, ctx.run, issue)):
            continue
        kind = f"{_ELSEWHERE}{issue}"
        base = f"{VERIFY_ELSEWHERE_FAILED_PREFIX}{issue}:{sha}"
        retried, after = retry.retries(ctx.conn, ctx.run_id, base)
        ran = [r for r in retry.since(_rounds(ctx.conn, ctx.run_id, kind, sha), after) if r["status"] == "accepted"
               and r["outcome"] == "succeeded" and _valid(ctx, kind, r, sha, snapshot.digest) is None]
        if ran:  # it ran on this SHA and did not pass
            verdict = runs.action_result(ran[-1])
            _, created = runs.record_question(ctx.conn, ctx.run_id, retry.ask_key(base, retried), (
                f"Required issue {issue}, closed outside the run, fails its checks on the integrated revision "
                f"{sha[:12]}: {verdict.get('reason') or verdict.get('failed') or 'a check failed'}. "
                "The issues that depend on it keep waiting. Answer drop to take it out of the required set, "
                "or anything else to run its check again."), task_id=rows[issue]["task_id"], issue_id=issue)
            if created:
                ctx.event("verify_elsewhere_failed", {"issue_id": issue, "sha": sha, "failed": verdict.get("failed")},
                          action_id=ran[-1]["id"])
            continue
        _step(ctx, kind, sha, snapshot.digest, lambda: _check_inputs(ctx, [issue], snapshot), after=after)


def staging_holder(conn: sqlite3.Connection, target: str, run_id: str) -> Optional[str]:
    """Another unfinished run that holds ``target``: it has deployed (or is deploying) to it."""
    for other in conn.execute(
        "SELECT DISTINCT r.* FROM epic_runs r JOIN epic_run_actions a ON a.run_id = r.id "
        "WHERE r.ended_at IS NULL AND r.id != ? AND a.kind = 'deploy' ORDER BY r.created_at", (run_id,)):
        if staging_target(other) == target:
            return str(other["id"])
    return None


def _once(ctx: runs.RunStepContext, kind: str, payload: dict) -> None:
    """Record ``kind`` unless the run's latest event of that kind has the same payload."""
    last = ctx.conn.execute("SELECT payload FROM epic_run_events WHERE run_id = ? AND kind = ? ORDER BY id DESC LIMIT 1",
                            (ctx.run_id, kind)).fetchone()
    if last is None or runs._loads(last["payload"]) != payload:
        ctx.event(kind, payload)


def _rechecks(conn: sqlite3.Connection, run_id: str, base: str) -> int:
    """How many re-checks the owner asked for the observation question ``base``."""
    return sum(1 for row in conn.execute("SELECT payload FROM epic_run_events WHERE run_id = ? AND kind = ?",
                                         (run_id, OBSERVATION_RECHECK_EVENT))
               if (runs._loads(row["payload"]) or {}).get("base") == base)


def _recheck_suffix(conn: sqlite3.Connection, run_id: str, base: str) -> str:
    """What the observation question ``base`` is asked under now, after its base: ``:recheck<n>``
    after n re-checks, else nothing."""
    count = _rechecks(conn, run_id, base)
    return f"{RECHECK_SUFFIX}{count}" if count else ""


def request_observation_recheck(conn: sqlite3.Connection, run_id: str, question: sqlite3.Row,
                                text: str) -> Optional[str]:
    """``/epic answer <n> recheck`` on an observation the owner did not confirm (hermes-agent-dkt.60):
    the run asks it again for the same revision, under a new key, on its next step. Only the newest
    question of that observation can be re-checked, and only while the run is still on its revision,
    so a redelivered request asks nothing twice. None when ``text`` is not a re-check request."""
    if not _RECHECK.match(text or ""):
        return None
    key = str(question["question_key"])
    base = _RECHECK_KEY.sub("", key)
    sha = base[len(OBSERVATION_PREFIX):].split(":", 1)[0]
    newest = conn.execute("SELECT id FROM epic_run_questions WHERE run_id = ? AND (question_key = ? OR "
                          "question_key LIKE ?) ORDER BY id DESC LIMIT 1",
                          (run_id, base, f"{base}{RECHECK_SUFFIX}%")).fetchone()
    if newest is not None and int(newest["id"]) != int(question["id"]):
        return (f"Question #{question['id']} was already asked again as #{newest['id']}; "
                "answer that one instead. Nothing changed.")
    if _AFFIRMATIVE.match(question["answer"] or ""):
        return f"Question #{question['id']} was confirmed (\"{question['answer']}\"); there is nothing to re-check."
    run = runs.get_run(conn, run_id)
    if run is None or run["ended_at"] is not None:
        return f"Run {run_id} has ended; there is nothing to re-check."
    if run["expected_head"] != sha:
        return (f"Run {run_id} has moved on from {sha[:12]} to {str(run['expected_head'] or '')[:12]}; "
                "its observations are asked for that revision instead. Nothing changed.")
    runs._insert_event(conn, run_id, OBSERVATION_RECHECK_EVENT, {
        "base": base, "question_id": int(question["id"]), "sha": sha, "by": "chat"})
    from hermes_cli.kanban_run_wake import request_wake
    request_wake("observation_recheck")
    return (f"Re-check requested for question #{question['id']}: the observation is asked again for "
            f"revision {sha[:12]} on the run's next step.")


def _observations(ctx: runs.RunStepContext, sha: str, issues: list[str]) -> Optional[list[dict]]:
    """Ask each named observation for ``sha`` once (again after each re-check the owner asked
    for); the confirmations once all are affirmative."""
    confirmed = []
    for obs in criteria(ctx.run, "observation", issues):
        base = f"{OBSERVATION_PREFIX}{sha}:{obs['criterion_id']}"
        key = f"{OBSERVATION_PREFIX}{sha}:{obs['criterion_id']}{_recheck_suffix(ctx.conn, ctx.run_id, base)}"
        observer = obs["observer"] or "owner"
        question_id, _ = runs.record_question(ctx.conn, ctx.run_id, key, (
            f"Named observation for {obs['issue_id']} ({obs['criterion_id']}: {obs['text']}), by {observer}: "
            f"{obs['check']}. Expected: {obs['expected']}. Please check revision {sha} "
            f"and answer yes if it holds, or say what you saw."),
            kind=OBSERVATION_KIND, issue_id=obs["issue_id"])
        q = ctx.conn.execute("SELECT * FROM epic_run_questions WHERE id = ?", (question_id,)).fetchone()
        if q["status"] not in _ANSWERED:
            return None
        if not _AFFIRMATIVE.match(q["answer"] or ""):
            if runs.record_message(ctx.conn, ctx.run_id, f"observation_not_confirmed:{question_id}", (
                    f"Run {ctx.run_id}: the observation {obs['criterion_id']} was not confirmed for {sha[:12]} "
                    f"(\"{q['answer']}\"). Delivery stays open; staging runs {sha}. Once it is fixed on that "
                    f"revision, /epic answer {question_id} recheck asks it again."), kind="blocker")[1]:
                ctx.event("observation_not_confirmed", {"sha": sha, "criterion_id": obs["criterion_id"],
                                                        "question_id": question_id})
            return None
        confirmed.append({**obs, "question_id": question_id, "answer": q["answer"]})
    return confirmed


def _smoke_passed(ctx: runs.RunStepContext, sha: str, action: sqlite3.Row) -> bool:
    result = runs.action_result(action)
    probes = result.get("probes") if isinstance(result.get("probes"), list) else []
    expected = {p["criterion_id"] for p in criteria(ctx.run, "staging", [r["issue_id"] for r in
                                                                      required_issues(ctx.conn, ctx.run_id)])}
    seen = {p.get("criterion_id") for p in probes if isinstance(p, dict) and p.get("passed") is True}
    # The target's own checks (health, smoke command) are probes too: any failing probe fails.
    failing = {str(p.get("criterion_id")) for p in probes if isinstance(p, dict) and p.get("passed") is not True}
    if result.get("revision") == sha and expected <= seen and not failing:
        return True
    revision = result.get("revision") or "an unknown revision"
    failed = sorted((expected - seen) | failing)
    if runs.record_message(ctx.conn, ctx.run_id, f"smoke_failed:{action['id']}", (
            f"Run {ctx.run_id}: the staging smoke for {sha[:12]} did not pass"
            f"{' (' + ', '.join(failed) + ')' if failed else ''}. Delivery stays open; staging is running "
            f"{revision}."), kind="blocker")[1]:
        ctx.event("smoke_failed", {"sha": sha, "revision": result.get("revision"), "failed": failed},
                  action_id=action["id"])
    return False


def _follow_ups(conn: sqlite3.Connection, run_id: str) -> list[dict]:
    return [{"discovery_id": r["discovery_id"], "beads_id": r["beads_id"], "text": r["text"]}
            for r in conn.execute("SELECT * FROM epic_run_discoveries WHERE run_id = ? AND kind = 'follow_up' "
                                  "ORDER BY created_at, rowid", (run_id,))]


def _deliver(ctx: runs.RunStepContext, sha: str, published: sqlite3.Row, deployed: Optional[sqlite3.Row],
             smoked: Optional[sqlite3.Row], observations: list[dict], closed_out: Optional[sqlite3.Row] = None) -> None:
    pub = runs.action_result(published)
    dep = runs.action_result(deployed) if deployed is not None else {}
    if deployed is not None and isinstance(dep.get("observation"), dict):
        dep = {**dep, **dep["observation"]}
    payload = {
        "sha": sha, "ref": runs.action_inputs(published).get("ref"),
        "published_ref": pub.get("published_ref"), "pr_url": pub.get("pr_url"), "pr_number": pub.get("pr_number"),
        "deployed": deployed is not None, "staging_target": staging_target(ctx.run) if deployed is not None else None,
        "deployed_revision": dep.get("deployed_revision"), "operation_id": dep.get("operation_id"),
        "target_operation_id": dep.get("target_operation_id"), "no_pr_reason": pub.get("no_pr_reason"),
        "staging_probes": runs.action_result(smoked).get("probes", []) if smoked is not None else [],
        "observations": [{"criterion_id": o["criterion_id"], "issue_id": o["issue_id"],
                          "question_id": o["question_id"], "answer": o["answer"]} for o in observations],
        "follow_ups": _follow_ups(ctx.conn, ctx.run_id),
        "required": [r["issue_id"] for r in required_issues(ctx.conn, ctx.run_id)],
        "dropped": [r["issue_id"] for r in _requirement_rows(ctx.conn, ctx.run_id) if r["status"] == DROPPED],
        "closeout": runs.action_result(closed_out) if closed_out is not None else None,
    }
    if ctx.conn.execute("UPDATE epic_runs SET status = ?, ended_at = ?, updated_at = ? WHERE id = ? AND ended_at IS NULL",
                        (DELIVERED, ctx.now, ctx.now, ctx.run_id)).rowcount != 1:
        return
    ctx.event(DELIVERED_EVENT, payload)
    ctx.run = runs.get_run(ctx.conn, ctx.run_id)
    for hook in list(_DELIVERED_HOOKS.values()):
        hook(ctx, payload)


# --------------------------------------------------------------------------
# A requirement closed elsewhere
# --------------------------------------------------------------------------

def _ask_closed_elsewhere(ctx: runs.RunStepContext) -> None:
    for r in required_issues(ctx.conn, ctx.run_id):
        if r["integrated_sha"] or r["status"] == VERIFY_ELSEWHERE:
            continue
        closing = [a for a in ctx.conn.execute(
            "SELECT * FROM epic_run_actions WHERE run_id = ? AND kind = 'claim' AND status = 'accepted' ORDER BY id",
            (ctx.run_id,)) if runs.action_inputs(a).get("issue_id") == r["issue_id"]
            and runs.action_result(a).get("status") in _BEADS_CLOSED]
        if not closing:
            continue
        prior = ctx.conn.execute("SELECT * FROM epic_run_questions WHERE run_id = ? AND question_key LIKE ? ORDER BY id",
                                 (ctx.run_id, f"{CLOSED_ELSEWHERE_PREFIX}{r['issue_id']}:%")).fetchall()
        if any(q["status"] in _OPEN_QUESTION for q in prior):
            continue
        asked = max((int(str(q["question_key"]).rsplit(":", 1)[1]) for q in prior), default=0)
        claim = closing[-1]
        if int(claim["id"]) <= asked:
            continue
        runs.record_question(ctx.conn, ctx.run_id, f"{CLOSED_ELSEWHERE_PREFIX}{r['issue_id']}:{claim['id']}", (
            f"Required issue {r['issue_id']} is {runs.action_result(claim).get('status')} in Beads, but this run "
            "has not integrated it, so it does not count. Should the run verify it (its checks run on the "
            "integrated revision), re-run it (reopen it in Beads first), or drop it from the required set? "
            "Answer verify, re-run or drop."), task_id=r["task_id"], issue_id=r["issue_id"])
        ctx.event("requirement_closed_elsewhere", {"issue_id": r["issue_id"], "claim_action": claim["id"]})


VERIFY_ELSEWHERE_REASON = "its issue was closed outside the run, which verifies it there"


def consume_closed_elsewhere(ctx: runs.RunStepContext, question: sqlite3.Row) -> Optional[str]:
    """Answer consumer for ``closed_elsewhere:`` questions: verify, re-run or drop. A drop or verify
    waits for an integration of the issue already in flight (hermes-agent-dkt.73)."""
    from hermes_cli.kanban_epic_run_chat import DEFER
    issue, answer = question["issue_id"], (question["answer"] or "").strip().lower()
    row = ctx.conn.execute("SELECT * FROM epic_run_requirements WHERE run_id = ? AND issue_id = ?",
                           (ctx.run_id, issue)).fetchone()
    if row is None:
        return None
    if answer.startswith("drop"):
        choice, status = "drop", DROPPED
    elif answer.startswith("verif"):
        choice, status = "verify", VERIFY_ELSEWHERE
    else:
        choice, status = "re-run", None
    if status is not None and drop.answer_waits(ctx, issue, question, choice):
        return DEFER
    if status is not None and row["integrated_sha"]:
        # Integrated while the answer waited: the run's own evidence counts, and a drop cannot apply.
        if status == DROPPED:
            drop.ask_integrated(ctx, issue, question, row["integrated_sha"])
        else:
            runs.record_message(ctx.conn, ctx.run_id, f"closed_elsewhere_integrated:{question['id']}", (
                f"Run {ctx.run_id}: {issue} was integrated by the run while your answer waited; it counts with "
                "the run's own evidence, so nothing else changes."), kind="notice")
        choice = f"{choice} (refused: integrated)"
    elif status is not None:
        ctx.conn.execute("UPDATE epic_run_requirements SET status = ?, updated_at = ? WHERE id = ?",
                         (status, ctx.now, row["id"]))
        if status == DROPPED:
            drop.retire_issue(ctx, issue)  # a running attempt is stopped too (hermes-agent-dkt.72)
        else:  # verified there: the run's own attempt is stopped the same way (hermes-agent-dkt.73)
            drop.retire_issue(ctx, issue, reason=VERIFY_ELSEWHERE_REASON,
                              note=f"{issue} was closed outside the run, which verifies it there")
    else:
        runs.record_message(ctx.conn, ctx.run_id, f"closed_elsewhere_rerun:{question['id']}", (
            f"Run {ctx.run_id}: reopen {issue} in Beads and the run claims it again on its next round."),
            kind="notice")
    ctx.event("requirement_closed_elsewhere_answered", {"issue_id": issue, "choice": choice,
                                                        "question_id": int(question["id"])})
    return None


def drop_requirement(ctx: runs.RunStepContext, issue_id: str, question: sqlite3.Row, *,
                     why: str) -> bool | str:
    """Take ``issue_id`` out of the required set on the owner's answer to ``question``, the way a
    closed-elsewhere ``drop`` does: its row becomes ``dropped`` (it no longer blocks publication, and
    its dependants stop waiting on it, :mod:`hermes_cli.kanban_run_release`), and everything of it is
    retired (:func:`hermes_cli.kanban_run_drop.retire_issue`): a running attempt is stopped and its
    handoff superseded uncommitted, every card of it (its own and its repair cards') is archived, so
    no writer is admitted for it again, and the questions still pending about it are closed.
    False when the run has no such required issue or it is already out of scope. While an
    integration of it is in flight the drop waits: :data:`~hermes_cli.kanban_epic_run_chat.DEFER`,
    for the answer consumer to return. An integrated issue is not dropped: the owner is asked
    (:func:`hermes_cli.kanban_run_drop.ask_integrated`, hermes-agent-dkt.73)."""
    from hermes_cli.kanban_epic_run_chat import DEFER
    row = ctx.conn.execute("SELECT * FROM epic_run_requirements WHERE run_id = ? AND issue_id = ? "
                           "AND repair_of IS NULL", (ctx.run_id, issue_id)).fetchone()
    if row is None or row["status"] in (DROPPED, VERIFY_ELSEWHERE):
        return False
    if drop.answer_waits(ctx, issue_id, question, "drop"):
        return DEFER
    if row["integrated_sha"]:
        drop.ask_integrated(ctx, issue_id, question, row["integrated_sha"])
        return False
    ctx.conn.execute("UPDATE epic_run_requirements SET status = ?, updated_at = ? WHERE id = ?",
                     (DROPPED, ctx.now, row["id"]))
    retired = drop.retire_issue(ctx, issue_id)
    ctx.event("requirement_dropped", {"issue_id": issue_id, "question_id": int(question["id"]), "why": why,
                                      **retired})
    runs.record_message(ctx.conn, ctx.run_id, f"requirement_dropped:{question['id']}", (
        f"Run {ctx.run_id}: {issue_id} is dropped from the required set ({why}); the issues that depended "
        f"on it no longer wait on it.{_retired_text(retired)}"), kind="notice")
    return True


def _retired_text(retired: dict) -> str:
    text = ""
    if retired["stopped"]:
        text += f" Its running attempt is stopped ({', '.join(retired['stopped'])}); nothing of it is committed."
    if retired["closed_questions"]:
        text += " Closed its open question(s): " + ", ".join(f"#{q}" for q in retired["closed_questions"]) + "."
    return text


def consume_verify_elsewhere_failed(ctx: runs.RunStepContext, question: sqlite3.Row) -> Optional[str]:
    """Answer consumer for ``verify_elsewhere_failed:`` questions: ``drop`` takes the issue out of
    the required set (its dependants stop waiting on it); anything else runs its early check again."""
    from hermes_cli.kanban_epic_run_chat import DEFER
    if not (question["answer"] or "").strip().lower().startswith("drop"):
        retry.grant_retry(ctx, question)
        return None
    issue = question["issue_id"]
    row = ctx.conn.execute("SELECT * FROM epic_run_requirements WHERE run_id = ? AND issue_id = ?",
                           (ctx.run_id, issue)).fetchone()
    if row is None:
        return None
    if drop.answer_waits(ctx, issue, question, "drop"):
        return DEFER
    ctx.conn.execute("UPDATE epic_run_requirements SET status = ?, updated_at = ? WHERE id = ?",
                     (DROPPED, ctx.now, row["id"]))
    retired = drop.retire_issue(ctx, issue)
    ctx.event("requirement_dropped", {"issue_id": issue, "question_id": int(question["id"]), **retired})
    runs.record_message(ctx.conn, ctx.run_id, f"verify_elsewhere_dropped:{question['id']}", (
        f"Run {ctx.run_id}: {issue} is dropped from the required set; the issues that depended on it "
        f"no longer wait on it.{_retired_text(retired)}"), kind="notice")
    return None


# --------------------------------------------------------------------------
# The run phase
# --------------------------------------------------------------------------

def _withdraw_stale(ctx: runs.RunStepContext, sha: Optional[str]) -> None:
    """A delivery step reserved for an older SHA and not yet claimed never runs: publishing or
    deploying a revision the run has moved past is an external effect nobody wants."""
    for action in ctx.conn.execute(
            "SELECT * FROM epic_run_actions WHERE run_id = ? AND status = 'reserved' AND kind IN "
            "('publish', 'deploy', 'smoke', 'verify', 'closeout') AND expected_head IS NOT ? ORDER BY id", (ctx.run_id, sha)):
        if action["kind"] == "verify" and not is_final_check(action["kind"], action["action_key"]):
            continue
        reason = f"stale: reserved for {action['expected_head']} but the run is at {sha}"
        if ctx.conn.execute("UPDATE epic_run_actions SET status = 'rejected', reason = ?, settled_at = ? "
                            "WHERE id = ? AND status = 'reserved'", (reason, ctx.now, action["id"])).rowcount:
            ctx.event("action_rejected", {"kind": action["kind"], "reason": reason, "withdrawn": True},
                      action_id=action["id"])
            ctx.result.rejected.append(action["id"])


def delivery_phase(ctx: runs.RunStepContext) -> None:
    """The run-level delivery state machine (see the module doc)."""
    _ask_closed_elsewhere(ctx)
    _withdraw_stale(ctx, ctx.run["expected_head"])
    sha, snapshot = ctx.run["expected_head"], get_snapshot(ctx.conn, ctx.run_id)
    if sha and snapshot is not None:
        _check_elsewhere(ctx, sha, snapshot)
    if not sha or snapshot is None or publish_blockers(ctx.conn, ctx.run):
        return
    if missing_evidence(ctx.conn, ctx.run, snapshot.digest) and not _final_check(ctx, sha, snapshot):
        return
    issues = [r["issue_id"] for r in required_issues(ctx.conn, ctx.run_id)]
    terms, repo = _terms(ctx.run), _repo_terms(ctx.run)
    published = _step(ctx, PUBLISH_KIND, sha, snapshot.digest, lambda: {
        "ref": delivery_ref(ctx.run), "fork_branch": repo.get("fork_branch"), "repo": _repo_path(ctx.run),
        "fork_identity": repo.get("identity") or (terms.get("beads") or {}).get("fork_url"),
        "publish_branch": repo.get("publish_branch"),
        "epic_id": ctx.run["epic_id"], "title": f"{ctx.run['epic_id']}: {terms.get('epic_title') or 'epic run'}",
        "issues": issues, "follow_ups": [f["beads_id"] or f["discovery_id"] for f in _follow_ups(ctx.conn, ctx.run_id)]})
    if published is None:
        return
    if not _has_event(ctx, "run_published", published["id"]):
        result = runs.action_result(published)
        ctx.event("run_published", {"sha": sha, "published_ref": result.get("published_ref"),
                                    "pr_url": result.get("pr_url")}, action_id=published["id"])
    deployed = smoked = None
    if deploy_granted(ctx.run):
        target = staging_target(ctx.run)
        if not target:
            return  # confirmation refuses a grant without a target; nothing to deploy to
        holder = staging_holder(ctx.conn, target, ctx.run_id)
        if holder is not None and not _rounds(ctx.conn, ctx.run_id, DEPLOY_KIND, sha):
            _once(ctx, "staging_target_held", {"target": target, "holder": holder})
            return
        deployed = _step(ctx, DEPLOY_KIND, sha, snapshot.digest,
                            lambda: {"staging_target": target, "repo": _repo_path(ctx.run)})
        if deployed is None:
            return
        if not _has_event(ctx, "run_deployed", deployed["id"]):
            ctx.event("run_deployed", {"sha": sha, "staging_target": target,
                                       "operation_id": runs.operation_id(ctx.run_id, deployed["action_key"])},
                      action_id=deployed["id"])
        probes = criteria(ctx.run, "staging", issues)
        # Always smoked, probes or not: the smoker also runs the target's own health and smoke checks.
        smoked = _step(ctx, SMOKE_KIND, sha, snapshot.digest, lambda: {"staging_target": target, "probes": probes})
        if smoked is None or not _smoke_passed(ctx, sha, smoked):
            return
    observations = _observations(ctx, sha, issues)
    if observations is None:
        return
    if ctx.conn.execute(
            f"SELECT 1 FROM epic_run_actions WHERE run_id = ? AND kind != 'observe' AND status IN "
            f"({','.join('?' * len(_OUTSTANDING))}) LIMIT 1", (ctx.run_id, *_OUTSTANDING)).fetchone():
        return  # e.g. a Beads close still running: the run ends only once nothing is outstanding
    # The last step: remove the run's checkouts and wt/ branches and tidy its Beads lines (dkt.55).
    closed_out = _step(ctx, CLOSEOUT_KIND, sha, snapshot.digest,
                       lambda: closeout.closeout_inputs(ctx.conn, ctx.run, _repo_path(ctx.run)))
    if closed_out is None:
        return
    _deliver(ctx, sha, published, deployed, smoked, observations, closed_out)


# --------------------------------------------------------------------------
# The final combined check (executor side, outside the board lock)
# --------------------------------------------------------------------------

def _final_check_verdict(inputs: dict, run_id: str, attempt: int) -> dict:
    from hermes_cli.kanban_run_integrate import _git_dir
    from hermes_cli.kanban_run_verify import _changed_frozen_file, _plan, _run_checks
    sha, snapshot_path = str(inputs.get("sha") or ""), inputs.get("snapshot")
    if not (sha and snapshot_path and inputs.get("probe_digest")):
        raise VerifyContextError("the final check is missing its revision or snapshot")
    snapshot = Snapshot(Path(snapshot_path), str(inputs["probe_digest"]))
    if not verify_snapshot(snapshot):
        raise VerifyContextError("the run's snapshot no longer matches its digest")
    commands, frozen, _ = _plan(snapshot.path, None)
    probes: list[dict] = []
    for issue in inputs.get("issues") or []:
        probes.extend(p for p in _plan(snapshot.path, issue)[2] if p not in probes)
    if not commands and not probes:
        raise VerifyContextError("the snapshot names no check commands and no checkout probe")
    git_dir = _git_dir(inputs)
    default_root = run_dir(inputs.get("board_root") or ".", run_id) / "final-check"
    config = load_context_config(default_image=inputs.get("image"), default_root=default_root)
    work = config.root / f"final-{sha[:12]}-{attempt}-{uuid.uuid4().hex[:6]}"
    verdict = {"sha": sha, "candidate_sha": sha, "probe_digest": snapshot.digest,
               "issues": list(inputs.get("issues") or []), "checks": {}, "outputs": {}, "probes": []}
    try:
        clone = make_clone(git_dir, work / "clone", (sha,))
        host_git(clone, "checkout", "-q", "--detach", sha)
        changed = _changed_frozen_file(clone, snapshot.path, frozen)
        if changed is not None:
            return {**verdict, "passed": False, "failed": f"frozen check file {changed}",
                    "reason": f"the integrated revision changed {changed}, a check file frozen from the base"}
        with open_context(config, clone, label=f"final-{sha[:12]}") as context:
            context.preflight()
            return _run_checks(clone, verdict, run_id, commands, probes, context)
    finally:
        shutil.rmtree(work, ignore_errors=True)


def run_final_check(inputs: dict, *, run_id: str, attempt: int = 1) -> tuple[str, dict, Optional[str]]:
    """The check commands and every required issue's checkout probes on the integrated SHA:
    ``(outcome, verdict, reason)``. ``failed`` means the check could not run."""
    try:
        verdict = _final_check_verdict(inputs, run_id, attempt)
    except VerifyContextError as exc:
        return "failed", {"error": str(exc)}, f"the final check could not run: {exc}"
    return "succeeded", verdict, None if verdict["passed"] else verdict["reason"]


def install() -> None:
    """Register the run phase, the incomplete-run phase (hermes-agent-dkt.24), the answer consumers
    for delivery's questions and the receipt (idempotent)."""
    from hermes_cli import kanban_run_receipt
    from hermes_cli.kanban_epic_run_chat import register_answer_consumer, register_non_blocking, register_reask
    from hermes_cli.kanban_run_incomplete import install as install_incomplete
    install_incomplete()
    from hermes_cli.kanban_run_phases import PHASE_ORDER
    runs.register_run_phase(PHASE_NAME, delivery_phase, order=PHASE_ORDER[PHASE_NAME])
    register_answer_consumer(CLOSED_ELSEWHERE_PREFIX, consume_closed_elsewhere)
    register_answer_consumer(DELIVERY_BLOCKED_PREFIX, retry.grant_retry)
    register_answer_consumer(FINAL_CHECK_FAILED_PREFIX, retry.grant_retry)
    register_answer_consumer(VERIFY_ELSEWHERE_FAILED_PREFIX, consume_verify_elsewhere_failed)
    register_answer_consumer(drop.INTEGRATED_BEFORE_DROP_PREFIX, drop.consume_integrated_before_drop)
    register_non_blocking(OBSERVATION_PREFIX, "run_delivery reads the answer: yes confirms the observation for "
                                              "that SHA; anything else leaves delivery open. Its kind never "
                                              "blocks publication.")
    register_reask(OBSERVATION_PREFIX, request_observation_recheck)
    kanban_run_receipt.install()
    closeout.install()  # after the receipt: the epic question follows it (dkt.55)
    from hermes_cli import kanban_run_end_cleanup
    kanban_run_end_cleanup.install()  # every other run end cleans up the same way (dkt.66)


__all__ = [
    "CLOSEOUT_KIND", "DELIVERED", "DELIVERED_EVENT", "DEPLOY_KIND", "DROPPED", "ELSEWHERE_CHECK_PREFIX",
    "FINAL_CHECK_PREFIX", "MAX_ROUNDS", "OBSERVATION_KIND", "OBSERVATION_RECHECK_EVENT", "PUBLISH_KIND",
    "SMOKE_KIND", "VERIFY_ELSEWHERE", "consume_closed_elsewhere", "consume_verify_elsewhere_failed", "criteria",
    "delivery_phase", "delivery_ref", "deploy_granted", "drop_requirement", "install", "is_final_check",
    "missing_evidence", "publish_blockers", "register_delivered_hook", "request_observation_recheck",
    "required_issues", "run_final_check", "staging_holder", "staging_target", "step_key",
    "unregister_delivered_hook", "verified_elsewhere",
]
