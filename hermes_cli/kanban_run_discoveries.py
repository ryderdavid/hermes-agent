"""Discovery rules inside the confirmed scope (beads-epic-runner Decision 12; hermes-agent-dkt.19,
task 3.4).

A worker reports discoveries in its run handoff (:mod:`hermes_cli.kanban_run_handoff`), each with
an item ID ``<handoff_id>.dN``. The ``run_discoveries`` run phase processes the discoveries of every
handoff the runner has stamped (or settled since), one row of ``epic_run_discoveries`` per item,
keyed by the discovery ID ``<handoff_id>:<item_id>``:

* **Under an existing criterion** (``criterion``): the item names a criterion of the confirmed
  required set (its ID, ``#cN`` for the discovering issue's own, or its exact text). It stays under
  that criterion and that issue's budget: no requirement, run card or budget is created. It is filed
  as a Beads child of the criterion's issue, and the discovering issue depends on it.
* **A new obligation** (``obligation``): the item seems required (``required``) or names a criterion
  the confirmed terms do not have. It becomes one durable question for the owner (key
  ``discovery:<discovery id>``); the required set never grows by itself. The owner's answer goes
  through a confirmed term change (:mod:`hermes_cli.kanban_run_scope`, hermes-agent-dkt.45): once
  confirmed, the item is filed under the epic and its issue joins the required set; declined, it is
  filed as a follow-up.
* **An existing issue** (``existing``): the item names a Beads issue it matches. It is recorded,
  and nothing is filed.
* **A follow-up** (``follow_up``): anything else. It is filed as a Beads child of the epic and
  blocks nothing.

The row is written before anything is filed, in the run step's transaction. Filing is an executor
``file`` action under the key ``file:<discovery id>:<round>``, with no expected head, run only while
the run's Beads check is healthy. The filed issue carries the discovery ID in its external reference
(:mod:`hermes_cli.beads_discoveries`), and the executor looks it up by that reference before it
creates anything. A filing interrupted by a restart is held unknown and settled by the same lookup,
so a crash right after filing files nothing new. A filing that did not take is tried again under the
next round after a back-off.

:func:`unsettled_discoveries` is the seam for closeout: discoveries are processed before it.
"""

from __future__ import annotations

import json
import re
import sqlite3
from typing import Optional

from hermes_cli import kanban_epic_runs as runs

PHASE_NAME = "run_discoveries"
FILE_KIND = "file"
KEY_PREFIX = "file:"
FILE_RETRY_SECONDS = 60
FILE_RETRY_MAX_SECONDS = 600

CRITERION = "criterion"
OBLIGATION = "obligation"
FOLLOW_UP = "follow_up"
EXISTING = "existing"

RECORDED = "recorded"
FILED = "filed"
ASKED = "asked"
MATCHED = "matched"

QUESTION_KIND = "new_obligation"
QUESTION_PREFIX = "discovery:"
# Handoffs whose discoveries are processed: the runner stamped them, or settled them since, or
# parked their card on a blocking discovery (hermes_cli.kanban_run_blocked).
_PROCESSED_HANDOFFS = ("stamped", "accepted", "rejected", "integrated", "blocked", "resumed")
_OUTSTANDING = ("reserved", "running", "finished", "unknown")
_RELATIVE_CRITERION = re.compile(r"^#?c(\d+)$", re.IGNORECASE)
_TITLE_LIMIT = 120


def discovery_id(handoff_id: str, item_id: str) -> str:
    return f"{handoff_id}:{item_id}"


def file_key(did: str, round_: int) -> str:
    return f"{KEY_PREFIX}{did}:{int(round_)}"


def _terms(run: sqlite3.Row) -> dict:
    terms = runs._loads(run["terms"]) or {}
    return terms if isinstance(terms, dict) else {}


def confirmed_criteria(run: sqlite3.Row) -> list[dict]:
    """``[{"id", "issue_id", "text"}]`` for every criterion of the run's confirmed required set."""
    out = []
    for req in _terms(run).get("required") or []:
        if not isinstance(req, dict):
            continue
        for crit in req.get("criteria") or []:
            if isinstance(crit, dict) and crit.get("id"):
                out.append({"id": str(crit["id"]), "issue_id": str(req.get("issue_id") or ""),
                            "text": str(crit.get("text") or "")})
    return out


