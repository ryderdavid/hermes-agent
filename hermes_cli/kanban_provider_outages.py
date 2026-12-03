"""Provider outages need evidence; no silent fallback (hermes-agent-dkt.29, task 6.3).

Design Decision 15 of ``beads-epic-runner`` ("Provider outages need evidence"). A run card's
worker records how its attempt failed before it exits (``gateway/session_kanban.py``), and
the attempt end reads that record (:mod:`hermes_cli.kanban_interruptions`):

* **A recognisable quota, sign-in or vendor error** from the attempt's route is a confirmed
  provider outage. :func:`recognise_result` and :func:`recognise_exception` map the errors as
  Hermes core sees them:

  - Codex on ``codex_responses``: the turn's ``failure_reason`` from the error classifier
    (a usage-limit 429 is ``rate_limit`` or ``billing``; a rejected sign-in is ``auth`` /
    ``auth_permanent``; a vendor 5xx/529 is ``server_error`` / ``overloaded``), or an
    :class:`~hermes_cli.auth_constants.AuthError` before the turn (quota or re-login);
  - Claude on the subscription plugin: its errors carry a ``status_code`` (429 plan/session
    limit, 402 billing, 401 logged out, 529/503 vendor), which the same classifier reads;
    a missing ``claude`` CLI is a local problem, not a vendor's;
  - Antigravity through ACP: a missing sign-in at startup (``AntigravityWorkerError`` at
    stage ``auth``). Every other ACP failure arrives as a generic error.

  The outage gets one outage ID per incident per route within the run (every card held on
  that route carries it), is not charged, holds that route's cards (:func:`admission_check`)
  and records one chat question offering to move the waiting issues to another qualified
  route. An answer naming a route goes through :func:`kanban_epic_run_routes.propose_route_change`
  and then a second question that confirms that change's digest; ``retry`` lifts the hold.

* **Anything else** that failed the turn is unrecognised: a ``provider_error_unrecognised``
  event on that attempt only, which holds it for reconciliation (no retry, charge or fallback).

Run workers never use ``fallback_providers`` (``gateway/session_worker_construct.py``).
"""

from __future__ import annotations

import re
import sqlite3
from dataclasses import dataclass
from typing import Any, Mapping, Optional

from hermes_cli.kanban_interruptions import UNRECOGNISED_PROVIDER_ERROR_EVENT as UNRECOGNISED_EVENT
from hermes_cli.kanban_interruptions import append_provider_outage

QUOTA = "quota"
SIGN_IN = "sign_in"
VENDOR = "vendor"

# The classifier's ``failure_reason`` for each recognisable kind. Everything else (a timeout, a
# malformed request, an ``unknown`` verdict, a local failure) is unrecognised.
REASON_KINDS = {
    "rate_limit": QUOTA, "billing": QUOTA,
    "auth": SIGN_IN, "auth_permanent": SIGN_IN,
    "overloaded": VENDOR, "server_error": VENDOR,
}
# Errors that carry a vendor-looking status but are local problems.
_LOCAL_ERRORS = frozenset({"ClaudeCodeMissing"})

OPENED_EVENT = "provider_outage_opened"
CLEARED_EVENT = "provider_outage_cleared"
PROPOSED_EVENT = "route_change_proposed"
CHECK_NAME = "provider_outage"
PROVIDER_OUTAGE = "provider_outage"
OFFER_PREFIX = "provider_outage:"
CONFIRM_PREFIX = "route_change:"
RETRY_WORDS = frozenset({"retry", "resume", "back"})
CONFIRM_WORDS = frozenset({"confirm", "yes", "y"})
_DONE = ("done", "archived")


@dataclass(frozen=True)
class ProviderError:
    """How a run card's attempt failed. ``kind`` is None when the error is unrecognised."""

    kind: Optional[str]
    reason: str
    evidence: str

    @property
    def recognised(self) -> bool:
        return self.kind is not None


def _evidence(reason: str, text: Any) -> str:
    text = " ".join(str(text or "").split())
    return f"{reason}: {text}"[:500] if text else reason


