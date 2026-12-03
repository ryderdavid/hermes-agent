"""Answering a new-obligation question can extend the required set (hermes-agent-dkt.45).

beads-epic-runner Decision 12: a genuinely new obligation a worker reports becomes a question, and
the owner decides whether it joins the required set (:mod:`hermes_cli.kanban_run_discoveries`
asks it, key ``discovery:<discovery id>``). The required set never grows by itself, and adding to
it is a material change to the confirmed terms, so it goes through a confirmed term change, the way
a route change does (:mod:`hermes_cli.kanban_epic_run_routes`):

1. **Yes** (:func:`consume_obligation_answer`): an answer that starts with yes, add or the like
   proposes the change. A ``requirement_add_proposed`` run event records it with its digest and the
   digest of the terms it was made against, and one question (key ``requirement_add:<digest>``)
   shows the owner exactly what would be added: one required issue, filed in Beads under the epic,
   with the discovery's text as its one criterion (a named observation by the owner on the delivered
   revision: the worker gave no probe), the discovery's scope (unscoped runs alone) and the
   discovering issue's route. Until it is answered, it blocks publication.
2. **Confirm** (:func:`consume_confirmation`): ``confirm`` (or yes) applies it only if the run's
   terms still have the digest it was proposed against; otherwise the change is proposed again,
   because a material term changed. A confirmed change is recorded (``requirement_add_confirmed``)
   and the discovery is filed in Beads by the usual ``file`` action. When the filing is accepted,
   :func:`apply_confirmed` adds exactly one requirement: the filed issue joins ``terms["required"]``
   and ``epic_run_requirements`` with its scope, and one ``required_set_amended`` event records the
   change digest and the terms digest before and after. The run's frozen snapshot is not rewritten
   (the run step writes only the board database); the event is the record. From there the issue
   is planned, run, verified, integrated and closed like every other required issue, and delivery
   asks the owner to confirm its observation.
3. **No**, or any answer other than confirm: the discovery is filed as a follow-up under the epic
   instead. It never blocks delivery and the receipt lists it.

Only the owner's answer reaches these consumers: an answer is recorded only through the originating
chat's ``/epic answer`` (:mod:`hermes_cli.kanban_epic_run_chat`), and a worker writes to the board
only through its handoff, which can report a discovery but never answer one.
"""

from __future__ import annotations

import json
import re
import sqlite3
from typing import Optional

from hermes_cli import kanban_epic_runs as runs
from hermes_cli import kanban_run_discoveries as disc

CONFIRM_PREFIX = "requirement_add:"
CHANGE_KIND = "requirement_add"
QUESTION_KIND = "requirement_change"
PROPOSED_EVENT = "requirement_add_proposed"
CONFIRMED_EVENT = "requirement_add_confirmed"
DECLINED_EVENT = "obligation_declined"
AMENDED_EVENT = "required_set_amended"

_ADD = re.compile(r"^\s*(yes|y|yep|yeah|sure|ok|okay|add|include|confirm|confirmed)\b", re.IGNORECASE)
_CONFIRM = re.compile(r"^\s*(confirm|confirmed|yes|y)\b", re.IGNORECASE)
_EXPECTED = "it holds on the delivered revision"


def _terms(run: sqlite3.Row) -> dict:
    terms = runs._loads(run["terms"]) or {}
    return terms if isinstance(terms, dict) else {}


def terms_digest(run: sqlite3.Row) -> str:
    from hermes_cli.kanban_epic_run_routes import _digest
    return _digest(_terms(run))


def _route_text(route: Optional[dict]) -> str:
    return f"{route['provider']}/{route['model']}" if route else "the run's default"


def build_change(run: sqlite3.Row, row: sqlite3.Row) -> dict:
    """The proposed change for the new-obligation discovery ``row``. Writes nothing."""
    from hermes_cli.kanban_epic_run_routes import _change_digest, route_for
    from hermes_cli.kanban_run_admission import normalise_scope
    terms = _terms(run)
    text = str(row["text"] or "").strip()
    scope = normalise_scope(json.loads(row["scope"])) if row["scope"] else []
    requirement = {
        "title": disc._title(row), "description": text, "scope": scope, "depends_on": [],
        "route": route_for(terms, row["issue_id"]) if row["issue_id"] else None,
        "criteria": [{"text": text, "probe": {"check": text, "expected": _EXPECTED, "where": "observation",
                                              "observer": "owner"}}],
        "discovered_from": row["issue_id"],
    }
    change = {"kind": CHANGE_KIND, "run_id": run["id"], "discovery_id": row["discovery_id"],
              "terms_digest": terms_digest(run), "requirement": requirement}
    change["digest"] = _change_digest(change)
    return change


