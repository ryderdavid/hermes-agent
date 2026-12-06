"""Releasing dependants on verified integration, and an idempotent Beads close
(beads-epic-runner Decisions 6 and 8; hermes-agent-dkt.22, task 4.2).

**Readiness.** Inside a run, an issue is satisfied for dependency purposes once its commit is
integrated: its requirement row has an ``integrated_sha`` (recorded only by
:func:`~hermes_cli.kanban_run_handoff.integrate_in_txn`, after the combined checks and the issue's
checkout probes passed) and that SHA is in the run's current ``expected_head``. A card being done
is not enough. The prerequisites of an issue are the run's recorded Beads ``depends_on`` (from the
kickoff terms, ``terms["required"][*]["depends_on"]``) that are in the run's required set, plus the
issues of any parent cards of the same run. Repair rows (``repair_of`` set) are never counted: the
original issue is the unit, and a repair card waits on its original's prerequisites. A requirement
dropped from the required set (the closed-elsewhere "drop" answer) is no prerequisite: it will never
be integrated, so its dependants stop waiting on it, and status names it (hermes-agent-dkt.48). A
requirement answered "verify" (``verify_elsewhere``) is never integrated either: it is met once a
passing final combined check named it on a revision the head contains
(:func:`~hermes_cli.kanban_run_delivery.verified_elsewhere`; delivery runs an early check of it while
a dependant waits), and not before (hermes-agent-dkt.50).

"In the current head" is read from the run's own records first. Every head move records
``head_moved`` with the head it moved ``from``. An integration's move, or one whose caller vouched
that the new head contains the old (``contains_from``), is a known ancestry link; walking those
links back from ``expected_head`` gives every SHA the head is known to contain. Any other move (for
example a head reset to resolve an ``integration_held`` question) is recorded but not trusted, so
the records cannot say whether an earlier integration survived it. Only then does readiness ask Git,
read-only: ``git merge-base --is-ancestor <integrated sha> <head>`` in the run's repository
(hermes-agent-dkt.47). When Git cannot answer, dependants wait (fail closed). The checkout of a
dependant (2.6) checks real Git ancestry again before its first write.

The board agrees with this:

* the ``run_release`` phase links each prerequisite's card to its dependant's card (a board parent
  link), so the card graph carries the Beads dependencies, and holds a dependant's card in
  ``todo`` while any prerequisite is unmet (``dependency_wait``);
* ``kanban_db.recompute_ready`` promotes a run card only when, besides its parents being done,
  :func:`unmet_for_task` is empty;
* the run-card admission check (``kanban_run_admission.check_claim``) refuses a claim with reason
  ``dependency`` while a prerequisite is unmet.

**Closing the Beads issue.** After an integration, the run reserves one ``close`` executor action
for the original issue (from the integrated hook, and again from the phase until a close succeeds),
under the key ``close:issue:<round>:<issue>`` with no expected head, so moving the head never
discards it. It is reserved only once the issue's checkout criteria have accepted evidence on the
integrated revision: an accepted ``integrate`` action for that issue whose result is ``integrated``
at exactly the recorded ``integrated_sha``, with every recorded probe passed. The reason cites the
integrated SHA. The executor (:mod:`gateway.epic_run_beads_close`) reads the issue first and never
closes a closed issue; an unknown close is settled by reading the issue's status. A close that did
not take is tried again under the next round after a back-off.
"""

from __future__ import annotations

import sqlite3
import subprocess
from pathlib import Path
from typing import Optional

from hermes_cli import kanban_epic_runs as runs

PHASE_NAME = "run_release"
HOOK_NAME = "release_dependants"
CLOSE_KIND = "close"
CLOSE_KEY_PREFIX = "close:issue:"
CLOSE_EVENT = "beads_closed"
RELEASED_EVENT = "dependants_released"
LINKED_EVENT = "dependency_linked"
CLOSE_RETRY_SECONDS = 60
CLOSE_RETRY_MAX_SECONDS = 600
WAIT_REASON = "prerequisite_not_integrated"

_OUTSTANDING = ("reserved", "running", "finished", "unknown")


def close_key(issue_id: str, round_: int) -> str:
    return f"{CLOSE_KEY_PREFIX}{int(round_)}:{issue_id}"