def recognise_result(result: Any) -> Optional[ProviderError]:
    """The provider error a failed turn result reports, or None when the turn did not fail."""
    if not isinstance(result, Mapping) or not result.get("failed"):
        return None
    reason = str(result.get("failure_reason") or "unknown")
    text = result.get("usage_window_message") or result.get("error") or result.get("final_response")
    return ProviderError(REASON_KINDS.get(reason), reason, _evidence(reason, text))


def _exception_kind(exc: BaseException, provider: str, model: str) -> tuple[Optional[str], str]:
    name = type(exc).__name__
    if name == "AntigravityWorkerError":
        stage = str(getattr(exc, "stage", "") or "unknown")
        return (SIGN_IN if stage == "auth" else None), f"antigravity_{stage}"
    if name in _LOCAL_ERRORS:
        return None, name
    from hermes_cli.auth import AuthError, is_rate_limited_auth_error
    if isinstance(exc, AuthError):
        if is_rate_limited_auth_error(exc):
            return QUOTA, "rate_limit"
        return (SIGN_IN, "auth_permanent") if exc.relogin_required else (None, "auth_error")
    if isinstance(getattr(exc, "status_code", None), int):
        from agent.error_classifier import classify_api_error
        reason = classify_api_error(exc, provider=provider, model=model).reason.value
        return REASON_KINDS.get(reason), reason
    return None, name


def recognise_exception(exc: BaseException, *, provider: str = "", model: str = "") -> ProviderError:
    """The provider error behind an exception that ended the attempt (its cause chain is read:
    agent construction wraps the transport's error)."""
    seen, current, first = set(), exc, None
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        try:
            kind, reason = _exception_kind(current, provider, model)
        except Exception:  # an error the classifier cannot read is not evidence
            kind, reason = None, type(current).__name__
        if kind is not None:
            return ProviderError(kind, reason, _evidence(reason, current))
        first = first or (reason, current)
        current = current.__cause__ or current.__context__
    reason, source = first or (type(exc).__name__, exc)
    return ProviderError(None, reason, _evidence(reason, source))


# --------------------------------------------------------------------------
# Outages on a run's routes
# --------------------------------------------------------------------------

def _route_key(route: Optional[Mapping]) -> Optional[tuple[str, str]]:
    return (str(route["provider"]), str(route["model"])) if route else None


def _route_text(route: Optional[Mapping]) -> str:
    return f"{route['provider']}/{route['model']}" if route else "the run's default route"


def outages(conn: sqlite3.Connection, run_id: str) -> list[dict]:
    """Every outage of the run, oldest first, each with ``open`` (not yet cleared)."""
    from hermes_cli import kanban_epic_runs as runs
    found: dict[str, dict] = {}
    for row in conn.execute("SELECT kind, payload FROM epic_run_events WHERE run_id = ? AND kind IN (?, ?) "
                            "ORDER BY id", (run_id, OPENED_EVENT, CLEARED_EVENT)):
        payload = runs._loads(row["payload"]) or {}
        outage_id = payload.get("outage_id")
        if row["kind"] == OPENED_EVENT and outage_id:
            found[outage_id] = {**payload, "open": True}
        elif outage_id in found:
            found[outage_id]["open"] = False
    return list(found.values())


def open_outage(conn: sqlite3.Connection, run_id: str, route: Optional[Mapping]) -> Optional[dict]:
    """The route's open outage in the run, or None."""
    key = _route_key(route)
    return next((o for o in reversed(outages(conn, run_id)) if o["open"] and _route_key(o.get("route")) == key),
                None)


def _route_of_attempt(conn: sqlite3.Connection, member: sqlite3.Row, attempt_run_id: int) -> Optional[dict]:
    from hermes_cli import kanban_epic_run_routes as rr
    route = rr.attempt_route(conn, attempt_run_id)
    if route:
        return {"provider": route["provider"], "model": route["model"]}
    return rr.route_for(rr._loads(member["terms"]), member["issue_id"])


