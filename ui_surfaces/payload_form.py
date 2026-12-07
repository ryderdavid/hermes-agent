"""Which A2UI form each provider is told to write (openspec surface-guardrails-and-baseline, GB-D5).

The table is ``ui_surfaces.payload_forms`` in config.yaml: provider id -> ``express`` or ``direct_json``.
A provider moves to Express only on a clear win in the Step 0 measurement, so a provider with no entry,
or with any value other than ``express``, is told Direct JSON. Re-running the measurement changes the
table, not code. The form only steers the prompt: ``a2ui.compile_surface`` accepts both from everyone.
"""

from __future__ import annotations

import logging
from typing import Any

logger = logging.getLogger(__name__)

DIRECT_JSON = "direct_json"
EXPRESS = "express"


def resolve(provider: str | None, table: Any) -> str:
    """The form *provider* is told to write, from *table* (the config mapping; anything else counts as empty)."""
    if not isinstance(table, dict) or not provider:
        return DIRECT_JSON
    wanted = {str(key).strip().lower(): value for key, value in table.items()}.get(provider.strip().lower())
    return EXPRESS if str(wanted or "").strip().lower() == EXPRESS else DIRECT_JSON


def for_provider(provider: str | None) -> str:
    """:func:`resolve` against the active config; Direct JSON when the config cannot be read."""
    try:
        from hermes_cli.config import load_config_readonly
        section = load_config_readonly().get("ui_surfaces")
    except Exception:  # health: allow BLE001 -- prompt assembly must survive any config failure; logged
        logger.debug("ui_surfaces.payload_forms unreadable; using Direct JSON", exc_info=True)
        return DIRECT_JSON
    return resolve(provider, section.get("payload_forms") if isinstance(section, dict) else None)