# --------------------------------------------------------------------------
# Readiness (board reads only)
# --------------------------------------------------------------------------

def recorded_depends_on(run: sqlite3.Row) -> dict[str, list[str]]:
    """The Beads ``blocks`` dependencies kickoff recorded per required issue."""
    terms = runs._loads(run["terms"]) or {}
    required = terms.get("required") if isinstance(terms, dict) else None
    out: dict[str, list[str]] = {}
    for row in required if isinstance(required, list) else []:
        if isinstance(row, dict) and row.get("issue_id"):
            deps = row.get("depends_on") if isinstance(row.get("depends_on"), list) else []
            out[str(row["issue_id"])] = [str(d) for d in deps if d]
    return out


def _required_rows(conn: sqlite3.Connection, run_id: str) -> dict[str, sqlite3.Row]:
    """The run's required issues (no repair rows), by issue ID."""
    return {r["issue_id"]: r for r in conn.execute(
        "SELECT issue_id, task_id, integrated_sha, status FROM epic_run_requirements "
        "WHERE run_id = ? AND repair_of IS NULL ORDER BY id", (run_id,),
    ).fetchall()}


def head_lineage(conn: sqlite3.Connection, run: sqlite3.Row) -> list[str]:
    """SHAs the run's records show its ``expected_head`` contains, newest first: the head, then
    each ``from`` reachable through known ancestry links. A ``head_moved`` without
    ``contains_from: false`` (an integration's move) is a link; a link recorded once stays true,
    because a commit's ancestry never changes, so a head reset back to an older SHA keeps that SHA's
    own lineage and loses what came after it."""
    links: dict[str, list[str]] = {}
    for event in conn.execute(
        "SELECT payload FROM epic_run_events WHERE run_id = ? AND kind = 'head_moved' ORDER BY id",
        (run["id"],),
    ):
        payload = runs._loads(event["payload"]) or {}
        if (isinstance(payload, dict) and payload.get("expected_head") and payload.get("from")
                and payload.get("contains_from", True) is True):
            links.setdefault(str(payload["expected_head"]), []).append(str(payload["from"]))
    chain, todo = [], [run["expected_head"]]
    while todo:
        sha = todo.pop(0)
        if sha and sha not in chain:
            chain.append(sha)
            todo.extend(links.get(sha, []))
    return chain


def _git_contains(run: sqlite3.Row, sha: str) -> bool:
    """Read-only Git fallback: the run's repository says its ``expected_head`` contains ``sha``.
    False whenever Git cannot say so (no repository, unknown commit, error)."""
    from hermes_cli import kanban_db_workspace as kbw
    from hermes_cli.kanban_run_integrate import _repo_path
    repo, head = _repo_path(run), run["expected_head"]
    if not repo or not head or not Path(repo).is_dir():
        return False
    try:
        found = kbw._git(Path(repo), "merge-base", "--is-ancestor", sha, str(head), timeout=30)
    except (OSError, subprocess.SubprocessError):
        return False
    return found.returncode == 0


def in_head(run: sqlite3.Row, sha: str, lineage: list[str]) -> bool:
    """``sha`` is in the run's current head: in the recorded ``lineage``, else by Git ancestry when the
    records cannot say. A SHA Git confirms is added to ``lineage``, so one readiness pass asks once."""
    if sha in lineage:
        return True
    if _git_contains(run, sha):
        lineage.append(sha)
        return True
    return False


def prerequisites(conn: sqlite3.Connection, run: sqlite3.Row, issue_id: str,
                  rows: Optional[dict[str, sqlite3.Row]] = None) -> list[str]:
    """The required issues ``issue_id`` waits on: recorded ``depends_on`` in the required set, plus
    the issues of its card's parent cards in the same run (repairs counted as their original).
    Dropped requirements are not in the required set (:func:`dropped_prerequisites`)."""
    from hermes_cli import kanban_db as kb
    rows = _required_rows(conn, run["id"]) if rows is None else rows
    rows = {k: r for k, r in rows.items() if r["status"] != _dropped()}
    deps = {d for d in recorded_depends_on(run).get(issue_id, []) if d in rows}
    own = rows.get(issue_id)
    if own is not None and own["task_id"]:
        parents = kb.parent_ids(conn, own["task_id"])
        if parents:
            deps.update(r[0] for r in conn.execute(
                "SELECT COALESCE(repair_of, issue_id) FROM epic_run_requirements "
                f"WHERE run_id = ? AND task_id IN ({','.join('?' * len(parents))})", (run["id"], *parents)))
    deps.discard(issue_id)
    return sorted(d for d in deps if d in rows)


