"""``epic_run_handoff``: how an epic-run worker ends its attempt (beads-epic-runner Decision 6).

The tool exists for run workers alone (``HERMES_EPIC_RUN_WORKER=1``). Its default handler
(:func:`save_request_on_board`, hermes-agent-dkt.17) saves the handoff request in the board
database, bound to the worker's attempt (``HERMES_KANBAN_RUN_ID`` + ``HERMES_KANBAN_CLAIM_LOCK``),
before the worker exits: summary, per-criterion evidence, the checkout's changed paths,
discoveries with item IDs, and the attempt's recorded boundary. The runner then commits the
checkout after the worker exits and stamps the card (:mod:`hermes_cli.kanban_run_handoff`). With
``blocked_on_discovery`` the attempt ends blocked on ``blocking_discovery`` instead
(:mod:`hermes_cli.kanban_run_blocked`, hermes-agent-dkt.44).
:func:`set_handoff_handler` still replaces the handler (tests).
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Callable, Optional

from tools.registry import registry, tool_error
from tools.run_worker_policy import RUN_HANDOFF_TOOL, RUN_WORKER_BOUNDARY_ENV, run_worker_active

_DISCOVERY_ITEM = {"type": "object", "properties": {
    "text": {"type": "string", "description": "What was found."},
    "criterion": {"type": "string", "description": "The confirmed criterion it affects."},
    "issue": {"type": "string", "description": "An existing Beads issue it matches."},
    "required": {"type": "boolean", "description": "Seems required, but no criterion covers it."},
    "scope": {"type": "array", "items": {"type": "string"}, "description": "Paths involved."},
}, "required": ["text"]}

EPIC_RUN_HANDOFF_SCHEMA = {
    "name": RUN_HANDOFF_TOOL,
    "description": (
        "End this epic-run attempt and hand your work to the runner. Do not commit: the runner "
        "commits the checkout's changes after you exit and names that commit in the handoff. "
        "Call this once, as your last action, then stop. If a discovery stops you from finishing, "
        "set blocked_on_discovery and describe it in blocking_discovery instead: nothing is "
        "committed or charged, and the issue resumes once that discovery is settled."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "summary": {"type": "string", "description": "What you changed and why."},
            "evidence": {
                "type": "array", "description": "Per-criterion evidence.",
                "items": {"type": "object", "properties": {
                    "criterion": {"type": "string"}, "evidence": {"type": "string"}}},
            },
            "discoveries": {
                "type": "array",
                "description": (
                    "Work found outside this issue. Name the confirmed criterion it affects (its ID, "
                    "for example 'ep-1.2#c1') when it is a regression of something already required; "
                    "set required to true when it seems required but no confirmed criterion covers it "
                    "(the owner is asked); otherwise it is filed as a follow-up."
                ),
                "items": _DISCOVERY_ITEM,
            },
            "blocked_on_discovery": {
                "type": "boolean",
                "description": "End this attempt blocked on the discovery in blocking_discovery.",
            },
            "blocking_discovery": {
                **_DISCOVERY_ITEM,
                "description": "The discovery you are blocked on (with blocked_on_discovery), named the "
                               "same way as a discovery.",
            },
        },
        "required": ["summary"],
    },
}

HandoffHandler = Callable[[dict], str]


def _changed_paths(boundary: dict) -> list[str]:
    """The checkout's changed and untracked paths, read with the recorded Git dirs. Best effort:
    the runner's commit records the authoritative list."""
    try:
        from hermes_cli.kanban_run_worker import RunWorkerBoundary, _git
        result = _git(RunWorkerBoundary.from_dict(boundary), "status", "--porcelain", "-z",
                      "--untracked-files=all")
    except Exception:
        return []
    if result.returncode != 0:
        return []
    paths, records = [], iter(result.stdout.split("\0"))
    for record in records:
        if len(record) > 3:
            paths.append(record[3:])
            if record[0] in "RC":
                next(records, None)  # the rename's source path
    return paths


def save_request_on_board(args: dict) -> str:
    from hermes_cli.kanban_attempt import binding_from_worker_env
    from hermes_cli.kanban_db_connect import connect_closing
    from hermes_cli.kanban_run_handoff import HandoffError, save_request

    task_id = (os.environ.get("HERMES_KANBAN_TASK") or "").strip()
    db = (os.environ.get("HERMES_KANBAN_DB") or "").strip()
    attempt = binding_from_worker_env(task_id) if task_id else None
    if not (task_id and db and attempt):
        return tool_error("This worker cannot name its attempt (task, run id and claim); the handoff was not saved.")
    try:
        boundary = json.loads(os.environ.get(RUN_WORKER_BOUNDARY_ENV) or "")
    except ValueError:
        boundary = None
    if not isinstance(boundary, dict):
        return tool_error("This epic-run attempt has no recorded boundary; the handoff was not saved.")
    blocked_on = None
    if args.get("blocked_on_discovery") is True:
        blocked_on = args.get("blocking_discovery") or {}
    elif args.get("blocking_discovery"):
        return tool_error("blocking_discovery needs blocked_on_discovery set to true; the handoff was not saved.")
    try:
        with connect_closing(Path(db)) as conn:
            saved = save_request(
                conn, task_id=task_id, attempt=attempt, boundary=boundary,
                summary=args.get("summary"), evidence=args.get("evidence"),
                discoveries=args.get("discoveries"), changed_paths=_changed_paths(boundary),
                blocked_on=blocked_on,
            )
    except HandoffError as exc:
        return tool_error(f"The handoff was not saved: {exc}")
    note = ("Saved. Stop now; the issue waits for that discovery and resumes after it." if blocked_on is not None
            else "Saved. Stop now; the runner commits your changes after you exit.")
    out = {"ok": True, "handoff_id": saved["handoff_id"], "note": note}
    if saved["already_requested"]:
        out["already_requested"] = True
    return json.dumps(out)


_handler: HandoffHandler = save_request_on_board


def set_handoff_handler(handler: Optional[HandoffHandler]) -> None:
    """Install the run handoff's implementation; ``None`` restores the board-backed default."""
    global _handler
    _handler = handler or save_request_on_board


def _handle(args: dict, **_kwargs) -> str:
    return _handler(args if isinstance(args, dict) else {})


registry.register(name=RUN_HANDOFF_TOOL, toolset="epic_run", schema=EPIC_RUN_HANDOFF_SCHEMA,
                  handler=_handle, emoji="🤝", check_fn=run_worker_active)
