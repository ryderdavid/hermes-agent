"""Tool allowlist for epic-run workers (beads-epic-runner Decisions 5 and 15).

A run card's worker process carries ``HERMES_EPIC_RUN_WORKER=1`` (set by
``gateway.session_kanban.bind_worker_context`` from the run-worker boundary).
In that mode only the terminal, the file tools, Hermes's own ``web_search`` and
``web_extract`` and the run handoff may run. Every other call is refused before
dispatch and the refusal is recorded on the card as a ``run_tool_refused``
event. Provider-hosted tools (Codex / xAI Responses hosted ``web_search``) are
never sent; that is recorded the same way.
"""

from __future__ import annotations

import logging
import os
from typing import Optional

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


def record_refusal(name: str, *, reason: str = "not_allowlisted") -> None:
    """Log the refusal and append a ``run_tool_refused`` event to the card's current attempt.

    Best effort: a board that cannot be written still leaves the log line, and the call is
    refused either way."""
    logger.warning("epic-run worker: refused tool %r (%s)", name, reason)
    db, task_id, run_id = (os.environ.get(k) for k in
                           ("HERMES_KANBAN_DB", "HERMES_KANBAN_TASK", "HERMES_KANBAN_RUN_ID"))
    if not (db and task_id):
        return
    try:
        from pathlib import Path
        from hermes_cli import kanban_db as kb
        from hermes_cli.kanban_db_connect import connect_closing
        with connect_closing(Path(db)) as conn, kb.write_txn(conn):
            kb._append_event(conn, task_id, REFUSAL_EVENT, {"tool": name, "reason": reason},
                             run_id=int(run_id) if run_id and run_id.isdigit() else None)
    except Exception as exc:  # pragma: no cover - logging only
        logger.warning("epic-run worker: could not record refusal of %r: %s", name, exc)


def refuse_if_not_allowed(name: str) -> Optional[str]:
    """``None`` when *name* may run (or this is not a run worker); else the refusal message,
    after recording the refusal."""
    if not run_worker_active() or name in ALLOWED_TOOLS:
        return None
    record_refusal(name)
    return refusal_message(name)


def hosted_tools_allowed(tool: str) -> bool:
    """False for a run worker: provider-hosted tools stay off, and the decision is recorded."""
    if not run_worker_active():
        return True
    if tool not in _hosted_recorded:  # once per worker process, not once per model request
        _hosted_recorded.add(tool)
        record_refusal(tool, reason="hosted_tool_not_sent")
    return False


_hosted_recorded: set[str] = set()