def _dropped() -> str:
    from hermes_cli.kanban_run_delivery import DROPPED
    return DROPPED


def dropped_prerequisites(conn: sqlite3.Connection, run: sqlite3.Row, issue_id: str) -> list[str]:
    """The recorded ``depends_on`` of ``issue_id`` that were dropped from the required set, so it no
    longer waits on them."""
    dropped = {r["issue_id"] for r in _required_rows(conn, run["id"]).values() if r["status"] == _dropped()}
    return sorted(d for d in recorded_depends_on(run).get(issue_id, []) if d in dropped)


def _verify_elsewhere() -> str:
    from hermes_cli.kanban_run_delivery import VERIFY_ELSEWHERE
    return VERIFY_ELSEWHERE


def _verified_unmet(conn: sqlite3.Connection, run: sqlite3.Row, dep: str, lineage: list[str]) -> Optional[str]:
    """Why a verify-elsewhere prerequisite is unmet, or None once its verification passed in the head."""
    from hermes_cli.kanban_run_delivery import verified_elsewhere
    shas = verified_elsewhere(conn, run, dep)
    if not shas:
        return f"{dep} was closed outside the run and its verification has not passed yet"
    if any(in_head(run, sha, lineage) for sha in shas):
        return None
    return (f"the run's head {str(run['expected_head'])[:12]} does not contain the revision {shas[0][:12]} "
            f"{dep} was verified on")


def _blocked(conn: sqlite3.Connection, run_id: str, issue_id: str) -> Optional[str]:
    """``parked`` when the issue's card, or a repair card of it, is parked (hermes-agent-dkt.24),
    ``blocked`` when it is blocked waiting on the owner for another reason (hermes-agent-dkt.68),
    else None."""
    if conn.execute(
        "SELECT 1 FROM epic_run_requirements r JOIN tasks t ON t.id = r.task_id WHERE r.run_id = ? "
        "AND COALESCE(r.repair_of, r.issue_id) = ? AND t.status = 'blocked' LIMIT 1", (run_id, issue_id),
    ).fetchone() is None:
        return None
    from hermes_cli.kanban_run_incomplete import issue_block
    entry = issue_block(conn, run_id, issue_id)
    return None if entry is None else ("parked" if entry["parked"] else "blocked")


def unmet(conn: sqlite3.Connection, run: sqlite3.Row, issue_id: str, *,
          rows: Optional[dict[str, sqlite3.Row]] = None, lineage: Optional[list[str]] = None) -> list[str]:
    """Why ``issue_id`` is not ready, one line per unmet prerequisite; empty when it is ready. A
    parked prerequisite reads ``parked <id>``, so callers show "waiting on parked <id>"; one blocked
    waiting on the owner for another reason reads ``blocked <id>``."""
    rows = _required_rows(conn, run["id"]) if rows is None else rows
    lineage = head_lineage(conn, run) if lineage is None else lineage
    waiting = []
    for dep in prerequisites(conn, run, issue_id, rows):
        sha = rows[dep]["integrated_sha"]
        if not sha and rows[dep]["status"] == _verify_elsewhere():
            why = _verified_unmet(conn, run, dep, lineage)
            waiting.extend([why] if why else [])
        elif not sha:
            held = _blocked(conn, run["id"], dep)
            waiting.append(f"{held} {dep}" if held else f"{dep} is not integrated yet")
        elif not in_head(run, sha, lineage):
            waiting.append(f"the run's head {str(run['expected_head'])[:12]} does not contain "
                           f"{dep}'s integration {sha[:12]}")
    return waiting


def readiness(conn: sqlite3.Connection, run_id: str) -> dict[str, dict]:
    """Per required issue: ``ready`` and ``waiting_on`` (plain words). Read-only."""
    run = runs.get_run(conn, run_id)
    if run is None:
        raise ValueError(f"no such run {run_id}")
    rows, lineage = _required_rows(conn, run_id), head_lineage(conn, run)
    out = {}
    for issue_id in rows:
        waiting = unmet(conn, run, issue_id, rows=rows, lineage=lineage)
        out[issue_id] = {"ready": not waiting, "waiting_on": waiting}
    return out