def _propose(ctx: runs.RunStepContext, row: sqlite3.Row, *, note: str = "") -> None:
    run = runs.get_run(ctx.conn, ctx.run_id)
    change = build_change(run, row)
    req = change["requirement"]
    ctx.event(PROPOSED_EVENT, {"digest": change["digest"], "discovery_id": row["discovery_id"], "change": change})
    scope = ", ".join(req["scope"]) if req["scope"] else "unscoped, so it runs alone"
    runs.record_question(ctx.conn, ctx.run_id, CONFIRM_PREFIX + change["digest"], (
        f"{note}Proposed change to run {ctx.run_id}'s confirmed terms ({change['digest'][:12]}): add one "
        f"required issue, filed in Beads under epic {run['epic_id']} once you confirm: \"{req['title']}\". "
        f"Its criterion: {req['description']} (a named observation by you on the delivered revision). "
        f"Scope: {scope}. Route: {_route_text(req['route'])}. From discovery {row['discovery_id']} on "
        f"{row['issue_id'] or row['task_id']}. It is planned, run, verified, integrated and closed like the "
        "other required issues, and delivery waits for it. Answer confirm to add it; any other answer files "
        "it as a follow-up instead."), kind=QUESTION_KIND)


def _decline(ctx: runs.RunStepContext, row: sqlite3.Row, question: sqlite3.Row, why: str) -> None:
    """File the discovery as a follow-up under the epic instead (the discoveries phase files it)."""
    if ctx.conn.execute(
            "UPDATE epic_run_discoveries SET kind = ?, status = ?, settled_at = NULL WHERE discovery_id = ? "
            "AND kind = ? AND status = ?",
            (disc.FOLLOW_UP, disc.RECORDED, row["discovery_id"], disc.OBLIGATION, disc.ASKED)).rowcount != 1:
        return
    ctx.event(DECLINED_EVENT, {"discovery_id": row["discovery_id"], "question_id": int(question["id"]), "why": why})
    runs.record_message(ctx.conn, ctx.run_id, f"obligation_declined:{question['id']}", (
        f"Run {ctx.run_id}: not added to the required set ({why}). \"{disc._title(row)}\" is filed as a "
        "follow-up under the epic; it does not block delivery."), kind="notice")


def _asked(conn: sqlite3.Connection, did: str) -> Optional[sqlite3.Row]:
    row = disc.get_discovery(conn, did)
    return row if row is not None and row["kind"] == disc.OBLIGATION and row["status"] == disc.ASKED else None


def consume_obligation_answer(ctx: runs.RunStepContext, question: sqlite3.Row) -> None:
    """Answer consumer for ``discovery:`` questions: yes proposes adding it to the required set;
    anything else files it as a follow-up."""
    row = _asked(ctx.conn, str(question["question_key"])[len(disc.QUESTION_PREFIX):])
    if row is None:
        return
    if _ADD.match(question["answer"] or ""):
        _propose(ctx, row)
    else:
        _decline(ctx, row, question, "you answered no")


def _proposed(conn: sqlite3.Connection, run_id: str, digest: str) -> Optional[dict]:
    for event in conn.execute("SELECT payload FROM epic_run_events WHERE run_id = ? AND kind = ? ORDER BY id DESC",
                              (run_id, PROPOSED_EVENT)):
        payload = runs._loads(event["payload"]) or {}
        if payload.get("digest") == digest and isinstance(payload.get("change"), dict):
            return payload["change"]
    return None


def confirmed_change(conn: sqlite3.Connection, run_id: str, did: str) -> Optional[dict]:
    """The confirmed change that adds discovery ``did`` to the required set, or None."""
    for event in conn.execute("SELECT payload FROM epic_run_events WHERE run_id = ? AND kind = ? ORDER BY id DESC",
                              (run_id, CONFIRMED_EVENT)):
        payload = runs._loads(event["payload"]) or {}
        if payload.get("discovery_id") == did:
            return _proposed(conn, run_id, str(payload.get("digest") or ""))
    return None