def _waiting_cards(conn: sqlite3.Connection, run_id: str, route: Optional[Mapping]) -> list[tuple[str, Optional[str]]]:
    """``(issue_id, task_id)`` of the run's unfinished required issues whose confirmed route is ``route``."""
    from hermes_cli import kanban_epic_run_routes as rr
    from hermes_cli import kanban_epic_runs as runs
    run = runs.get_run(conn, run_id)
    terms = rr._loads(run["terms"]) if run is not None else {}
    key, out = _route_key(route), []
    for row in conn.execute("SELECT q.issue_id, q.task_id, t.status FROM epic_run_requirements q "
                            "LEFT JOIN tasks t ON t.id = q.task_id WHERE q.run_id = ? ORDER BY q.id", (run_id,)):
        if row["status"] not in _DONE and _route_key(rr.route_for(terms, row["issue_id"])) == key:
            out.append((row["issue_id"], row["task_id"]))
    return out


def waiting_issues(conn: sqlite3.Connection, run_id: str, route: Optional[Mapping]) -> list[str]:
    """The run's unfinished required issues whose confirmed route is ``route``."""
    return [issue for issue, _task in _waiting_cards(conn, run_id, route)]


def _other_routes(conn: sqlite3.Connection, route: Optional[Mapping]) -> list[str]:
    """Qualified routes other than ``route``, best effort (the move is checked again when proposed)."""
    try:
        from hermes_cli import kanban_epic_routes as registry
        offered = registry.load_catalog(conn).offers()["offered"]
    except Exception:
        return []
    key = _route_key(route)
    return [_route_text(r) for r in offered if _route_key(r) != key]


def _offer_body(conn: sqlite3.Connection, run_id: str, outage: Mapping, note: str = "") -> str:
    route = outage.get("route")
    waiting = waiting_issues(conn, run_id, route)
    others = _other_routes(conn, route)
    lines = [f"{note}Route {_route_text(route)} has a confirmed provider outage ({outage['kind']}, "
             f"outage {outage['outage_id']}): {outage['evidence']}",
             f"Issues waiting on it: {', '.join(waiting) or 'none'}. Nothing was charged, and no other "
             "provider was used."]
    lines.append(f"Qualified routes you can move them to: {', '.join(others)}." if others else
                 "No other qualified route is known right now.")
    lines.append("Answer with a route (provider/model) to move the waiting issues there (you confirm the "
                 "change next), or with retry once the route is back.")
    return "\n".join(lines)


def _ask(conn: sqlite3.Connection, run_id: str, outage: Mapping, key: str, note: str = "") -> None:
    from hermes_cli import kanban_epic_runs as runs
    runs.record_question(conn, run_id, key, _offer_body(conn, run_id, outage, note), kind=PROVIDER_OUTAGE)


def record_attempt_error(
    conn: sqlite3.Connection, task_id: str, attempt_run_id: int, error: ProviderError,
) -> Optional[str]:
    """Inside the caller's write transaction, before the worker exits: record how a run card's
    attempt failed. A recognised error joins its route's open outage, or opens one (with its
    one chat offer), and returns the outage ID. An unrecognised error is recorded on this
    attempt only. An ordinary card records nothing."""
    from hermes_cli import kanban_db as kb
    from hermes_cli import kanban_epic_runs as runs
    from hermes_cli.kanban_run_admission import _member
    member = _member(conn, task_id)
    if member is None:
        return None
    if not error.recognised:
        kb._append_event(conn, task_id, UNRECOGNISED_EVENT, {"reason": error.reason, "evidence": error.evidence},
                         run_id=int(attempt_run_id))
        return None
    run_id = member["run_id"]
    route = _route_of_attempt(conn, member, attempt_run_id)
    outage = open_outage(conn, run_id, route)
    if outage is None:
        number = 1 + len(outages(conn, run_id))
        outage = {"outage_id": f"outage-{run_id}-{number}", "route": route, "kind": error.kind,
                  "reason": error.reason, "evidence": error.evidence, "task_id": str(task_id),
                  "issue_id": member["issue_id"], "attempt": int(attempt_run_id)}
        runs._insert_event(conn, run_id, OPENED_EVENT, outage)
        _ask(conn, run_id, outage, OFFER_PREFIX + outage["outage_id"])
    append_provider_outage(conn, task_id, attempt_run_id, outage_id=outage["outage_id"],
                           route=_route_text(route), evidence=error.evidence)
    return outage["outage_id"]