def unmet_for_task(conn: sqlite3.Connection, task_id: str) -> list[str]:
    """:func:`unmet` for a run card (a repair card waits on its original's prerequisites); empty for
    any other card, and on a board without run tables."""
    try:
        member = conn.execute(
            "SELECT run_id, COALESCE(repair_of, issue_id) AS issue_id FROM epic_run_requirements "
            "WHERE task_id = ? ORDER BY id DESC LIMIT 1", (str(task_id),),
        ).fetchone()
    except sqlite3.OperationalError as exc:
        if "no such table" in str(exc) or "no such column" in str(exc):
            return []
        raise
    if member is None:
        return []
    run = runs.get_run(conn, member["run_id"])
    if run is None or run["ended_at"] is not None:
        return []
    return unmet(conn, run, member["issue_id"])


# --------------------------------------------------------------------------
# Evidence and the close action
# --------------------------------------------------------------------------

def integration_evidence(conn: sqlite3.Connection, run_id: str, issue_id: str,
                         integrated_sha: Optional[str]) -> Optional[dict]:
    """The accepted evidence that ``issue_id``'s checkout criteria passed on ``integrated_sha``: the
    accepted ``integrate`` action for the issue whose result is ``integrated`` at that SHA, with
    every recorded probe passed. None when there is no such evidence."""
    from hermes_cli.kanban_run_integrate import INTEGRATE_KIND, INTEGRATED, _result
    if not integrated_sha:
        return None
    for action in conn.execute(
        "SELECT * FROM epic_run_actions WHERE run_id = ? AND kind = ? AND status = 'accepted' "
        "AND outcome = 'succeeded' ORDER BY id DESC", (run_id, INTEGRATE_KIND),
    ).fetchall():
        inputs, result = runs.action_inputs(action), _result(action)
        if inputs.get("issue_id") != issue_id or result.get("status") != INTEGRATED:
            continue
        if result.get("new_sha") != integrated_sha:
            continue
        probes = result.get("probes") if isinstance(result.get("probes"), list) else []
        if any(not isinstance(p, dict) or p.get("passed") is not True for p in probes):
            return None
        return {"integrate_action": action["id"], "integrated_sha": integrated_sha, "ref": inputs.get("ref"),
                "probe_digest": inputs.get("probe_digest"),
                "criteria": [p.get("criterion") for p in probes], "recovered": bool(result.get("recovered"))}
    return None


def close_rounds(conn: sqlite3.Connection, run_id: str, issue_id: str) -> list[sqlite3.Row]:
    """Every close action for one issue of a run, oldest first."""
    rows = conn.execute(
        "SELECT * FROM epic_run_actions WHERE run_id = ? AND kind = ? AND action_key LIKE ? ORDER BY id",
        (run_id, CLOSE_KIND, CLOSE_KEY_PREFIX + "%"),
    ).fetchall()
    return [r for r in rows if runs.action_inputs(r).get("issue_id") == issue_id]


def _closed(action: sqlite3.Row) -> bool:
    return action["status"] == "accepted" and action["outcome"] == "succeeded"


def close_state(conn: sqlite3.Connection, run_id: str, issue_id: str) -> str:
    """``closed``, ``closing``, ``not_closed`` (a round did not take) or ``none``."""
    rounds = close_rounds(conn, run_id, issue_id)
    if not rounds:
        return "none"
    if any(_closed(r) for r in rounds):
        return "closed"
    return "closing" if rounds[-1]["status"] in _OUTSTANDING else "not_closed"


def _due(ctx: runs.RunStepContext, rounds: list[sqlite3.Row]) -> bool:
    if not rounds:
        return True
    if any(_closed(r) for r in rounds) or rounds[-1]["status"] in _OUTSTANDING:
        return False
    wait = min(CLOSE_RETRY_SECONDS * 2 ** (len(rounds) - 1), CLOSE_RETRY_MAX_SECONDS)
    return ctx.now >= (rounds[-1]["settled_at"] or 0) + wait


