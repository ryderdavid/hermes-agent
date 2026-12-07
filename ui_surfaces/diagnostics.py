"""Diagnostics lines (docs/ui-surfaces.md §9): ids and reasons, never content.

One function writes every line, from a fixed set of fields. A value that is not a short identifier is
replaced, so a payload, an action's context, a fallback text or a data-model value cannot reach a log
record even when a caller passes one by mistake.
"""

from __future__ import annotations

import logging
import re
from typing import Any

logger = logging.getLogger("ui_surfaces")

FIELDS = ("session_id", "surface_id", "name", "renderer", "revision", "action", "request_id", "reason",
          "viewers", "capable", "catalogs", "max_payload_bytes", "tools", "ops", "elements", "image_id", "bytes",
          "cards", "watchers", "rule")
_IDENTIFIER = re.compile(r"[A-Za-z0-9_.:@/-]{1,96}")


def _safe(value: Any) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int):
        return str(value)
    return value if isinstance(value, str) and _IDENTIFIER.fullmatch(value) else "<redacted>"


def log(event: str, *, level: int = logging.INFO, **fields: Any) -> None:
    """``ui_surface <event> key=value …`` with the known fields that were given, in a fixed order."""
    unknown = set(fields) - set(FIELDS)
    if unknown:
        raise ValueError(f"not a diagnostics field: {sorted(unknown)}")
    parts = [f"{key}={_safe(fields[key])}" for key in FIELDS if fields.get(key) is not None]
    logger.log(level, "ui_surface %s %s", event, " ".join(parts))
