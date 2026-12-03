"""``epic_run_propose`` and ``epic_run_confirm``: the owner's chat starts an epic run (hermes-agent-dkt.41).

beads-epic-runner Decision 2: the chat agent proposes, the person reads the proposal, and the run
starts only when the person's yes is confirmed against that exact proposal's digest. Board logic
is :mod:`hermes_cli.kanban_epic_run_entry` (on top of ``kanban_epic_run_start``).

Owner's chat only. The tools are never offered to an epic-run worker, a Kanban worker, a cron run or
a ``delegate_task`` child (``check_fn``), and an epic-run worker that names them anyway is refused
before dispatch by the run-worker allowlist (:mod:`tools.run_worker_policy`), which does not list
them. The run's origin is the dispatcher-injected ``session_id`` (only when that session is stored
in this profile) and the resolved profile home; the model cannot name another chat.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any, Optional

from tools.registry import no_cache_check_fn, registry, tool_error

PROPOSE_TOOL = "epic_run_propose"
CONFIRM_TOOL = "epic_run_confirm"

_ROUTE = {"type": "object", "properties": {"provider": {"type": "string"}, "model": {"type": "string"}},
          "required": ["provider", "model"]}
_PROBE = {"type": "object", "properties": {
    "check": {"type": "string", "description": "What the probe checks."},
    "expected": {"type": "string", "description": "The expected result."},
    "where": {"type": "string", "enum": ["checkout", "staging", "observation"]},
    "command": {"type": "string", "description": "The command to run, when there is one."},
    "observer": {"type": "string", "description": "For an observation: who makes it (default owner)."},
}, "required": ["check", "expected", "where"]}

PROPOSE_SCHEMA = {
    "name": PROPOSE_TOOL,
    "description": (
        "Propose a run of a Beads epic for the person to confirm. Use it when the person asks to "
        "implement (run, build) an epic, e.g. \"implement epic X and deploy it to staging\". Reads the epic's open child issues from Beads "
        "and the fork branch, and returns the proposal in plain words (`text`) with its `digest`: "
        "repository, fork branch, staging, deploy grant, worker route, each required issue with its "
        "criteria and probes, the expected width and why, and the unresolved choices. Call it first "
        "with what you know; then fill what it reports missing (a probe per criterion, routes, scopes, "
        "the OpenSpec change folder) by calling it again with `revise` set to the last digest. Show "
        "`text` to the person as it is and stop: wait for their yes before calling epic_run_confirm. "
        "Calling this again replaces the earlier proposal, which then needs a new yes."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "epic_id": {"type": "string", "description": "The Beads epic, e.g. bd-12."},
            "repo_path": {"type": "string", "description": "Local path of the repository that holds the epic's "
                          "Beads issues. Default: this chat's working directory."},
            "fork_branch": {"type": "string", "description": "Branch the run integrates into. Default: the "
                            "repository's current branch."},
            "staging_target": {"type": "string", "description": "The named staging target."},
            "deploy_grant": {"type": "boolean", "description": "True only when the person asked for a staging "
                             "deploy."},
            "default_route": {**_ROUTE, "description": "Worker provider and model for every issue."},
            "route_overrides": {"type": "object", "additionalProperties": _ROUTE,
                                "description": "Issue ID -> route, for issues that use another route."},
            "criteria": {"type": "object", "description": "Issue ID -> its acceptance criteria, each with a "
                         "probe. Without an entry, the issue's Beads criteria are used, with no probe.",
                         "additionalProperties": {"type": "array", "items": {"type": "object", "properties": {
                             "criterion": {"type": "string"}, "probe": _PROBE}, "required": ["criterion"]}}},
            "scopes": {"type": "object", "description": "Issue ID -> repository paths it may change.",
                       "additionalProperties": {"type": "array", "items": {"type": "string"}}},
            "required": {"type": "array", "items": {"type": "string"},
                         "description": "Only these open child issues (default: all of them)."},
            "width_limit": {"type": "integer", "minimum": 1, "description": "Most issues running at once."},
            "change_dir": {"type": "string", "description": "The OpenSpec change folder (relative to the "
                           "repository, or absolute) frozen as the run's snapshot."},
            "questions": {"type": "array", "description": "Choices you could not resolve, for the person.",
                          "items": {"type": "object", "properties": {
                              "question": {"type": "string"}, "blocking": {"type": "boolean"}},
                              "required": ["question"]}},
            "revise": {"type": "string", "description": "Digest of this chat's latest proposal to start "
                       "from; the fields given here replace its values."},
        },
        "required": [],
    },
}

CONFIRM_SCHEMA = {
    "name": CONFIRM_TOOL,
    "description": (
        "Start the epic run the person said yes to. Call it only when the person's latest message "
        "confirms the proposal you showed them; never in the turn that made the proposal, never on "
        "your own judgment. Pass the digest shown with that proposal. If the proposal changed (Beads, "
        "the branch, or an edited term), or a choice is still unresolved, nothing starts: show the "
        "returned `text` (with the new proposal, if any) and wait for a new yes."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "digest": {"type": "string", "description": "The proposal's digest as shown (at least 12 "
                       "characters)."},
        },
        "required": ["digest"],
    },
}


def _cron_session() -> bool:
    from utils import is_truthy_value
    try:
        from gateway.session_context import get_session_env
        value = get_session_env("HERMES_CRON_SESSION", "") or ""
    except Exception:  # standalone/tests: process env is the fallback
        value = os.environ.get("HERMES_CRON_SESSION", "") or ""
    return is_truthy_value(value)


@no_cache_check_fn
def owner_chat_only() -> bool:
    """Offered in a person's chat; never to an epic-run worker, a Kanban worker, a cron run or a delegate child."""
    from tools.run_worker_policy import run_worker_active
    if run_worker_active() or os.environ.get("HERMES_KANBAN_TASK") or _cron_session():
        return False
    try:
        from agent.delegation_context import is_delegated_child_context
        return not is_delegated_child_context()
    except Exception:
        return True