def clear_outage(conn: sqlite3.Connection, run_id: str, outage_id: str, *, reason: str) -> bool:
    """Lift an open outage's hold, inside the caller's write transaction. True when it was open."""
    from hermes_cli import kanban_epic_runs as runs
    if not any(o["outage_id"] == outage_id and o["open"] for o in outages(conn, run_id)):
        return False
    runs._insert_event(conn, run_id, CLEARED_EVENT, {"outage_id": outage_id, "reason": reason})
    return True


# --------------------------------------------------------------------------
# Admission: an outage holds its route's cards
# --------------------------------------------------------------------------

def admission_check(conn: sqlite3.Connection, member: sqlite3.Row) -> Optional[str]:
    """None admits; otherwise the open outage on the card's confirmed route. Reads only."""
    from hermes_cli import kanban_epic_run_routes as rr
    route = rr.route_for(rr._loads(member["terms"]), member["issue_id"])
    try:
        outage = open_outage(conn, member["run_id"], route)
    except sqlite3.OperationalError as exc:
        if "no such table" in str(exc):
            return None
        raise
    if outage is None:
        return None
    return (f"route {_route_text(route)} has a confirmed provider outage ({outage['kind']}, "
            f"outage {outage['outage_id']}); the issue waits until the route is back or moved")


def install_admission_check() -> None:
    from hermes_cli.kanban_run_admission import register_admission_check
    register_admission_check(CHECK_NAME, admission_check, reason=PROVIDER_OUTAGE)


# --------------------------------------------------------------------------
# The chat offer: move the waiting issues (through confirmation) or retry
# --------------------------------------------------------------------------

def parse_route(text: str) -> Optional[dict]:
    """``provider/model`` or ``provider model`` from an answer, else None."""
    words = (text or "").split()
    if len(words) == 2 and "/" not in words[0]:
        return {"provider": words[0], "model": words[1]}
    if len(words) == 1 and re.match(r"^[^/]+/.+$", words[0]):
        provider, model = words[0].split("/", 1)
        return {"provider": provider, "model": model}
    return None


def _outage_of(conn: sqlite3.Connection, run_id: str, outage_id: str) -> Optional[dict]:
    return next((o for o in outages(conn, run_id) if o["outage_id"] == outage_id), None)


def _reply(ctx, question: sqlite3.Row, body: str) -> None:
    from hermes_cli import kanban_epic_runs as runs
    runs.record_message(ctx.conn, ctx.run_id, f"outage_reply:{question['id']}", body, kind=PROVIDER_OUTAGE)


def _consume_offer(ctx, question: sqlite3.Row) -> None:
    """An answer to an outage offer: ``retry`` lifts the hold; a route proposes the move."""
    from hermes_cli import kanban_epic_run_routes as rr
    from hermes_cli.kanban_epic_run_start import ProposalError
    outage = _outage_of(ctx.conn, ctx.run_id, str(question["question_key"]).split(":")[1])
    if outage is None or not outage["open"]:
        return
    answer = str(question["answer"] or "").strip()
    if answer.lower() in RETRY_WORDS:
        from hermes_cli import kanban_db as kb
        from hermes_cli.kanban_db_dispatch import OWNER_RETRY_EVENT
        clear_outage(ctx.conn, ctx.run_id, outage["outage_id"], reason="retry")
        # The owner's retry also lifts the respawn guard's rate-limit cooldown for these cards:
        # the outage's quota end would otherwise hold them another five minutes after the answer.
        for _issue, task_id in _waiting_cards(ctx.conn, ctx.run_id, outage.get("route")):
            if task_id:
                kb._append_event(ctx.conn, task_id, OWNER_RETRY_EVENT, {"outage_id": outage["outage_id"]})
        _reply(ctx, question, f"Route {_route_text(outage.get('route'))} is back in use: its waiting issues "
                              "are admitted again now, without the rate-limit cooldown.")
        return
    route = parse_route(answer)
    waiting = waiting_issues(ctx.conn, ctx.run_id, outage.get("route"))
    problem = None
    if route is None:
        problem = f"{answer!r} is not a route (provider/model) or retry."
    elif not waiting:
        problem = "No issue is waiting on that route any more."
    else:
        try:
            change = rr.propose_route_change(ctx.conn, ctx.run_id, {i: route for i in waiting})
        except (rr.RouteChangeRefused, ProposalError) as exc:
            problem = f"That move cannot be proposed: {exc}"
    if problem:
        _ask(ctx.conn, ctx.run_id, outage, f"{OFFER_PREFIX}{outage['outage_id']}:{question['id']}",
             note=f"{problem}\n")
        return
    ctx.event(PROPOSED_EVENT, {"digest": change["digest"], "outage_id": outage["outage_id"], "change": change})
    moves = ", ".join(f"{c['issue_id']} ({_route_text(c['from'])} -> {_route_text(c['to'])})"
                      for c in change["changes"])
    from hermes_cli import kanban_epic_runs as runs
    runs.record_question(
        ctx.conn, ctx.run_id, CONFIRM_PREFIX + change["digest"],
        f"Move {moves}? Each resumes on its new route from a fresh checkout. Answer confirm to apply "
        f"this change ({change['digest'][:12]}); any other answer keeps them waiting.",
        kind="route_change")


