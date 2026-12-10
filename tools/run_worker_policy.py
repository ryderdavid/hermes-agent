"""Tool allowlist for epic-run workers (beads-epic-runner Decisions 5 and 15).

A run card's worker process carries ``HERMES_EPIC_RUN_WORKER=1`` (set by
``gateway.session_kanban.bind_worker_context`` from the run-worker boundary).
In that mode only the terminal, the file tools, Hermes's own ``web_search`` and
``web_extract`` and the run handoff may run. Every other call is refused before
dispatch and the refusal is recorded on the card as a ``run_tool_refused``
event. Provider-hosted tools (Codex / xAI Responses hosted ``web_search``) are
never sent; that is recorded the same way.

Allowed tools still meet the fixed hard denies (Durability Decision 5,
:mod:`tools.run_worker_denies`): a terminal command or process input that pushes, forces,
deletes a branch, deploys, reads a credential store or is on the goal's never list, and a
file-tool path inside a credential store, are refused the same way (reason ``fixed_deny``).
The terminal and approval layer enforce the command denies again (``force`` cannot skip them).
When a command needs approval and nobody is attached, :func:`record_capability_block` blocks the
card with kind ``capability``, naming the command (goal-mode cards included).
"""

from __future__ import annotations

import logging
import os
import re
from typing import Mapping, Optional

logger = logging.getLogger(__name__)

RUN_WORKER_ENV = "HERMES_EPIC_RUN_WORKER"
RUN_WORKER_ATTEMPT_DIR_ENV = "HERMES_EPIC_RUN_ATTEMPT_DIR"
RUN_WORKER_WEB_CACHE_ENV = "HERMES_EPIC_RUN_WEB_CACHE"
# The attempt's recorded boundary (JSON), saved with the run handoff request.
RUN_WORKER_BOUNDARY_ENV = "HERMES_EPIC_RUN_BOUNDARY"

RUN_HANDOFF_TOOL = "epic_run_handoff"
# Toolsets a run worker's session is pinned to; ``epic_run`` holds the run handoff.
RUN_WORKER_TOOLSETS = ("epic_run", "file", "terminal", "web")
ALLOWED_TOOLS = frozenset({
    "terminal", "process_manage",
    "read_file", "write_file", "patch", "search_files",
    "web_search", "web_extract",
    RUN_HANDOFF_TOOL,
})
REFUSAL_EVENT = "run_tool_refused"


def run_worker_active() -> bool:
    return os.environ.get(RUN_WORKER_ENV) == "1"


def refusal_message(name: str) -> str:
    return (f"Tool '{name}' is not available to epic-run workers. Allowed: terminal, file tools, "
            f"web_search, web_extract and {RUN_HANDOFF_TOOL}.")


def record_refusal(name: str, *, reason: str = "not_allowlisted", detail: Optional[str] = None,
                   env: Optional[Mapping[str, str]] = None) -> None:
    """Log the refusal and append a ``run_tool_refused`` event to the card's current attempt.

    *env* names the attempt (``HERMES_KANBAN_DB``/``_TASK``/``_RUN_ID``) when the caller is not the
    worker process itself (the ACP adapter); it defaults to this process's environment.
    Best effort: a board that cannot be written still leaves the log line, and the call is
    refused either way."""
    logger.warning("epic-run worker: refused tool %r (%s)", name, reason)
    source = os.environ if env is None else env
    db, task_id, run_id = (source.get(k) for k in
                           ("HERMES_KANBAN_DB", "HERMES_KANBAN_TASK", "HERMES_KANBAN_RUN_ID"))
    if not (db and task_id):
        return
    try:
        from pathlib import Path
        from hermes_cli import kanban_db as kb
        from hermes_cli.kanban_db_connect import connect_closing
        with connect_closing(Path(db)) as conn, kb.write_txn(conn):
            payload = {"tool": name, "reason": reason, **({"detail": detail} if detail else {})}
            kb._append_event(conn, task_id, REFUSAL_EVENT, payload,
                             run_id=int(run_id) if run_id and run_id.isdigit() else None)
    except Exception as exc:  # pragma: no cover - logging only
        logger.warning("epic-run worker: could not record refusal of %r: %s", name, exc)


def refuse_if_not_allowed(name: str, args: Optional[dict] = None) -> Optional[str]:
    """``None`` when *name* may run with *args* (or this is not a run worker); else the refusal
    message, after recording the refusal."""
    if not run_worker_active():
        return None
    if name not in ALLOWED_TOOLS:
        record_refusal(name)
        return refusal_message(name)
    return refuse_fixed_deny(name, args or {})


_FILE_PATH_TOOLS = ("read_file", "write_file", "patch", "search_files")
_PATCH_FILE_LINE = re.compile(r"^\*\*\* (?:Update|Add|Delete) File: (.+)$", re.MULTILINE)


