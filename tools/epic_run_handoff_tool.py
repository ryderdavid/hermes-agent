"""``epic_run_handoff``: how an epic-run worker ends its attempt (placeholder).

Bead 2.5 (hermes-agent-dkt.13) only provides the seam. The tool exists for run
workers alone (``HERMES_EPIC_RUN_WORKER=1``); its handler is whatever
:func:`set_handoff_handler` installed. The default saves the request in the
attempt folder on the host (never inside the container), where the runner's
:func:`hermes_cli.kanban_run_worker.finish_run_handoff` picks it up after the
worker exits. Bead 3.2 replaces the default with the durable board-side
request saved before worker exit.
"""

from __future__ import annotations

import json
import os
import uuid
from pathlib import Path
from typing import Callable, Optional

from tools.registry import registry, tool_error
from tools.run_worker_policy import RUN_HANDOFF_TOOL, RUN_WORKER_ATTEMPT_DIR_ENV, run_worker_active

REQUEST_FILE = "handoff-request.json"

EPIC_RUN_HANDOFF_SCHEMA = {
    "name": RUN_HANDOFF_TOOL,
    "description": (
        "End this epic-run attempt and hand your work to the runner. Do not commit: the runner "
        "commits the checkout's changes after you exit and names that commit in the handoff. "
        "Call this once, as your last action."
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
                "type": "array", "description": "Work found outside this issue.",
                "items": {"type": "string"},
            },
        },
        "required": ["summary"],
    },
}

HandoffHandler = Callable[[dict], str]


def save_request_in_attempt_folder(args: dict) -> str:
    folder = os.environ.get(RUN_WORKER_ATTEMPT_DIR_ENV)
    if not folder or not os.path.isabs(folder):
        return tool_error("This epic-run attempt has no attempt folder; the handoff was not saved.")
    path = Path(folder) / REQUEST_FILE
    if path.exists():
        existing = json.loads(path.read_text())
        return json.dumps({"ok": True, "handoff_id": existing["handoff_id"], "already_requested": True})
    request = {
        "handoff_id": f"rh_{uuid.uuid4().hex[:12]}",
        "summary": str(args.get("summary") or ""),
        "evidence": args.get("evidence") or [],
        "discoveries": args.get("discoveries") or [],
        "candidate_commit": None,
    }
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(request, indent=2, sort_keys=True))
    os.replace(tmp, path)
    return json.dumps({"ok": True, "handoff_id": request["handoff_id"],
                       "note": "Saved. Stop now; the runner commits your changes after you exit."})


_handler: HandoffHandler = save_request_in_attempt_folder


def set_handoff_handler(handler: Optional[HandoffHandler]) -> None:
    """Install the run handoff's implementation (bead 3.2); ``None`` restores the default."""
    global _handler
    _handler = handler or save_request_in_attempt_folder


def _handle(args: dict, **_kwargs) -> str:
    return _handler(args if isinstance(args, dict) else {})


registry.register(name=RUN_HANDOFF_TOOL, toolset="epic_run", schema=EPIC_RUN_HANDOFF_SCHEMA,
                  handler=_handle, emoji="🤝", check_fn=run_worker_active)