def run_spec_change(run: sqlite3.Row) -> Optional[str]:
    """The name of the OpenSpec change folder the run started from (its proposal snapshot), else None."""
    from hermes_cli.kanban_epic_run_beads_claims import _terms
    terms, _ = _terms(run)
    snapshot = terms.get("snapshot") if isinstance(terms.get("snapshot"), dict) else {}
    change_dir = snapshot.get("change_dir")
    if not isinstance(change_dir, str) or not change_dir.strip():
        return None
    return Path(change_dir.rstrip("/")).name or None


def _close_reason(run_id: str, issue_id: str, evidence: dict, change: Optional[str] = None) -> str:
    """The Beads close reason. It ends with ``spec: <change>`` so the close names its OpenSpec change
    (OpenSpec change spec-linked-bead-closes)."""
    criteria = [c for c in evidence.get("criteria") or [] if c]
    passed = (f"its checkout criteria ({'; '.join(criteria)}) passed" if criteria
              else "its checks and checkout criteria passed")
    reason = (f"Integrated by Hermes epic run {run_id} at {evidence['integrated_sha']}"
              f"{' on ' + str(evidence['ref']) if evidence.get('ref') else ''}; {passed} on that revision.")
    return f"{reason} spec: {change}" if change else reason


def reserve_close(ctx: runs.RunStepContext, issue_id: str, *, lineage: Optional[list[str]] = None) -> Optional[int]:
    """Reserve the next ``close`` round for an integrated issue when one is due and its evidence is
    accepted; return the action ID, else None."""
    from hermes_cli.kanban_epic_run_beads_claims import _repo_path, run_actor
    row = _required_rows(ctx.conn, ctx.run_id).get(issue_id)
    if row is None or not row["integrated_sha"]:
        return None
    rounds = close_rounds(ctx.conn, ctx.run_id, issue_id)
    if not _due(ctx, rounds):
        return None
    from hermes_cli.kanban_run_store_outage import beads_writes_blocked
    if beads_writes_blocked(ctx.conn, ctx.run_id):
        return None  # a Beads outage, or an unknown Beads write: reconcile first (bead 1.8)
    lineage = head_lineage(ctx.conn, ctx.run) if lineage is None else lineage
    if not in_head(ctx.run, row["integrated_sha"], lineage):
        return None
    evidence = integration_evidence(ctx.conn, ctx.run_id, issue_id, row["integrated_sha"])
    if evidence is None:
        return None
    round_ = len(rounds) + 1
    return ctx.reserve(
        CLOSE_KIND,
        inputs={"issue_id": issue_id, "task_id": row["task_id"], "actor": run_actor(ctx.run),
                "repo_path": _repo_path(ctx.run), "integrated_sha": row["integrated_sha"],
                "reason": _close_reason(ctx.run_id, issue_id, evidence, run_spec_change(ctx.run)), "evidence": evidence, "round": round_},
        expected_head=None,
        key=close_key(issue_id, round_),
    )


def on_close_accepted(ctx: runs.RunStepContext, action: sqlite3.Row) -> None:
    """``on_accept`` for ``close``: one ``beads_closed`` run event per settled round."""
    inputs, result = runs.action_inputs(action), runs.action_result(action)
    observed = result.get("observation") if isinstance(result.get("observation"), dict) else {}
    ctx.event(CLOSE_EVENT, {
        "issue_id": inputs.get("issue_id"), "integrated_sha": inputs.get("integrated_sha"),
        "closed": action["outcome"] == "succeeded",
        "found_existing": bool(result.get("found_existing") or observed.get("found_existing")),
        "recovered": bool(observed), "reason": action["reason"],
    }, action_id=action["id"])


# --------------------------------------------------------------------------
# The run phase and the integrated hook
# --------------------------------------------------------------------------

def _link(ctx: runs.RunStepContext, parent_id: str, child_id: str) -> None:
    """A board parent link from a prerequisite's card to its dependant's card, inside the run
    step's transaction (``kanban_db.link_tasks`` opens its own)."""
    from hermes_cli import kanban_db as kb
    conn = ctx.conn
    if conn.execute("SELECT 1 FROM task_links WHERE parent_id = ? AND child_id = ?",
                    (parent_id, child_id)).fetchone():
        return
    if kb._task_status(conn, child_id) == "running" or kb._would_cycle(conn, parent_id, child_id):
        return  # a running card is not gated retroactively; admission held it until now
    kb._link(conn, parent_id, child_id)
    kb._append_event(conn, child_id, "linked", {"parent": parent_id, "child": child_id})
    ctx.event(LINKED_EVENT, {"parent_task": parent_id, "child_task": child_id})