def _match_criterion(named: str, issue_id: Optional[str], criteria: list[dict]) -> Optional[dict]:
    named = named.strip()
    relative = _RELATIVE_CRITERION.match(named)
    if relative and issue_id:
        named = f"{issue_id}#c{int(relative.group(1))}"
    for crit in criteria:
        if crit["id"] == named:
            return crit
    folded = named.casefold()
    by_text = [c for c in criteria if c["text"].strip().casefold() == folded]
    # The discovering issue's own criterion first when the same text appears twice.
    by_text.sort(key=lambda c: c["issue_id"] != issue_id)
    return by_text[0] if by_text else None


def classify(item: dict, *, issue_id: Optional[str], criteria: list[dict]) -> dict:
    """The rule for one handoff item: ``kind`` plus the criterion or issue it names."""
    named = str(item.get("criterion") or "").strip()
    if named:
        crit = _match_criterion(named, issue_id, criteria)
        if crit is not None:
            return {"kind": CRITERION, "criterion_id": crit["id"], "criterion_issue": crit["issue_id"]}
        return {"kind": OBLIGATION, "criterion_id": named}
    if item.get("required") is True:
        return {"kind": OBLIGATION}
    if str(item.get("issue") or "").strip():
        return {"kind": EXISTING, "matched_issue": str(item["issue"]).strip()}
    return {"kind": FOLLOW_UP}


def get_discovery(conn: sqlite3.Connection, did: str) -> Optional[sqlite3.Row]:
    return conn.execute("SELECT * FROM epic_run_discoveries WHERE discovery_id = ?", (did,)).fetchone()


def list_discoveries(conn: sqlite3.Connection, run_id: str, *, handoff_id: Optional[str] = None) -> list[sqlite3.Row]:
    sql, args = "SELECT * FROM epic_run_discoveries WHERE run_id = ?", [run_id]
    if handoff_id is not None:
        sql, args = sql + " AND handoff_id = ?", [*args, handoff_id]
    return conn.execute(sql + " ORDER BY created_at, rowid", args).fetchall()


def unsettled_discoveries(conn: sqlite3.Connection, handoff_id: str) -> list[str]:
    """Item IDs of ``handoff_id`` not yet filed, asked or matched (closeout waits for none)."""
    req = conn.execute("SELECT discoveries FROM epic_run_handoffs WHERE handoff_id = ?", (handoff_id,)).fetchone()
    if req is None:
        return []
    items = runs._loads(req["discoveries"]) or []
    done = {r["item_id"] for r in conn.execute(
        "SELECT item_id FROM epic_run_discoveries WHERE handoff_id = ? AND status != ?", (handoff_id, RECORDED))}
    return [str(i.get("item_id")) for i in items if isinstance(i, dict) and i.get("item_id") not in done]


def _question_body(issue_id: Optional[str], row: dict, *, blocking: bool = False) -> str:
    named = f" It names {row['criterion_id']}, which is not a confirmed criterion." if row.get("criterion_id") else ""
    until = (f"The worker is blocked on it, so {issue_id or row['task_id']} waits for your answer; the rest of "
             "the run carries on." if blocking else "Until you say so, the run carries on without it.")
    return (f"The worker on {issue_id or row['task_id']} found something the confirmed criteria do not cover: "
            f"{row['text']}{named} Should it join the required set? {until}")


def _record(ctx: runs.RunStepContext, handoff: sqlite3.Row, item: dict, issue_id: Optional[str],
            criteria: list[dict]) -> None:
    did = discovery_id(handoff["handoff_id"], str(item["item_id"]))
    rule = classify(item, issue_id=issue_id, criteria=criteria)
    row = {"discovery_id": did, "run_id": ctx.run_id, "handoff_id": handoff["handoff_id"],
           "item_id": str(item["item_id"]), "task_id": handoff["task_id"], "issue_id": issue_id,
           "kind": rule["kind"], "status": RECORDED, "criterion_id": rule.get("criterion_id"),
           "criterion_issue": rule.get("criterion_issue"), "matched_issue": rule.get("matched_issue"),
           "text": str(item.get("text") or ""), "question_id": None, "settled_at": None,
           "scope": json.dumps(item["scope"]) if isinstance(item.get("scope"), list) else None}
    if rule["kind"] == OBLIGATION:
        # The discovery a card is blocked on names that card and issue: answering it resumes them.
        blocking = item.get("blocking") is True
        about = {"task_id": handoff["task_id"], "issue_id": issue_id} if blocking else {}
        row["question_id"], _created = runs.record_question(
            ctx.conn, ctx.run_id, f"{QUESTION_PREFIX}{did}", _question_body(issue_id, row, blocking=blocking),
            kind=QUESTION_KIND, **about)
        row["status"], row["settled_at"] = ASKED, ctx.now
    elif rule["kind"] == EXISTING:
        row["status"], row["settled_at"] = MATCHED, ctx.now
    cols = (*row, "created_at")
    ctx.conn.execute(
        f"INSERT OR IGNORE INTO epic_run_discoveries ({', '.join(cols)}) VALUES ({', '.join('?' * len(cols))})",
        (*row.values(), ctx.now))
    ctx.event("discovery_recorded", {k: row[k] for k in (
        "discovery_id", "task_id", "issue_id", "kind", "status", "criterion_id", "matched_issue", "question_id")})


