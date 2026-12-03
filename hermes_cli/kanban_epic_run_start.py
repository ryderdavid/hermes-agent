"""Starting an epic run from a chat: the proposal and its bound confirmation (hermes-agent-dkt.12).

Design Decisions 2, 4 and 14 of ``beads-epic-runner``, and Decision 15's kickoff paragraph.
This is the run's creation path; the conversational agent (bead 5.1) sits on top of it.

1. :func:`propose_run` refuses while the epic has an unfinished run (pointing to it), then
   :func:`build_proposal` reads the epic's open child issues from Beads (read only, through
   :class:`RepoReader`) and the fork branch's head, and builds one proposal: repository, fork
   branch, staging target, required issues with each criterion's probe and each issue's Beads
   description, design and notes (what its run worker is told), the epic's own description,
   design and notes (``epic_text``: context every run worker is given), the deploy grant, the
   default worker route and per-issue overrides (with the routes offered and why others are
   not), every issue's scope, the expected width with its limit and why it is lower, and the
   unresolved choices. A chosen route that is not approved, in the plan and qualified
   (:mod:`hermes_cli.kanban_epic_routes`) is a blocking unresolved choice. Probes, routes and
   extra scopes come from the chat agent as input; their shape is validated here. A route
   change after confirmation is :mod:`hermes_cli.kanban_epic_run_routes`.
2. The proposal carries a ``digest`` over every material term (everything but the digest).
   A person confirms that digest. :func:`confirm_start` re-reads Beads and the branch and
   rebuilds the proposal before applying a confirmation, so a term that changed since the
   person saw it (an issue, its description, the epic's description, a criterion, a probe, a
   scope, a route, the base SHA...) refuses
   the earlier confirmation with ``proposal_changed`` and hands back the new proposal to ask
   again. A blocking unresolved choice also refuses (``unresolved``).
3. :func:`confirm_proposal` applies a confirmation in one write transaction: the run (origin
   ``{session_id, home}``, terms = the confirmed proposal plus ``width_limit``, base SHA and
   ``expected_head``), the requirement rows, each requirement's scope, the frozen snapshot and
   its digest, the ``confirmation`` Beads health check, and a ``run_confirmed`` event. If any
   step fails nothing is written and the snapshot folder is removed. Run cards are created later
   by the run step; ``card_limits`` (Durability Decision 4) are resolved now into the terms for it.
4. One unfinished run per epic: checked here, and enforced by the partial unique index
   ``idx_epic_runs_one_unfinished`` on ``epic_runs(epic_id) WHERE ended_at IS NULL``.

**The integration branch** (hermes-agent-dkt.43, :mod:`hermes_cli.kanban_run_branches`). The
proposal shows the branch the run will own, ``<prefix><run id>`` (``kanban.run_integration_prefix``,
default ``epic/``); the run ID is assigned at confirmation, which creates that branch at the base
SHA (create-only, so no existing branch moves) and records it as ``terms["integration_ref"]``.
Publication later publishes from it to the fork branch. The run never moves the fork branch
locally, so a fork branch checked out in the owner's working copy (the usual case) does not block
a run; the checked-out refusal guards the run's own integration branch before every swap
(:mod:`hermes_cli.kanban_run_integrate`).

Scopes are mandatory in spirit: admission runs an unscoped issue alone, so a missing scope is
always surfaced as an unresolved choice ("issue X has no scope, so it will run alone").
"""

from __future__ import annotations

import hashlib
import json
import re
import shutil
import sqlite3
from pathlib import Path
from typing import Any, Iterable, Mapping, Optional, Sequence

PROPOSAL_VERSION = 1
PROBE_WHERE = ("checkout", "staging", "observation")
OPEN_STATUSES = ("open", "in_progress", "blocked")
# The Beads text a run worker is given (hermes-agent-dkt.62): material terms, frozen in the snapshot.
ISSUE_TEXT_FIELDS = ("description", "design", "notes")
CONFIRMED_EVENT = "run_confirmed"
_PROBE_KEYS = frozenset({"check", "expected", "where", "command", "observer"})
_SCOPE_LINE = re.compile(r"^\s*[-*]?\s*\**\s*(?:scope|paths)\s*\**\s*:\s*(.+)$", re.IGNORECASE | re.MULTILINE)
_BULLET = re.compile(r"^\s*(?:[-*•]|\d+[.)])\s+(.*\S)\s*$")


