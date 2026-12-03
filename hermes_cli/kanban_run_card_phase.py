"""The run step creates one run card per required issue (hermes-agent-dkt.46).

Kickoff (:func:`hermes_cli.kanban_epic_run_start.confirm_proposal`) writes the run's requirement
rows but no cards. The ``run_cards`` run phase creates them once the run's Beads health check has
passed, each through :func:`hermes_cli.kanban_run_cards.create_run_card` (the task, its trusted
requirement link and ``chat_origin`` in one transaction). Every card gets:

* a ``worktree`` workspace on the run's repository (each attempt's checkout is made from it,
  :mod:`hermes_cli.kanban_run_checkouts`);
* the run-worker assignee, :func:`run_worker_assignee`;
* the confirmed card limits, ``terms["card_limits"]``: ``max_runtime_seconds`` (the dispatcher reads
  the card's own value) and ``max_turns`` as the card's turn override (``goal_max_turns``, which
  :func:`hermes_cli.kanban_budget.card_limits` reads first);
* its confirmed route as the card's model and provider (bead 6.1 re-applies it on every attempt);
* a body holding the issue's Beads description, design and notes as the run froze them (terms and
  snapshot, never re-read from Beads), together capped at :data:`ISSUE_TEXT_CAP` characters with an
  explicit truncation marker pointing at the snapshot's ``required-set.json`` (hermes-agent-dkt.62),
  then its acceptance criteria, scope and prerequisites;
* a parent link from each recorded ``depends_on`` card in the run, so it starts in ``todo``. That is
  4.2's readiness rule: :mod:`hermes_cli.kanban_run_release` links the same pairs and holds a
  dependant until its prerequisites are integrated.

Prerequisites are created before their dependants. Repair rows (``repair_of`` set) never get a
card here: integration creates those (4.1). The run step runs each run in one write transaction and
``create_run_card`` returns a requirement's existing card, so a restart mid-creation leaves either
no new cards or all of them, and never a duplicate.
"""

from __future__ import annotations

import sqlite3
from typing import Mapping, Optional

from hermes_cli import kanban_epic_runs as runs

PHASE_NAME = "run_cards"
# Shared by the description, design and notes, in that order. Over three times the longest description
# on Hermes's own Beads board (about 1,800 characters), so real instructions arrive whole, and it leaves
# room for the criteria inside the 8 KiB the worker context shows of a card body
# (kanban_db_context._CTX_MAX_BODY_BYTES). The budget shrinks further when the rest of the body is long,
# so that cap never cuts the criteria. The snapshot (mounted read-only in the worker) holds the full text.
ISSUE_TEXT_CAP = 6000
_LABEL_SUFFIX = " (from Beads, frozen when the run was confirmed):"
_ISSUE_TEXT_LABELS = (("description", "Issue description"), ("design", "Design"), ("notes", "Notes"))


def run_worker_assignee() -> str:
    """The profile the dispatcher spawns run workers as: ``kanban.default_assignee`` when it names
    a profile this home may claim (the dispatcher's own fallback for unassigned cards), else this
    home's active profile, which hosts the dispatcher and the run step."""
    from hermes_cli.kanban_db_dispatch import _resolve_default_assignee
    try:
        from hermes_cli.config import load_config_readonly
        kanban_cfg = (load_config_readonly() or {}).get("kanban") or {}
    except Exception:
        kanban_cfg = {}
    name = _resolve_default_assignee(kanban_cfg.get("default_assignee") if isinstance(kanban_cfg, Mapping) else None)
    if name:
        return name
    try:
        from hermes_cli.profiles import get_active_profile_name
        return get_active_profile_name() or "default"
    except Exception:
        return "default"


def _creation_order(rows: list[sqlite3.Row], deps: Mapping[str, list[str]]) -> list[sqlite3.Row]:
    """Requirement rows with each prerequisite before its dependants (kickoff order otherwise).
    A dependency cycle cannot hold anyone back: what is left is appended in kickoff order."""
    pending = {r["issue_id"]: r for r in rows}
    ordered: list[sqlite3.Row] = []
    while pending:
        ready = [r for iid, r in pending.items() if not any(d in pending for d in deps.get(iid, []) if d != iid)]
        for row in ready or list(pending.values()):
            ordered.append(pending.pop(row["issue_id"]))
    return ordered


def _required_terms(terms: Mapping) -> dict[str, Mapping]:
    return {str(r["issue_id"]): r for r in terms.get("required") or ()
            if isinstance(r, Mapping) and r.get("issue_id")}


def _marker(shown: int, total: int, full_text_at: Optional[str]) -> str:
    where = full_text_at or "the run snapshot's required-set.json"
    return f"[truncated: showing the first {shown} of {total} characters; the full text is in {where}]"