def _origin(session_id: Optional[str]) -> dict:
    from hermes_constants import get_hermes_home
    from tools.kanban_tools import _persisted_session_id
    return {"session_id": _persisted_session_id(session_id) or "",
            "home": str(get_hermes_home().resolve())}


def _call(fn, session_id: Optional[str], *, failed: str, **kwargs: Any) -> str:
    from hermes_cli import kanban_db as kb
    from hermes_cli import kanban_epic_run_entry as entry
    from hermes_cli import kanban_epic_run_start as start
    from hermes_cli.kanban_db_connect import connect_closing
    from hermes_cli.kanban_epic_snapshot import board_root_for_db
    from tools.approval_context import get_current_turn_id
    if not owner_chat_only():
        return tool_error("Epic runs are started from the owner's chat only.")
    try:
        path = kb.kanban_db_path()
        with connect_closing(Path(path)) as conn:
            result = fn(conn, board_root=str(board_root_for_db(path)), origin=_origin(session_id),
                        turn_id=get_current_turn_id(), **kwargs)
    except (entry.EntryError, start.ProposalError) as exc:
        return json.dumps({"ok": False, "outcome": "refused", "reason": "invalid",
                           "text": f"{failed}: {exc}"})
    return json.dumps(result, ensure_ascii=False)


def _propose(args: dict, session_id: Optional[str] = None, **_kw: Any) -> str:
    from agent.runtime_cwd import resolve_context_cwd
    from hermes_cli import kanban_epic_run_entry as entry
    args = args if isinstance(args, dict) else {}
    inputs = {k: args.get(k) for k in entry.INPUT_KEYS if k != "unresolved"}
    if args.get("questions"):
        inputs["unresolved"] = args["questions"]
    cwd = resolve_context_cwd()
    return _call(entry.propose_for_chat, session_id, failed="No proposal", epic_id=args.get("epic_id") or "",
                 revise=args.get("revise"), cwd=str(cwd) if cwd else None, **inputs)


def _confirm(args: dict, session_id: Optional[str] = None, **_kw: Any) -> str:
    from hermes_cli import kanban_epic_run_entry as entry
    args = args if isinstance(args, dict) else {}
    return _call(entry.confirm_for_chat, session_id, failed="The run did not start", digest=str(args.get("digest") or ""))


registry.register(name=PROPOSE_TOOL, toolset="epic_run_start", schema=PROPOSE_SCHEMA, handler=_propose,
                  emoji="🧭", check_fn=owner_chat_only)
registry.register(name=CONFIRM_TOOL, toolset="epic_run_start", schema=CONFIRM_SCHEMA, handler=_confirm,
                  emoji="🚀", check_fn=owner_chat_only)