def file_rounds(conn: sqlite3.Connection, run_id: str, did: str) -> list[sqlite3.Row]:
    return conn.execute(
        "SELECT * FROM epic_run_actions WHERE run_id = ? AND kind = ? AND action_key LIKE ? ORDER BY id",
        (run_id, FILE_KIND, f"{KEY_PREFIX}{did}:%"),
    ).fetchall()


def _due(ctx: runs.RunStepContext, rounds: list[sqlite3.Row]) -> bool:
    if not rounds:
        return True
    latest = rounds[-1]
    if latest["status"] in _OUTSTANDING:
        return False
    wait = min(FILE_RETRY_SECONDS * 2 ** (len(rounds) - 1), FILE_RETRY_MAX_SECONDS)
    return ctx.now >= (latest["settled_at"] or 0) + wait


def _beads_ready(conn: sqlite3.Connection, run_id: str) -> bool:
    """Discoveries are filed only while the run's Beads health check passes, with no Beads outage
    open and no Beads write unknown (bead 1.8)."""
    from hermes_cli.kanban_epic_run_beads_health import beads_admission_refusal
    from hermes_cli.kanban_run_store_outage import beads_writes_blocked
    return beads_admission_refusal(conn, run_id) is None and beads_writes_blocked(conn, run_id) is None


def _title(row: sqlite3.Row) -> str:
    first = (row["text"] or "").strip().splitlines()[0] if (row["text"] or "").strip() else row["discovery_id"]
    title = first if len(first) <= _TITLE_LIMIT else first[: _TITLE_LIMIT - 1].rstrip() + "…"
    return f"Regression under {row['criterion_id']}: {title}" if row["kind"] == CRITERION else title


def _file_inputs(ctx: runs.RunStepContext, row: sqlite3.Row, round_: int) -> dict:
    from hermes_cli.kanban_epic_run_beads_claims import _repo_path, run_actor
    lines = [row["text"] or "", "",
             f"Discovered by epic run {ctx.run_id} while working on {row['issue_id'] or row['task_id']} "
             f"(handoff {row['handoff_id']}, item {row['item_id']}).",
             f"Discovery ID: {row['discovery_id']}"]
    if row["kind"] == CRITERION:
        lines.append(f"Under the confirmed criterion {row['criterion_id']}; it counts against "
                     f"{row['criterion_issue']}'s budget.")
    elif row["kind"] == OBLIGATION:
        lines.append("Added to the run's required set by the owner's confirmed change: the run plans, runs, "
                     "verifies, integrates and closes it like its other required issues.")
    else:
        lines.append("A follow-up: it does not block delivery of the run.")
    inputs = {"discovery_id": row["discovery_id"], "kind": row["kind"], "title": _title(row),
              "description": "\n".join(lines).strip(), "actor": run_actor(ctx.run),
              "repo_path": _repo_path(ctx.run), "round": round_}
    if row["kind"] == CRITERION:
        inputs.update(parent=row["criterion_issue"], blocks=row["issue_id"] or row["criterion_issue"],
                      issue_type="bug")
    else:
        inputs.update(parent=ctx.run["epic_id"], discovered_from=row["issue_id"], issue_type="task")
    return inputs