class ProposalError(ValueError):
    """Bad input to the proposal (a malformed probe, an unknown issue, unreadable Beads)."""


class StartRefused(Exception):
    """The run was not started. ``reason`` is ``run_unfinished``, ``proposal_changed``,
    ``unresolved`` or ``branch_checked_out``; ``run_id`` names the unfinished run; ``proposal``
    is the one to ask about."""

    def __init__(self, reason: str, message: str, *, run_id: Optional[str] = None,
                 run_status: Optional[str] = None, proposal: Optional[dict] = None):
        super().__init__(message)
        self.reason = reason
        self.run_id = run_id
        self.run_status = run_status
        self.proposal = proposal


# --------------------------------------------------------------------------
# Reading Beads and the repository (read only)
# --------------------------------------------------------------------------

class RepoReader:
    """Reads one repository's Beads epic and Git branch. Only read commands are run."""

    def __init__(self, repo_path: str, *, bd: Optional[str] = None, env: Optional[dict] = None,
                 runner=None, timeout: float = 60.0):
        from hermes_cli.beads_health import _make_bd
        self._bd = _make_bd(str(repo_path), bd=bd, env=env, timeout=timeout, runner=runner)

    def _issue(self, issue_id: str) -> Optional[dict]:
        data, err = self._bd.bd_json("show", issue_id)
        if err or not isinstance(data, list) or not data:
            return None
        return data[0]

    def epic(self, epic_id: str) -> dict:
        issue = self._issue(epic_id)
        if issue is None:
            raise ProposalError(f"Beads has no issue {epic_id} in this repository")
        return issue

    def open_children(self, epic_id: str) -> list[dict]:
        data, err = self._bd.bd_json("list", "--parent", epic_id, "--status", ",".join(OPEN_STATUSES),
                                     "--limit", "0")
        if err or not isinstance(data, list):
            raise ProposalError(f"could not list the open issues of {epic_id}: {err or 'no answer'}")
        return data

    def statuses(self, issue_ids: Iterable[str]) -> dict[str, str]:
        out = {}
        for issue_id in sorted(set(issue_ids)):
            issue = self._issue(issue_id)
            out[issue_id] = str(issue.get("status")) if issue else "unknown"
        return out

    def head(self, branch: str) -> str:
        proc = self._bd.git("rev-parse", "--verify", f"{branch}^{{commit}}")
        sha = (proc.stdout or "").strip()
        if proc.returncode != 0 or not sha:
            raise ProposalError(f"fork branch {branch!r} does not resolve to a commit")
        return sha

    def identity(self) -> Optional[str]:
        proc = self._bd.git("remote", "get-url", "origin")
        if proc.returncode != 0:
            return None
        return (proc.stdout or "").strip() or None


# --------------------------------------------------------------------------
# Validation and parsing
# --------------------------------------------------------------------------

