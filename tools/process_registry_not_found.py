"""The ``not_found`` answer for an unknown process ID (hermes-agent-1ag.19).

An ID that is not even shaped like one (``PLACEHOLDER``, ``<id>``) is a guess the model made before the
process started, usually by calling ``process_manage`` in the same batch as the terminal call that starts
it, so the answer says where real IDs come from.
"""

from __future__ import annotations

import re

_PROCESS_ID_SHAPE = re.compile(r"^(proc_)?[0-9a-f]+$")


def not_found(session_id: str) -> dict:
    out = {"status": "not_found", "error": f"No process with ID {session_id}"}
    if not _PROCESS_ID_SHAPE.match(str(session_id or "").strip()):
        out["hint"] = (
            f"{session_id!r} is not a process ID. Real IDs look like proc_1a2b3c4d5e6f and come back as "
            "session_id in the result of the terminal call that started the process. Start it first, "
            "then use that ID; do not call process_manage in the same batch as the call that starts it."
        )
    return out
