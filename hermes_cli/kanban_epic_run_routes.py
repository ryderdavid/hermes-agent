"""Each run card's worker route: admission, the attempt's route, and route changes
(hermes-agent-dkt.27, task 6.1).

Design Decision 15 of ``beads-epic-runner`` ("Kickoff", "Approved routes only"). The confirmed
run terms hold every required issue's route (``terms["required"][i]["route"]``: the kickoff's
default route, or the owner's override for that issue). They are the only source of a run
card's route:

* **Admission.** :func:`admission_check` (registered on every claim path through
  :mod:`hermes_cli.kanban_run_admission`) refuses a run card with ``route_unavailable`` unless
  its route is still approved, included in the plan and qualified (:mod:`hermes_cli.kanban_epic_routes`)
  and resolves to its approved endpoint from an approved credential source.
* **The attempt.** When the claim wins, :func:`apply_attempt_route` writes the route as the
  card's model and provider through the existing per-card model override (the same columns
  and ``model_override_set`` event as ``kanban_db.set_model_override``) and records it on the
  attempt (``epic_run_attempt_routes``). Every attempt re-applies the confirmed route, so a
  retry stays on its route and a hand edit of the card's model cannot move a run card.
* **A route change after confirmation is a material term.** :func:`propose_route_change`
  returns a change with a digest; only :func:`confirm_route_change` with that digest changes
  the terms, and it is refused if the terms moved since the change was proposed.

A run whose terms carry no ``routes`` (made before routes existed, or directly by a test) is
not route-checked and keeps its cards' own model settings.
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
import time
from typing import Any, Mapping, Optional

from hermes_cli import kanban_epic_routes as registry

CHECK_NAME = "route"
ROUTE_UNAVAILABLE = "route_unavailable"
ROUTE_EVENT_SOURCE = "epic_run_route"
CHANGED_EVENT = "route_changed"


class RouteChangeRefused(Exception):
    """``reason``: ``run_not_open``, ``route_not_offered``, ``proposal_changed`` or ``no_change``."""

    def __init__(self, reason: str, message: str, *, change: Optional[dict] = None):
        super().__init__(message)
        self.reason = reason
        self.change = change


def _loads(text: Any) -> dict:
    if isinstance(text, Mapping):
        return dict(text)
    try:
        value = json.loads(text) if text else {}
    except (TypeError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


def route_for(terms: Mapping, issue_id: str) -> Optional[dict]:
    """The confirmed route of ``issue_id`` in a run's terms, or None."""
    for req in terms.get("required") or ():
        if isinstance(req, Mapping) and req.get("issue_id") == issue_id:
            route = req.get("route")
            if isinstance(route, Mapping) and route.get("provider") and route.get("model"):
                return {"provider": str(route["provider"]), "model": str(route["model"])}
    return None


# --------------------------------------------------------------------------
# Admission
# --------------------------------------------------------------------------

def admission_check(conn: sqlite3.Connection, member: sqlite3.Row) -> Optional[str]:
    """None admits; otherwise why the card's route admits no work. Reads only."""
    terms = _loads(member["terms"])
    if "routes" not in terms:
        return None
    route = route_for(terms, member["issue_id"])
    if route is None:
        return f"issue {member['issue_id']} has no route in run {member['run_id']}'s terms"
    status = registry.load_catalog(conn).status(route["provider"], route["model"])
    if not status.offered:
        return f"route {route['provider']}/{route['model']} is withdrawn: {status.detail}"
    return registry.check_runtime(status.spec, route["model"])


def install_admission_check() -> None:
    from hermes_cli.kanban_run_admission import register_admission_check
    register_admission_check(CHECK_NAME, admission_check, reason=ROUTE_UNAVAILABLE)


# --------------------------------------------------------------------------
# The attempt's route
# --------------------------------------------------------------------------

def apply_attempt_route(conn: sqlite3.Connection, task_id: str, attempt_run_id: int) -> Optional[dict]:
    """Inside the claim's transaction, after the attempt opened: pin the card's model and
    provider to its confirmed route and record the route on the attempt. Returns the route,
    or None for an ordinary card or a run without routes."""
    from hermes_cli import kanban_db as kb
    from hermes_cli.kanban_run_admission import _member
    member = _member(conn, task_id)
    if member is None:
        return None
    route = route_for(_loads(member["terms"]), member["issue_id"])
    if route is None:
        return None
    model, provider = kb._validate_model_override(route["model"], route["provider"])
    row = conn.execute("SELECT model_override, provider_override FROM tasks WHERE id = ?",
                       (task_id,)).fetchone()
    if row is not None and (row["model_override"], row["provider_override"]) != (model, provider):
        conn.execute("UPDATE tasks SET model_override = ?, provider_override = ? WHERE id = ?",
                     (model, provider, task_id))
        kb._append_event(conn, task_id, "model_override_set",
                         {"model": model, "provider": provider, "source": ROUTE_EVENT_SOURCE,
                          "run_id": member["run_id"]}, run_id=attempt_run_id)
    try:  # lane and adapter are descriptive; admission already checked the route
        spec = registry.load_catalog(conn).spec_for(provider)
    except Exception:
        spec = None
    conn.execute(
        "INSERT OR REPLACE INTO epic_run_attempt_routes (attempt_run_id, run_id, issue_id, task_id, "
        "provider, model, lane, adapter, recorded_at) VALUES (?,?,?,?,?,?,?,?,?)",
        (int(attempt_run_id), member["run_id"], member["issue_id"], str(task_id), provider, model,
         spec.lane if spec else None, spec.adapter if spec else None, int(time.time())),
    )
    return {"provider": provider, "model": model}