def _phase(ctx: runs.RunStepContext) -> None:
    criteria = None
    recorded = {r["discovery_id"] for r in ctx.conn.execute(
        "SELECT discovery_id FROM epic_run_discoveries WHERE run_id = ?", (ctx.run_id,))}
    for handoff in ctx.conn.execute(
        f"SELECT * FROM epic_run_handoffs WHERE run_id = ? AND status IN ({','.join('?' * len(_PROCESSED_HANDOFFS))}) "
        "ORDER BY requested_at, rowid", (ctx.run_id, *_PROCESSED_HANDOFFS),
    ).fetchall():
        items = [i for i in (runs._loads(handoff["discoveries"]) or [])
                 if isinstance(i, dict) and i.get("item_id")
                 and discovery_id(handoff["handoff_id"], str(i["item_id"])) not in recorded]
        if not items:
            continue
        if criteria is None:
            criteria = confirmed_criteria(ctx.run)
        req = ctx.conn.execute("SELECT issue_id FROM epic_run_requirements WHERE run_id = ? AND task_id = ?",
                               (ctx.run_id, handoff["task_id"])).fetchone()
        for item in items:
            _record(ctx, handoff, item, req["issue_id"] if req else None, criteria)

    if not _beads_ready(ctx.conn, ctx.run_id):
        return
    from hermes_cli.kanban_run_scope import confirmed_change
    for row in ctx.conn.execute(
        "SELECT * FROM epic_run_discoveries WHERE run_id = ? AND status = ? AND kind IN (?, ?, ?) "
        "ORDER BY created_at, rowid", (ctx.run_id, RECORDED, CRITERION, FOLLOW_UP, OBLIGATION),
    ).fetchall():
        if row["kind"] == OBLIGATION and confirmed_change(ctx.conn, ctx.run_id, row["discovery_id"]) is None:
            continue  # only the owner's confirmed change files a new obligation (hermes-agent-dkt.45)
        rounds = file_rounds(ctx.conn, ctx.run_id, row["discovery_id"])
        if not _due(ctx, rounds):
            continue
        round_ = len(rounds) + 1
        ctx.reserve(FILE_KIND, inputs=_file_inputs(ctx, row, round_), expected_head=None,
                    key=file_key(row["discovery_id"], round_))


def on_file_accepted(ctx: runs.RunStepContext, action: sqlite3.Row) -> None:
    """``on_accept`` for ``file`` actions: a filed issue settles its discovery; anything else
    leaves it recorded for the next round."""
    inputs, result = runs.action_inputs(action), runs.action_result(action)
    if isinstance(result.get("observation"), dict):  # settled by the observer after a restart
        result = {**result, **result["observation"]}
    did = str(inputs.get("discovery_id") or "")
    row = get_discovery(ctx.conn, did)
    if row is None or row["status"] != RECORDED:
        ctx.event("discovery_file_ignored", {"discovery_id": did, "reason": "no recorded discovery to settle"},
                  action_id=action["id"])
        return
    if action["outcome"] == "succeeded" and result.get("beads_id"):
        ctx.conn.execute(
            "UPDATE epic_run_discoveries SET status = ?, beads_id = ?, settled_at = ? "
            "WHERE discovery_id = ? AND status = ?", (FILED, str(result["beads_id"]), ctx.now, did, RECORDED))
        ctx.event("discovery_filed", {
            "discovery_id": did, "kind": row["kind"], "beads_id": result["beads_id"],
            "parent": inputs.get("parent"), "blocks": inputs.get("blocks"),
            "found_existing": bool(result.get("found_existing"))}, action_id=action["id"])
        if row["kind"] == OBLIGATION:
            from hermes_cli.kanban_run_scope import apply_confirmed
            apply_confirmed(ctx, did, str(result["beads_id"]))
        return
    ctx.event("discovery_file_failed", {
        "discovery_id": did, "reason": action["reason"] or result.get("error") or "the filing did not take",
        "beads_id": result.get("beads_id")}, action_id=action["id"])


def install() -> None:
    """Register the run phase, the ``file`` result rule and the answer consumers of a new-obligation
    question and its proposed change (:mod:`hermes_cli.kanban_run_scope`; idempotent). The gateway
    calls this when it starts the executor; importing the module registers nothing."""
    from hermes_cli import kanban_run_scope
    from hermes_cli.kanban_run_phases import PHASE_ORDER
    runs.register_run_phase(PHASE_NAME, _phase, order=PHASE_ORDER[PHASE_NAME])
    runs.register_action_rules(FILE_KIND, on_accept=on_file_accepted)
    kanban_run_scope.install()


__all__ = [
    "CRITERION", "EXISTING", "FILE_KIND", "FOLLOW_UP", "OBLIGATION", "PHASE_NAME", "QUESTION_KIND",
    "QUESTION_PREFIX", "classify", "confirmed_criteria", "discovery_id", "file_key", "file_rounds", "get_discovery",
    "install", "list_discoveries", "on_file_accepted", "unsettled_discoveries",
]