def fixed_deny_for_call(name: str, args: dict) -> Optional[str]:
    """The fixed deny an allowlisted call breaks (Durability Decision 5), or ``None``."""
    from tools.run_worker_denies import command_deny, credential_path_deny
    if not isinstance(args, dict):
        return None
    if name == "terminal":
        return command_deny(args.get("command"))
    if name == "process_manage" and args.get("action") in ("write", "submit"):
        return command_deny(args.get("data"))
    if name in _FILE_PATH_TOOLS:
        paths = [args.get("path"), args.get("file_path")]
        if name == "patch" and isinstance(args.get("patch"), str):
            paths += _PATCH_FILE_LINE.findall(args["patch"])
        for path in paths:
            if (reason := credential_path_deny(path)) is not None:
                return reason
    return None


def fixed_deny_message(subject: str, reason: str) -> str:
    return (f"BLOCKED: {subject} is never allowed for epic-run workers: {reason}. Workers edit and "
            "test in their checkout; the runner commits, pushes and deploys. Do not retry or rephrase "
            "it; find another way, or say in the run handoff what you could not do.")


def refuse_fixed_deny(name: str, args: dict) -> Optional[str]:
    """Record and return the refusal for a fixed deny, or ``None`` when the call may run."""
    reason = fixed_deny_for_call(name, args)
    if reason is None:
        return None
    record_refusal(name, reason="fixed_deny", detail=reason)
    return fixed_deny_message(f"this {name} call", reason)


def command_fixed_deny(command: str, *, tool: str = "terminal") -> Optional[str]:
    """For a run worker: the recorded refusal message when *command* breaks a fixed deny."""
    if not run_worker_active():
        return None
    from tools.run_worker_denies import command_deny
    reason = command_deny(command)
    if reason is None:
        return None
    record_refusal(tool, reason="fixed_deny", detail=reason)
    return fixed_deny_message("this command", reason)


def record_capability_block(command: str, description: str) -> bool:
    """Approval is needed and nobody is attached: block the run card with kind ``capability``.

    The reason names the command, so the run's chat (the card's ``chat_origin`` thread) shows it.
    Written by the runtime against the worker's own attempt (goal-mode cards included: the
    goal-mode restriction on ``kanban_block`` applies to the worker's tool, not to this).
    Returns whether the card was blocked now."""
    db, task_id, run_id = (os.environ.get(k) for k in
                           ("HERMES_KANBAN_DB", "HERMES_KANBAN_TASK", "HERMES_KANBAN_RUN_ID"))
    shown = command if len(command) <= 500 else command[:497] + "..."
    reason = (f"Needs approval to run `{shown}` ({description}), and nobody is attached to approve "
              "it. Approve or change the command, then unblock the card.")
    logger.warning("epic-run worker: capability block for %r (%s)", command[:200], description)
    if not (db and task_id):
        return False
    try:
        from pathlib import Path
        from hermes_cli import kanban_db as kb
        from hermes_cli.kanban_db_connect import connect_closing
        with connect_closing(Path(db)) as conn:
            blocked = kb.block_task(conn, task_id, reason=reason, kind="capability",
                                    expected_run_id=int(run_id) if run_id and run_id.isdigit() else None)
    except Exception as exc:  # pragma: no cover - logging only; the command is refused either way
        logger.warning("epic-run worker: could not record capability block: %s", exc)
        return False
    if blocked:
        _runtime_blocked.add((task_id, run_id))
    return blocked


def card_blocked_by_runtime() -> bool:
    """True once :func:`record_capability_block` blocked this worker's current attempt: the card
    is handed back, so the turn-end handoff nudge must not ask for a board call."""
    return (os.environ.get("HERMES_KANBAN_TASK"), os.environ.get("HERMES_KANBAN_RUN_ID")) in _runtime_blocked


_runtime_blocked: set[tuple] = set()


def capability_block_message(command: str, description: str, blocked: bool) -> str:
    state = ("This card is now blocked (kind capability) and the command is named in the run's chat."
             if blocked else "The card could not be blocked; report this in the run handoff.")
    return (f"BLOCKED: `{command}` needs approval ({description}) and nobody is attached to approve "
            f"it. {state} Do not retry or rephrase the command. Stop working and end your turn.")


def hosted_tools_allowed(tool: str) -> bool:
    """False for a run worker: provider-hosted tools stay off, and the decision is recorded."""
    if not run_worker_active():
        return True
    if tool not in _hosted_recorded:  # once per worker process, not once per model request
        _hosted_recorded.add(tool)
        record_refusal(tool, reason="hosted_tool_not_sent")
    return False


_hosted_recorded: set[str] = set()