def consume_confirmation(ctx: runs.RunStepContext, question: sqlite3.Row) -> None:
    """Answer consumer for ``requirement_add:`` questions: confirm files the issue and, once filed,
    adds it; a change whose terms moved is proposed again; anything else files a follow-up."""
    from hermes_cli.kanban_epic_run_routes import _change_digest
    digest = str(question["question_key"])[len(CONFIRM_PREFIX):]
    change = _proposed(ctx.conn, ctx.run_id, digest)
    row = _asked(ctx.conn, str(change["discovery_id"])) if change else None
    if change is None or row is None or _change_digest(change) != digest:
        return
    if not _CONFIRM.match(question["answer"] or ""):
        _decline(ctx, row, question, "the change was not confirmed")
        return
    if terms_digest(runs.get_run(ctx.conn, ctx.run_id)) != change["terms_digest"]:
        _propose(ctx, row, note="The run's terms changed after this change was proposed, so it is asked again. ")
        return
    ctx.conn.execute("UPDATE epic_run_discoveries SET status = ?, settled_at = NULL WHERE discovery_id = ? "
                     "AND status = ?", (disc.RECORDED, row["discovery_id"], disc.ASKED))
    ctx.event(CONFIRMED_EVENT, {"digest": digest, "discovery_id": row["discovery_id"],
                                "question_id": int(question["id"])})
    runs.record_message(ctx.conn, ctx.run_id, f"requirement_add_confirmed:{question['id']}", (
        f"Run {ctx.run_id}: confirmed. \"{change['requirement']['title']}\" is being filed in Beads and joins "
        "the required set once it is."), kind="notice")


def apply_confirmed(ctx: runs.RunStepContext, did: str, beads_id: str) -> Optional[str]:
    """Add the filed issue ``beads_id`` of confirmed discovery ``did`` to the required set, once.
    Returns the issue ID added, or None when there is no confirmed change or it is already in."""
    from hermes_cli.kanban_epic_run_routes import _digest
    from hermes_cli.kanban_run_admission import set_requirement_scope
    change = confirmed_change(ctx.conn, ctx.run_id, did)
    if change is None or ctx.conn.execute("SELECT 1 FROM epic_run_requirements WHERE run_id = ? AND issue_id = ?",
                                          (ctx.run_id, beads_id)).fetchone():
        return None
    run = runs.get_run(ctx.conn, ctx.run_id)
    terms = _terms(run)
    before = _digest(terms)
    req = dict(change["requirement"])
    req["criteria"] = [{"id": f"{beads_id}#c{n}", **crit} for n, crit in enumerate(req["criteria"], 1)]
    if not req.get("route"):
        req.pop("route", None)
    req.update(issue_id=beads_id, added={"change_digest": change["digest"], "discovery_id": did})
    terms["required"] = [*(terms.get("required") or []), req]
    after = _digest(terms)
    ctx.conn.execute("UPDATE epic_runs SET terms = ?, updated_at = ? WHERE id = ?",
                     (runs._canonical(terms), ctx.now, ctx.run_id))
    ctx.conn.execute("INSERT INTO epic_run_requirements (run_id, issue_id, title, created_at, updated_at) "
                     "VALUES (?, ?, ?, ?, ?)", (ctx.run_id, beads_id, req["title"], ctx.now, ctx.now))
    set_requirement_scope(ctx.conn, ctx.run_id, beads_id, req["scope"])
    ctx.run = runs.get_run(ctx.conn, ctx.run_id)  # the phases after this one see the amended terms
    ctx.event(AMENDED_EVENT, {"change_digest": change["digest"], "issue_id": beads_id, "discovery_id": did,
                              "title": req["title"], "terms_digest_before": before, "terms_digest_after": after})
    runs.record_message(ctx.conn, ctx.run_id, f"required_set_amended:{beads_id}", (
        f"Run {ctx.run_id}: {beads_id} (\"{req['title']}\") joined the required set ({change['digest'][:12]}). "
        "It is planned, run, verified, integrated and closed like the others; delivery waits for it and "
        "asks you to confirm its observation."), kind="notice")
    return beads_id


def added_issues(conn: sqlite3.Connection, run_id: str) -> list[dict]:
    """Each issue the owner added to the required set, as ``{issue_id, title, discovery_id}``."""
    out = []
    for event in conn.execute("SELECT payload FROM epic_run_events WHERE run_id = ? AND kind = ? ORDER BY id",
                              (run_id, AMENDED_EVENT)):
        payload = runs._loads(event["payload"]) or {}
        out.append({k: payload.get(k) for k in ("issue_id", "title", "discovery_id")})
    return out


def install() -> None:
    """Register the two answer consumers (idempotent)."""
    from hermes_cli.kanban_epic_run_chat import register_answer_consumer
    register_answer_consumer(disc.QUESTION_PREFIX, consume_obligation_answer)
    register_answer_consumer(CONFIRM_PREFIX, consume_confirmation)


__all__ = [
    "AMENDED_EVENT", "CONFIRMED_EVENT", "CONFIRM_PREFIX", "DECLINED_EVENT", "PROPOSED_EVENT", "added_issues",
    "apply_confirmed", "build_change", "confirmed_change", "consume_confirmation", "consume_obligation_answer",
    "install", "terms_digest",
]