def _body(run: sqlite3.Row, issue_id: str, req: Mapping, *, snapshot_path: Optional[str] = None) -> str:
    """The card's body: what the run worker is told. Terms written before hermes-agent-dkt.62 carry
    no Beads text, and their cards get none."""
    from hermes_cli.kanban_db_context import _CTX_MAX_BODY_BYTES

    head = [f"Beads issue {issue_id} of epic {run['epic_id']}, in epic run {run['id']}."]
    tail: list[str] = []
    criteria = [c.get("text") for c in req.get("criteria") or () if isinstance(c, Mapping) and c.get("text")]
    if criteria:
        tail += ["", "Acceptance criteria:", *(f"- {c}" for c in criteria)]
    if req.get("scope"):
        tail += ["", "Scope: " + ", ".join(map(str, req["scope"]))]
    if req.get("depends_on"):
        tail += ["", "Starts after: " + ", ".join(map(str, req["depends_on"]))]

    full_text_at = f"{snapshot_path}/required-set.json" if snapshot_path else None
    texts = [(label, req[field].strip()) for field, label in _ISSUE_TEXT_LABELS
             if isinstance(req.get(field), str) and req[field].strip()]
    overhead = sum(len(f"\n\n{label}{_LABEL_SUFFIX}\n\n") + len(_marker(len(t), len(t), full_text_at))
                   for label, t in texts)
    budget = max(0, min(ISSUE_TEXT_CAP, _CTX_MAX_BODY_BYTES - len("\n".join(head + tail)) - overhead))
    middle: list[str] = []
    for label, text in texts:
        take = min(len(text), budget)
        budget -= take
        middle += ["", f"{label}{_LABEL_SUFFIX}"]
        if take == len(text):
            middle.append(text)
        else:
            middle += ([text[:take].rstrip()] if take else []) + [_marker(take, len(text), full_text_at)]
    return "\n".join(head + middle + tail)


def _limits(terms: Mapping) -> dict:
    limits = terms.get("card_limits") if isinstance(terms.get("card_limits"), Mapping) else {}
    out = {}
    for key, field in (("max_runtime_seconds", "max_runtime_seconds"), ("max_turns", "goal_max_turns")):
        value = limits.get(key)
        if isinstance(value, int) and not isinstance(value, bool) and value > 0:
            out[field] = value
    return out


def _route(terms: Mapping, issue_id: str) -> dict:
    """The confirmed route as the card's model override; none for a run without routes (6.1)."""
    from hermes_cli.kanban_epic_run_routes import route_for
    if "routes" not in terms:
        return {}
    route = route_for(terms, issue_id)
    return {} if route is None else {"model_override": route["model"], "provider_override": route["provider"]}


def create_run_cards(ctx: runs.RunStepContext, *, assignee: Optional[str] = None) -> list[str]:
    """Create the missing cards of the run's required issues; return the new task IDs. Inside the
    run step's transaction."""
    from hermes_cli.kanban_epic_run_beads_health import beads_admission_refusal
    from hermes_cli.kanban_epic_snapshot import get_snapshot
    from hermes_cli.kanban_run_cards import create_run_card
    from hermes_cli.kanban_run_release import recorded_depends_on

    rows = ctx.conn.execute(
        "SELECT issue_id, title, task_id FROM epic_run_requirements "
        "WHERE run_id = ? AND repair_of IS NULL ORDER BY id", (ctx.run_id,),
    ).fetchall()
    if all(r["task_id"] for r in rows) or beads_admission_refusal(ctx.conn, ctx.run_id) is not None:
        return []
    terms = runs._loads(ctx.run["terms"]) or {}
    required, deps = _required_terms(terms), recorded_depends_on(ctx.run)
    cards = {r["issue_id"]: r["task_id"] for r in rows if r["task_id"]}
    repo = ctx.run["repo"] or (terms.get("repo") or {}).get("path")
    assignee = assignee or run_worker_assignee()
    frozen = get_snapshot(ctx.conn, ctx.run_id)
    snapshot_path = str(frozen.path) if frozen is not None else None
    created = []
    for row in _creation_order(rows, deps):
        issue_id = row["issue_id"]
        if cards.get(issue_id):
            continue
        req = required.get(issue_id, {})
        parents = [cards[d] for d in deps.get(issue_id, []) if cards.get(d)]
        cards[issue_id] = create_run_card(
            ctx.conn, run_id=ctx.run_id, issue_id=issue_id,
            title=row["title"] or str(req.get("title") or issue_id), body=_body(ctx.run, issue_id, req, snapshot_path=snapshot_path),
            assignee=assignee, workspace_kind="worktree", workspace_path=repo, parents=parents,
            **_limits(terms), **_route(terms, issue_id),
        )
        created.append(cards[issue_id])
    return created


def _phase(ctx: runs.RunStepContext) -> None:
    create_run_cards(ctx)


def install() -> None:
    """Register the run phase (idempotent). It runs first (``kanban_run_phases.PHASE_ORDER``), before
    the claims and release phases, so a new card's dependency links and hold are settled in the same step."""
    from hermes_cli.kanban_run_phases import PHASE_ORDER
    runs.register_run_phase(PHASE_NAME, _phase, order=PHASE_ORDER[PHASE_NAME])


__all__ = ["ISSUE_TEXT_CAP", "PHASE_NAME", "create_run_cards", "install", "run_worker_assignee"]