def _hold(ctx: runs.RunStepContext, task_id: str, waiting: list[str]) -> None:
    """Keep a dependant's card in ``todo`` while a prerequisite is unmet."""
    from hermes_cli import kanban_db as kb
    if ctx.conn.execute("UPDATE tasks SET status = 'todo' WHERE id = ? AND status = 'ready'",
                        (task_id,)).rowcount == 1:
        kb._append_event(ctx.conn, task_id, "dependency_wait",
                         {"reason": WAIT_REASON, "demoted": True, "waiting_on": waiting})


def release_phase(ctx: runs.RunStepContext) -> None:
    """Carry the Beads dependencies onto the card graph, hold unmet dependants, and reserve the
    Beads close of every integrated issue not yet closed."""
    rows = _required_rows(ctx.conn, ctx.run_id)
    lineage = head_lineage(ctx.conn, ctx.run)
    deps = recorded_depends_on(ctx.run)
    for issue_id, row in rows.items():
        if row["task_id"]:
            for dep in deps.get(issue_id, []):
                parent = rows.get(dep)
                if parent is not None and parent["task_id"]:
                    _link(ctx, parent["task_id"], row["task_id"])
            waiting = unmet(ctx.conn, ctx.run, issue_id, rows=rows, lineage=lineage)
            if waiting:
                _hold(ctx, row["task_id"], waiting)
        if row["integrated_sha"]:
            reserve_close(ctx, issue_id, lineage=lineage)


def on_integrated(ctx: runs.RunStepContext, handoff: sqlite3.Row, integrated_sha: str) -> None:
    """The integrated hook (:func:`hermes_cli.kanban_run_integrate.register_integrated_hook`): the
    card is done; name the dependants this releases and reserve the original issue's close."""
    member = ctx.conn.execute(
        "SELECT COALESCE(repair_of, issue_id) AS issue_id FROM epic_run_requirements "
        "WHERE run_id = ? AND task_id = ? ORDER BY id DESC LIMIT 1", (ctx.run_id, handoff["task_id"]),
    ).fetchone()
    if member is None:
        return
    issue_id = member["issue_id"]
    rows, lineage = _required_rows(ctx.conn, ctx.run_id), head_lineage(ctx.conn, ctx.run)
    released = [d for d in rows if issue_id in prerequisites(ctx.conn, ctx.run, d, rows)
                and not unmet(ctx.conn, ctx.run, d, rows=rows, lineage=lineage)]
    if released and not ctx.conn.execute(
        "SELECT 1 FROM epic_run_events WHERE run_id = ? AND kind = ? AND payload LIKE ? LIMIT 1",
        (ctx.run_id, RELEASED_EVENT, f'%"integrated_sha":"{integrated_sha}"%'),
    ).fetchone():
        ctx.event(RELEASED_EVENT, {"issue_id": issue_id, "integrated_sha": integrated_sha, "dependants": released})
    reserve_close(ctx, issue_id, lineage=lineage)


def install() -> None:
    """Register the release phase, the ``close`` result rule and the integrated hook (idempotent)."""
    from hermes_cli.kanban_run_integrate import register_integrated_hook
    from hermes_cli.kanban_run_phases import PHASE_ORDER
    runs.register_run_phase(PHASE_NAME, release_phase, order=PHASE_ORDER[PHASE_NAME])
    runs.register_action_rules(CLOSE_KIND, on_accept=on_close_accepted)
    register_integrated_hook(HOOK_NAME, on_integrated)


__all__ = [
    "CLOSE_EVENT",
    "CLOSE_KIND",
    "close_key",
    "close_rounds",
    "close_state",
    "dropped_prerequisites",
    "head_lineage",
    "in_head",
    "install",
    "integration_evidence",
    "on_integrated",
    "prerequisites",
    "readiness",
    "recorded_depends_on",
    "release_phase",
    "reserve_close",
    "unmet",
    "unmet_for_task",
]