def _text(value: Any, what: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ProposalError(f"{what} must be a non-empty string")
    return value.strip()


def validate_probe(probe: Any, *, what: str = "probe") -> dict:
    """A probe: ``check`` (what it checks), ``expected`` (the expected result) and ``where``
    (``checkout``, ``staging`` or ``observation``), with an optional ``command`` and, for an
    observation, the ``observer`` who makes it (default ``owner``)."""
    if not isinstance(probe, Mapping):
        raise ProposalError(f"{what} must be an object")
    unknown = set(probe) - _PROBE_KEYS
    if unknown:
        raise ProposalError(f"{what} has unknown fields: {', '.join(sorted(unknown))}")
    where = probe.get("where")
    if where not in PROBE_WHERE:
        raise ProposalError(f"{what}.where must be one of {', '.join(PROBE_WHERE)}")
    out = {"check": _text(probe.get("check"), f"{what}.check"),
           "expected": _text(probe.get("expected"), f"{what}.expected"), "where": where}
    if probe.get("command") is not None:
        out["command"] = _text(probe["command"], f"{what}.command")
    if where == "observation":
        out["observer"] = _text(probe.get("observer") or "owner", f"{what}.observer")
    elif probe.get("observer") is not None:
        raise ProposalError(f"{what}.observer applies only to an observation")
    return out


def validate_route(route: Any, *, what: str = "route") -> dict:
    """A worker route: a provider plus a model (the registry is :mod:`hermes_cli.kanban_epic_routes`)."""
    if not isinstance(route, Mapping) or set(route) - {"provider", "model"}:
        raise ProposalError(f"{what} must be an object with provider and model")
    return {"provider": _text(route.get("provider"), f"{what}.provider"),
            "model": _text(route.get("model"), f"{what}.model")}


def criteria_from_text(text: Optional[str]) -> list[str]:
    """Acceptance criteria written in Beads: bullet or numbered lines, else the whole text."""
    if not text or not text.strip():
        return []
    items = [m.group(1).strip() for line in text.splitlines() if (m := _BULLET.match(line))]
    return items or [" ".join(text.split())]


def scope_from_text(text: Optional[str]) -> list[str]:
    """Paths from ``Scope: a/b.py, c/`` (or ``Paths:``) lines in an issue's text."""
    paths: list[str] = []
    for match in _SCOPE_LINE.finditer(text or ""):
        for token in re.split(r"[,;\s]+", match.group(1)):
            token = token.strip("`'\"*").rstrip(".:")
            if token and token.lower() != "and":
                paths.append(token)
    from hermes_cli.kanban_run_admission import normalise_scope
    return normalise_scope(paths)


def _blocking_deps(issue: Mapping) -> list[str]:
    deps = issue.get("dependencies") or []
    return sorted({str(d.get("depends_on_id")) for d in deps
                   if isinstance(d, Mapping) and d.get("type") == "blocks" and d.get("depends_on_id")})


def _priority(issue: Mapping) -> int:
    value = issue.get("priority")
    return value if isinstance(value, int) and not isinstance(value, bool) else 99


# --------------------------------------------------------------------------
# Width: how many required issues could start at once
# --------------------------------------------------------------------------

def expected_width(required: Sequence[Mapping], dep_status: Mapping[str, str],
                   limit: int) -> dict:
    """The most required issues that could run at once now, given dependencies and scopes,
    capped by ``limit``. ``reasons`` names what holds each other issue back (``dependency``,
    ``scope_overlap``, ``unscoped``), plus ``width_limit`` when the limit caps the width, or
    ``few_issues`` when the width is lower than the limit and nothing else explains it.

    An issue is ready when each issue it depends on is closed (a required dependency is open by
    definition). Ready scoped issues are taken in priority order while their scopes do not
    overlap, as admission would; an unscoped issue runs alone (Decision 11).
    """
    from hermes_cli.kanban_run_admission import scopes_overlap
    required_ids = {r["issue_id"] for r in required}
    reasons: list[dict] = []
    ready = []
    for req in required:
        waits = [d for d in req["depends_on"] if d in required_ids or dep_status.get(d, "unknown") != "closed"]
        if waits:
            named = ", ".join(f"{d} ({'in this run' if d in required_ids else dep_status.get(d, 'unknown')})"
                              for d in waits)
            reasons.append({"code": "dependency", "issue_id": req["issue_id"],
                            "detail": f"{req['issue_id']} waits on {named}"})
        else:
            ready.append(req)
    ready.sort(key=lambda r: (r["priority"], r["issue_id"]))
    chosen: list[Mapping] = []
    unscoped = [r for r in ready if not r["scope"]]
    for req in ready:
        if not req["scope"]:
            continue
        clash = next((c for c in chosen if scopes_overlap(req["scope"], c["scope"])), None)
        if clash is not None:
            reasons.append({"code": "scope_overlap", "issue_id": req["issue_id"],
                            "detail": f"{req['issue_id']}'s scope overlaps {clash['issue_id']}'s"})
        else:
            chosen.append(req)
    for req in unscoped:
        reasons.append({"code": "unscoped", "issue_id": req["issue_id"],
                        "detail": f"{req['issue_id']} has no scope, so it runs alone"})
    start = [r["issue_id"] for r in chosen] or [r["issue_id"] for r in unscoped[:1]]
    if len(start) > limit:
        reasons.append({"code": "width_limit", "issue_id": None,
                        "detail": f"{len(start)} issues could start, and the width limit is {limit}"})
        start = start[:limit]
    elif len(start) < limit and not reasons:
        reasons.append({"code": "few_issues", "issue_id": None,
                        "detail": f"only {len(start)} required issue(s) exist to start"})
    return {"limit": limit, "expected": len(start), "start_now": start,
            "ready": [r["issue_id"] for r in ready], "reasons": reasons}


def default_width_limit(required_count: int) -> int:
    """No limit given: the host's running-worker cap, else one lane per required issue."""
    from hermes_cli.kanban_run_admission import configured_capacity
    cap = configured_capacity().max_in_progress
    return max(1, cap if isinstance(cap, int) and cap > 0 else required_count)


def _kanban_config() -> Mapping:
    from hermes_cli.config import load_config_readonly
    from hermes_cli.config_backend import ConfigBackendUnavailable
    try:
        kanban = (load_config_readonly() or {}).get("kanban")
    except ConfigBackendUnavailable:
        return {}
    return kanban if isinstance(kanban, Mapping) else {}


# --------------------------------------------------------------------------
# The proposal
# --------------------------------------------------------------------------

def _canonical(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"))


def proposal_digest(proposal: Mapping) -> str:
    """SHA-256 over every material term: the whole proposal except its own digest."""
    return hashlib.sha256(_canonical({k: v for k, v in proposal.items() if k != "digest"}).encode()).hexdigest()


def _criteria_for(issue: Mapping, given: Optional[Sequence]) -> list[dict]:
    iid = str(issue["id"])
    if given is None:
        texts = criteria_from_text(issue.get("acceptance_criteria"))
        return [{"id": f"{iid}#c{n}", "text": t, "probe": None} for n, t in enumerate(texts, 1)]
    if not isinstance(given, Sequence) or isinstance(given, (str, bytes)):
        raise ProposalError(f"criteria for {iid} must be a list")
    out = []
    for n, item in enumerate(given, 1):
        if not isinstance(item, Mapping) or set(item) - {"criterion", "probe"}:
            raise ProposalError(f"criterion {n} of {iid} must be an object with criterion and probe")
        probe = item.get("probe")
        out.append({"id": f"{iid}#c{n}", "text": _text(item.get("criterion"), f"criterion {n} of {iid}"),
                    "probe": None if probe is None else validate_probe(probe, what=f"probe for {iid}#c{n}")})
    return out


def _issue_text(issue: Mapping) -> dict[str, str]:
    """The issue's description, design and notes as Beads holds them ("" when absent). They are
    material terms: a changed description refuses an earlier confirmation like a changed criterion."""
    return {field: str(issue.get(field) or "").strip() for field in ISSUE_TEXT_FIELDS}


def _epic_text(epic: Mapping) -> dict[str, str]:
    """The epic's own description, design and notes (hermes-agent-dkt.65): context for every run
    worker, and material terms like an issue's text."""
    return _issue_text(epic)


def _scope_for(issue: Mapping, given: Optional[Iterable[str]]) -> tuple[list[str], Optional[str]]:
    from hermes_cli.kanban_run_admission import normalise_scope
    if given is not None:
        if isinstance(given, (str, bytes)):
            raise ProposalError(f"scope for {issue['id']} must be a list of paths")
        paths = normalise_scope(str(p) for p in given)
        if paths:
            return paths, "chat"
    for field in ("description", "design", "notes"):
        paths = scope_from_text(issue.get(field))
        if paths:
            return paths, field
    return [], None


def _questions(epic_id: str, reqs: Sequence[Mapping], dep_status: Mapping[str, str], *,
               route: Optional[dict], deploy_grant: bool, staging_target: Optional[str],
               extra: Iterable[Mapping], catalog=None, overrides: Optional[Mapping] = None) -> list[dict]:
    """The proposal's unresolved choices. ``blocking`` ones refuse the confirmation."""
    questions: list[dict] = []

    def ask(key: str, question: str, *, blocking: bool, issue_id: Optional[str] = None) -> None:
        questions.append({"key": key, "issue_id": issue_id, "blocking": blocking, "question": question})

    if route is None:
        ask("no_default_route", "No default worker route is chosen.", blocking=True)
    # Only approved, in-plan, qualified routes are offered (Decision 15); say why one is not.
    chosen = ([("default", None, route)] if route is not None else []) + [
        (f"override:{iid}", iid, r) for iid, r in sorted((overrides or {}).items())]
    for where, iid, r in chosen:
        status = catalog.status(r["provider"], r["model"])
        if not status.offered:
            whose = f"the route for {iid}" if iid else "the default route"
            ask(f"route_not_offered:{where}", f"Route {r['provider']}/{r['model']} ({whose}) is not "
                f"offered: {status.detail}.", blocking=True, issue_id=iid)
    if not reqs:
        ask("no_required_issues", f"Epic {epic_id} has no open child issues to run.", blocking=True)
    if deploy_grant and not staging_target:
        ask("grant_without_target", "A staging deploy is granted, but no staging target is named.", blocking=True)
    required_ids = {r["issue_id"] for r in reqs}
    for req in reqs:
        iid = req["issue_id"]
        if not req["criteria"]:
            ask(f"no_criteria:{iid}", f"Issue {iid} has no acceptance criteria.", blocking=True, issue_id=iid)
        for c in req["criteria"]:
            if c["probe"] is None:
                ask(f"no_probe:{c['id']}", f"Criterion {c['id']} of {iid} ({c['text']}) has no probe.",
                    blocking=True, issue_id=iid)
            elif c["probe"]["where"] == "staging" and not deploy_grant:
                ask(f"staging_without_grant:{c['id']}",
                    f"Criterion {c['id']} of {iid} needs staging, and there is no deploy grant: "
                    "grant a staging deploy, or change the probe.", blocking=True, issue_id=iid)
        if not req["scope"]:
            ask(f"no_scope:{iid}", f"Issue {iid} has no scope, so it will run alone.", blocking=False, issue_id=iid)
        for d in req["depends_on"]:
            if d not in required_ids and dep_status.get(d) != "closed":
                ask(f"outside_dependency:{iid}:{d}", f"Issue {iid} waits on {d}, which is outside the run "
                    f"and {dep_status.get(d, 'unknown')}.", blocking=False, issue_id=iid)
    for n, item in enumerate(extra, 1):
        if not isinstance(item, Mapping):
            raise ProposalError("each unresolved choice must be an object")
        ask(str(item.get("key") or f"chat:{n}"), _text(item.get("question"), "unresolved question"),
            blocking=bool(item.get("blocking", True)), issue_id=item.get("issue_id"))
    return questions


def build_proposal(
    *,
    epic_id: str,
    repo_path: str,
    fork_branch: str,
    staging_target: Optional[str] = None,
    deploy_grant: bool = False,
    default_route: Optional[Mapping] = None,
    route_overrides: Optional[Mapping[str, Mapping]] = None,
    criteria: Optional[Mapping[str, Sequence]] = None,
    scopes: Optional[Mapping[str, Iterable[str]]] = None,
    required: Optional[Iterable[str]] = None,
    width_limit: Optional[int] = None,
    change_dir: Optional[str] = None,
    visuals: Iterable[str] = (),
    check_paths: Iterable[str] = (),
    check_commands: Iterable[str] = (),
    beads_dir: Optional[str] = None,
    fork_url: Optional[str] = None,
    unresolved: Iterable[Mapping] = (),
    kanban_config: Optional[Mapping] = None,
    reader: Optional[RepoReader] = None,
    route_catalog=None,
) -> dict:
    """Build the proposal for one epic. Reads Beads and Git only; writes nothing.

    ``criteria`` maps an issue ID to the chat agent's ``[{"criterion", "probe"}]``; an issue
    without an entry gets its Beads acceptance criteria with no probe (a blocking unresolved
    choice). ``scopes`` maps an issue ID to repository paths; without one, a ``Scope:`` line in
    the issue's description, design or notes is used. ``required`` narrows the required set to
    some of the open child issues (default: all). ``unresolved`` adds the chat agent's own
    questions (``{"key", "question", "blocking"=True}``). ``route_catalog`` is the route registry
    (:func:`hermes_cli.kanban_epic_routes.load_catalog`); without one, no route is qualified, so
    none is offered. :func:`propose_run` and :func:`confirm_start` load it from the board.
    """
    epic_id = _text(epic_id, "epic_id")
    repo_path = str(Path(_text(repo_path, "repo_path")).expanduser().resolve())
    fork_branch = _text(fork_branch, "fork_branch")
    if not isinstance(deploy_grant, bool):
        raise ProposalError("deploy_grant must be true or false")
    reader = reader or RepoReader(repo_path)
    epic = reader.epic(epic_id)
    children = {str(i["id"]): i for i in reader.open_children(epic_id)
                if str(i.get("issue_type") or "") != "epic"}
    criteria, scopes, overrides = dict(criteria or {}), dict(scopes or {}), dict(route_overrides or {})
    ids = sorted(children) if required is None else sorted({str(i) for i in required})
    for label, keys in (("required", ids), ("criteria", criteria), ("scopes", scopes),
                        ("route_overrides", overrides)):
        unknown = sorted(set(map(str, keys)) - set(children))
        if unknown:
            raise ProposalError(f"{label} names issues that are not open children of {epic_id}: "
                                f"{', '.join(unknown)}")
    if set(overrides) - set(ids):
        raise ProposalError("a route override names an issue outside the required set")

    route = None if default_route is None else validate_route(default_route, what="default_route")
    reqs = []
    for iid in ids:
        issue = children[iid]
        scope, source = _scope_for(issue, scopes.get(iid))
        reqs.append({"issue_id": iid, "title": str(issue.get("title") or ""), **_issue_text(issue),
                     "priority": _priority(issue),
                     "depends_on": _blocking_deps(issue), "scope": scope, "scope_source": source,
                     "route": validate_route(overrides[iid], what=f"route for {iid}") if iid in overrides else route,
                     "route_override": iid in overrides, "criteria": _criteria_for(issue, criteria.get(iid))})
    required_ids = {r["issue_id"] for r in reqs}
    outside = sorted({d for r in reqs for d in r["depends_on"] if d not in required_ids})
    dep_status = reader.statuses(outside) if outside else {}
    from hermes_cli import kanban_epic_routes as route_registry
    if kanban_config is None:
        kanban_config = _kanban_config()
    if route_catalog is None:
        route_catalog = route_registry.load_catalog(None, kanban_config)
    route_overrides = {k: validate_route(v, what=f"route for {k}") for k, v in sorted(overrides.items())}
    questions = _questions(epic_id, reqs, dep_status, route=route, deploy_grant=deploy_grant,
                           staging_target=staging_target, extra=unresolved, catalog=route_catalog,
                           overrides=route_overrides)

    if width_limit is None:
        width_limit = default_width_limit(len(reqs))
    if not isinstance(width_limit, int) or isinstance(width_limit, bool) or width_limit < 1:
        raise ProposalError("width_limit must be a positive integer")

    from hermes_cli.kanban_budget import card_limits

    proposal = {
        "version": PROPOSAL_VERSION,
        "epic_id": epic_id,
        "epic_title": str(epic.get("title") or ""),
        "epic_text": _epic_text(epic),
        "repo": {"path": repo_path, "identity": reader.identity(), "fork_branch": fork_branch,
                 "base_sha": reader.head(fork_branch), "staging_target": staging_target},
        "deploy_grant": deploy_grant,
        "routes": {"default": route, "overrides": route_overrides},
        "route_offers": route_catalog.offers([r for r in [route, *route_overrides.values()] if r]),
        "required": reqs,
        "outside_dependencies": dep_status,
        "width": expected_width(reqs, dep_status, width_limit),
        "unresolved": questions,
        "card_limits": card_limits(kanban_config).as_dict(),
        "beads": {"repo_path": repo_path, "beads_dir": beads_dir, "fork_url": fork_url},
        "snapshot": {"change_dir": None if change_dir is None else str(Path(change_dir).expanduser().resolve()),
                     "visuals": sorted(set(visuals)), "check_paths": sorted(set(check_paths)),
                     "check_commands": list(check_commands)},
    }
    proposal["integration"] = _integration_terms(repo_path, fork_branch, kanban_config, questions)
    proposal["digest"] = proposal_digest(proposal)
    return proposal


def _integration_terms(repo_path: str, fork_branch: str, kanban_config: Mapping, questions: list) -> dict:
    """The run's own integration branch as the proposal shows it."""
    from hermes_cli import kanban_run_branches as branches
    prefix = kanban_config.get("run_integration_prefix")
    prefix = branches.DEFAULT_PREFIX if prefix is None else str(prefix).strip()
    if not prefix or not branches.valid_prefix(prefix):
        raise ProposalError(f"kanban.run_integration_prefix {prefix!r} does not make a valid branch name")
    return {"prefix": prefix, "branch": branches.integration_branch(prefix, branches.RUN_ID_PLACEHOLDER),
            "publishes_to": fork_branch}


# --------------------------------------------------------------------------
# One unfinished run per epic
# --------------------------------------------------------------------------

def unfinished_run(conn: sqlite3.Connection, epic_id: str) -> Optional[sqlite3.Row]:
    """The epic's unfinished run (active, paused or incomplete: not ended), if any."""
    return conn.execute(
        "SELECT * FROM epic_runs WHERE epic_id = ? AND ended_at IS NULL ORDER BY created_at LIMIT 1",
        (epic_id,),
    ).fetchone()


def _refuse_unfinished(run: sqlite3.Row) -> StartRefused:
    return StartRefused(
        "run_unfinished",
        f"Epic {run['epic_id']} already has an unfinished run, {run['id']} ({run['status']}). "
        "Use that run instead of starting another.",
        run_id=run["id"], run_status=run["status"])


def propose_run(conn: sqlite3.Connection, **kwargs: Any) -> dict:
    """:func:`build_proposal`, unless the epic already has an unfinished run: then
    :class:`StartRefused` (``run_unfinished``) names that run."""
    run = unfinished_run(conn, str(kwargs.get("epic_id") or ""))
    if run is not None:
        raise _refuse_unfinished(run)
    return build_proposal(**_with_route_catalog(conn, kwargs))


def _with_route_catalog(conn: sqlite3.Connection, kwargs: Mapping[str, Any]) -> dict:
    """The build inputs, with the board's route registry unless the caller gave one."""
    out = dict(kwargs)
    if out.get("route_catalog") is None:
        from hermes_cli import kanban_epic_routes as route_registry
        out["route_catalog"] = route_registry.load_catalog(conn, out.get("kanban_config"))
    return out


# --------------------------------------------------------------------------
# The bound confirmation
# --------------------------------------------------------------------------

def _check_origin(origin: Any) -> dict:
    if not isinstance(origin, Mapping):
        raise ProposalError("origin must name the chat's session_id and home")
    # The home as the chat's Threads compares it: resolved (hermes-agent-dkt.26).
    return {"session_id": _text(origin.get("session_id"), "origin.session_id"),
            "home": str(Path(_text(origin.get("home"), "origin.home")).expanduser().resolve())}


def _required_set(proposal: Mapping) -> list[dict]:
    return [{"issue_id": r["issue_id"], "title": r["title"], "criteria": r["criteria"],
             "scope": r["scope"], "route": r["route"], "depends_on": r["depends_on"],
             **{f: r.get(f) or "" for f in ISSUE_TEXT_FIELDS}}
            for r in proposal["required"]]


def _epic_record(proposal: Mapping) -> Optional[dict]:
    """The epic's frozen text for the snapshot's ``epic.json``; ``None`` for a proposal made before
    hermes-agent-dkt.65 (no ``epic_text``), whose snapshot then has no such file."""
    text = proposal.get("epic_text")
    if not isinstance(text, Mapping):
        return None
    return {"epic_id": proposal["epic_id"], "title": proposal.get("epic_title") or "",
            **{f: str(text.get(f) or "") for f in ISSUE_TEXT_FIELDS}}


def confirm_proposal(
    conn: sqlite3.Connection,
    proposal: Mapping,
    *,
    confirmed_digest: str,
    origin: Mapping,
    board_root: str,
) -> str:
    """Apply a person's confirmation of ``proposal``; return the new run's ID.

    Refused (:class:`StartRefused`) when ``confirmed_digest`` is not the digest of this exact
    proposal (``proposal_changed``), when a blocking choice is unresolved (``unresolved``), or
    when the epic has an unfinished run (``run_unfinished``). Otherwise one write transaction
    creates everything; see the module docstring.
    """
    from hermes_cli import kanban_epic_run_beads_health as beads_health
    from hermes_cli import kanban_epic_runs as runs
    from hermes_cli import kanban_epic_snapshot as snapshot
    from hermes_cli import kanban_run_admission as admission
    from hermes_cli import kanban_run_branches as branches

    origin = _check_origin(origin)
    digest = proposal_digest(proposal)
    if confirmed_digest != digest or proposal.get("digest") != digest:
        raise StartRefused("proposal_changed",
                           "The proposal changed after it was confirmed; confirm the new proposal.",
                           proposal=dict(proposal))
    blocking = [q for q in proposal["unresolved"] if q["blocking"]]
    if blocking:
        raise StartRefused("unresolved", "Resolve these before the run can start: "
                           + " ".join(q["question"] for q in blocking), proposal=dict(proposal))
    snap = proposal["snapshot"]
    if not snap.get("change_dir"):
        raise ProposalError("the proposal names no OpenSpec change folder to snapshot")

    run_id: Optional[str] = None
    created: Optional[tuple[str, str, str]] = None  # (git dir, ref, sha) of the branch made here
    terms = {**proposal, "width_limit": proposal["width"]["limit"]}
    try:
        with runs._write_txn(conn):
            existing = unfinished_run(conn, proposal["epic_id"])
            if existing is not None:
                raise _refuse_unfinished(existing)
            base = proposal["repo"]["base_sha"]
            run_id = runs.create_run(conn, epic_id=proposal["epic_id"], repo=proposal["repo"]["path"],
                                     base_sha=base, expected_head=base, terms=terms, origin=origin)
            branch = branches.integration_branch(proposal["integration"]["prefix"], run_id)
            terms = {**terms, "integration_branch": branch, "integration_ref": branches.as_ref(branch)}
            conn.execute("UPDATE epic_runs SET terms = ? WHERE id = ?", (runs._canonical(terms), run_id))
            now = runs._now()
            for req in proposal["required"]:
                conn.execute(
                    "INSERT INTO epic_run_requirements (run_id, issue_id, title, created_at, updated_at) "
                    "VALUES (?, ?, ?, ?, ?)", (run_id, req["issue_id"], req["title"], now, now))
                admission.set_requirement_scope(conn, run_id, req["issue_id"], req["scope"])
            frozen = snapshot.freeze_snapshot(
                conn, run_id, board_root=board_root, repo=proposal["repo"]["path"],
                change_dir=snap["change_dir"], visuals=snap["visuals"], required_set=_required_set(proposal),
                epic=_epic_record(proposal), check_paths=snap["check_paths"], check_commands=snap["check_commands"])
            beads_health.request_beads_health(conn, run_id, "confirmation")
            runs._insert_event(conn, run_id, CONFIRMED_EVENT, {
                "proposal_digest": digest, "snapshot_digest": frozen.digest, "origin": origin,
                "base_sha": base, "required": [r["issue_id"] for r in proposal["required"]],
                "expected_width": proposal["width"]["expected"], "width_limit": proposal["width"]["limit"],
                "integration_branch": branch})
            # Last, so a failure above leaves no branch; a failed commit below removes it again.
            git_dir = branches.git_common_dir(proposal["repo"]["path"])
            branches.create_branch(git_dir, terms["integration_ref"], base)
            created = (git_dir, terms["integration_ref"], base)
    except sqlite3.IntegrityError:
        _remove_branch(created)
        _remove_run_dir(board_root, run_id)
        existing = unfinished_run(conn, proposal["epic_id"])
        if existing is not None:
            raise _refuse_unfinished(existing) from None
        raise
    except BaseException:
        _remove_branch(created)
        _remove_run_dir(board_root, run_id)
        raise
    # Step the new run now (its Beads health check), not on the next tick (hermes-agent-dkt.61).
    from hermes_cli.kanban_run_wake import request_wake
    request_wake("run_confirmed")
    return run_id


def _remove_branch(created: Optional[tuple[str, str, str]]) -> None:
    """Drop the integration branch a rolled-back confirmation created (only while unmoved)."""
    if created is not None:
        from hermes_cli import kanban_run_branches as branches
        branches.remove_branch(*created)


def _remove_run_dir(board_root: str, run_id: Optional[str]) -> None:
    """Drop the snapshot a rolled-back confirmation left on disk."""
    if not run_id:
        return
    from hermes_cli import kanban_epic_snapshot as snapshot
    path = snapshot.run_dir(board_root, run_id)
    if path.exists():
        snapshot._unseal(path)
        shutil.rmtree(path, ignore_errors=True)


def confirm_start(
    conn: sqlite3.Connection,
    *,
    confirmed_digest: str,
    origin: Mapping,
    board_root: str,
    **build_kwargs: Any,
) -> str:
    """Re-read Beads and the branch, rebuild the proposal from the same chat inputs, and apply
    the confirmation only if nothing material changed since the person saw it. A change
    refuses with ``proposal_changed`` and carries the new proposal, to ask again."""
    run = unfinished_run(conn, str(build_kwargs.get("epic_id") or ""))
    if run is not None:
        raise _refuse_unfinished(run)
    fresh = build_proposal(**_with_route_catalog(conn, build_kwargs))
    return confirm_proposal(conn, fresh, confirmed_digest=confirmed_digest, origin=origin,
                            board_root=board_root)


__all__ = [
    "CONFIRMED_EVENT", "ISSUE_TEXT_FIELDS", "PROBE_WHERE", "ProposalError", "RepoReader", "StartRefused",
    "build_proposal", "confirm_proposal", "confirm_start", "criteria_from_text", "expected_width",
    "proposal_digest", "propose_run", "scope_from_text", "unfinished_run", "validate_probe",
    "validate_route",
]