def attempt_route(conn: sqlite3.Connection, attempt_run_id: Optional[int]) -> Optional[dict]:
    """The route an attempt was spawned on: provider, model, lane and adapter."""
    if attempt_run_id is None:
        return None
    try:
        row = conn.execute("SELECT provider, model, lane, adapter FROM epic_run_attempt_routes "
                           "WHERE attempt_run_id = ?", (int(attempt_run_id),)).fetchone()
    except sqlite3.OperationalError as exc:
        if "no such table" in str(exc):
            return None
        raise
    return None if row is None else {k: row[k] for k in ("provider", "model", "lane", "adapter")}


# --------------------------------------------------------------------------
# Changing a route after confirmation
# --------------------------------------------------------------------------

def _digest(value: Any) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def _change_digest(change: Mapping) -> str:
    return _digest({k: v for k, v in change.items() if k != "digest"})


def _open_run(conn: sqlite3.Connection, run_id: str):
    from hermes_cli import kanban_epic_runs as runs
    run = runs.get_run(conn, run_id)
    if run is None or run["status"] not in runs.OPEN_RUN_STATUSES or run["ended_at"] is not None:
        raise RouteChangeRefused("run_not_open", f"run {run_id} is not open")
    return run


def _check_offered(catalog: registry.RouteCatalog, route: Mapping, issue_id: str,
                   change: Optional[dict] = None) -> None:
    status = catalog.status(route["provider"], route["model"])
    if not status.offered:
        raise RouteChangeRefused(
            "route_not_offered",
            f"route {route['provider']}/{route['model']} for {issue_id} is not offered: {status.detail}",
            change=change)


def propose_route_change(
    conn: sqlite3.Connection, run_id: str, routes: Mapping[str, Mapping], *,
    catalog: Optional[registry.RouteCatalog] = None,
) -> dict:
    """A change of some required issues' routes, for the owner to confirm. Writes nothing.

    The change names each issue's current and new route and the digest of the run's terms it
    was made against. Confirm it with :func:`confirm_route_change` and its ``digest``.
    """
    from hermes_cli.kanban_epic_run_start import ProposalError, validate_route
    run = _open_run(conn, run_id)
    terms = _loads(run["terms"])
    catalog = catalog if catalog is not None else registry.load_catalog(conn)
    required = {r.get("issue_id") for r in terms.get("required") or () if isinstance(r, Mapping)}
    items = []
    for issue_id in sorted(routes):
        if issue_id not in required:
            raise ProposalError(f"issue {issue_id} is not in run {run_id}'s required set")
        new = validate_route(routes[issue_id], what=f"route for {issue_id}")
        _check_offered(catalog, new, issue_id)
        old = route_for(terms, issue_id)
        if old != new:
            items.append({"issue_id": issue_id, "from": old, "to": new})
    if not items:
        raise RouteChangeRefused("no_change", "every named issue is already on that route")
    change = {"kind": "route_change", "run_id": run_id, "terms_digest": _digest(terms), "changes": items}
    change["digest"] = _change_digest(change)
    return change


def confirm_route_change(
    conn: sqlite3.Connection, change: Mapping, *, confirmed_digest: str,
    catalog: Optional[registry.RouteCatalog] = None,
) -> None:
    """Apply a confirmed route change to the run's terms, in one write transaction.

    Refused with ``proposal_changed`` when ``confirmed_digest`` is not this change's digest or
    the run's terms moved since it was proposed, and with ``route_not_offered`` when a new
    route is no longer offered. The next attempt of each issue spawns on its new route.
    """
    from hermes_cli import kanban_epic_runs as runs
    change = dict(change)
    digest = _change_digest(change)
    if confirmed_digest != digest or change.get("digest") != digest:
        raise RouteChangeRefused("proposal_changed",
                                 "The route change differs from the one confirmed; confirm it again.",
                                 change=change)
    catalog = catalog if catalog is not None else registry.load_catalog(conn)
    # Nested is allowed: a chat confirmation is applied inside the run step's transaction (bead 6.3).
    with runs._write_txn(conn, allow_nested=True):
        run = _open_run(conn, str(change["run_id"]))
        terms = _loads(run["terms"])
        if _digest(terms) != change["terms_digest"]:
            raise RouteChangeRefused("proposal_changed",
                                     "The run's terms changed after this route change was proposed; "
                                     "propose it again.", change=change)
        overrides = dict((terms.get("routes") or {}).get("overrides") or {})
        for item in change["changes"]:
            _check_offered(catalog, item["to"], item["issue_id"], change)
            for req in terms.get("required") or ():
                if isinstance(req, Mapping) and req.get("issue_id") == item["issue_id"]:
                    req["route"] = dict(item["to"])
                    req["route_override"] = True
            overrides[item["issue_id"]] = dict(item["to"])
        terms["routes"] = {**(terms.get("routes") or {}), "overrides": dict(sorted(overrides.items()))}
        conn.execute("UPDATE epic_runs SET terms = ?, updated_at = ? WHERE id = ?",
                     (runs._canonical(terms), runs._now(), run["id"]))
        runs._insert_event(conn, run["id"], CHANGED_EVENT,
                           {"digest": digest, "changes": change["changes"]})


__all__ = [
    "CHANGED_EVENT", "CHECK_NAME", "ROUTE_UNAVAILABLE", "RouteChangeRefused", "admission_check",
    "apply_attempt_route", "attempt_route", "confirm_route_change", "install_admission_check",
    "propose_route_change", "route_for",
]