def _proposed_change(conn: sqlite3.Connection, run_id: str, digest: str) -> Optional[dict]:
    from hermes_cli import kanban_epic_runs as runs
    for row in conn.execute("SELECT payload FROM epic_run_events WHERE run_id = ? AND kind = ? ORDER BY id DESC",
                            (run_id, PROPOSED_EVENT)):
        payload = runs._loads(row["payload"]) or {}
        if payload.get("digest") == digest:
            return payload
    return None


def _consume_confirmation(ctx, question: sqlite3.Row) -> None:
    """``confirm`` applies the proposed change with the digest the question named. Anything
    else, or a change refused now, leaves the issues waiting and offers the move again."""
    from hermes_cli import kanban_epic_run_routes as rr
    digest = str(question["question_key"])[len(CONFIRM_PREFIX):]
    proposed = _proposed_change(ctx.conn, ctx.run_id, digest)
    if proposed is None:
        return
    outage = _outage_of(ctx.conn, ctx.run_id, proposed.get("outage_id") or "")
    problem = None
    if str(question["answer"] or "").strip().lower() not in CONFIRM_WORDS:
        problem = "The route change was not confirmed."
    else:
        try:
            rr.confirm_route_change(ctx.conn, proposed["change"], confirmed_digest=digest)
        except rr.RouteChangeRefused as exc:
            problem = f"The route change was not applied: {exc}"
    if problem:
        if outage and outage["open"]:
            _ask(ctx.conn, ctx.run_id, outage, f"{OFFER_PREFIX}{outage['outage_id']}:{question['id']}",
                 note=f"{problem}\n")
        else:
            _reply(ctx, question, problem)
        return
    if outage and outage["open"] and not waiting_issues(ctx.conn, ctx.run_id, outage.get("route")):
        clear_outage(ctx.conn, ctx.run_id, outage["outage_id"], reason="moved")
    moved = ", ".join(c["issue_id"] for c in proposed["change"]["changes"])
    _reply(ctx, question, f"Moved {moved}: each resumes on its new route from a fresh checkout.")


def install() -> None:
    """Register the outage hold and the offer's answer consumers (idempotent)."""
    from hermes_cli.kanban_epic_run_chat import install as install_chat, register_answer_consumer
    install_chat()
    install_admission_check()
    register_answer_consumer(OFFER_PREFIX, _consume_offer)
    register_answer_consumer(CONFIRM_PREFIX, _consume_confirmation)


__all__ = [
    "CHECK_NAME", "PROVIDER_OUTAGE", "QUOTA", "REASON_KINDS", "SIGN_IN", "VENDOR", "ProviderError",
    "admission_check", "clear_outage", "install", "install_admission_check", "open_outage", "outages",
    "parse_route", "recognise_exception", "recognise_result", "record_attempt_error", "waiting_issues",
]
