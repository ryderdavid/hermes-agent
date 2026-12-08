"""One audit line per message a view sends (openspec mcp-apps-host, design M4; genUI D17): session, surface,
server, method, tool, decision, reason and request id. Never a payload: no arguments, results, message text,
context or link. A value that is not a short identifier is replaced, so a caller's slip cannot leak one.
"""

from __future__ import annotations

import logging
from typing import Any

from ..diagnostics import _safe

logger = logging.getLogger("ui_surfaces.mcp_apps")

FIELDS = ("session_id", "surface_id", "server", "method", "tool", "decision", "reason", "request_id")


def line(**fields: Any) -> str:
    unknown = set(fields) - set(FIELDS)
    if unknown:
        raise ValueError(f"not an audit field: {sorted(unknown)}")
    parts = [f"{key}={_safe(fields[key])}" for key in FIELDS if fields.get(key) is not None]
    return "mcp_app_view " + " ".join(parts)


def log(**fields: Any) -> str:
    """Write the line and return it."""
    text = line(**fields)
    logger.info("%s", text)
    return text
