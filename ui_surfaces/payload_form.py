"""Which A2UI form each provider is told to write (openspec surface-guardrails-and-baseline, GB-D5).

The defaults are :data:`DEFAULT_FORMS`, from the Step 0 measurement: a provider moves to Express only on a
clear win there, so a provider not listed is told Direct JSON. ``ui_surfaces.payload_forms`` in config.yaml
(provider id -> ``express`` or ``direct_json``) overrides them per provider: an entry wins whatever its value,
and any value other than ``express`` means Direct JSON. The form only steers the prompt:
``a2ui.compile_surface`` accepts both from everyone.
"""

from __future__ import annotations

import logging
from typing import Any

logger = logging.getLogger(__name__)

DIRECT_JSON = "direct_json"
EXPRESS = "express"

#: Step 0 (surface-guardrails-and-baseline design.md, "Step 0 results"). Claude and Codex: Express won under
#: GB-D5 in both streaming passes and pooled (hermes-agent-dc5.21, dc5.30); owner decision 2026-12-07
#: (hermes-agent-dc5.37). Claude counts under both of its provider ids.
DEFAULT_FORMS: dict[str, str] = {
    "anthropic": EXPRESS,
    "claude-subscription-directsdk-experimental": EXPRESS,
    "openai-codex": EXPRESS,
}


def resolve(provider: str | None, table: Any) -> str:
    """The form *provider* is told to write: its entry in *table* (the config mapping; anything else counts as
    empty), else its code default."""
    if not provider:
        return DIRECT_JSON
    key = provider.strip().lower()
    entries = {str(k).strip().lower(): v for k, v in table.items()} if isinstance(table, dict) else {}
    if entries.get(key) is None:
        return DEFAULT_FORMS.get(key, DIRECT_JSON)
    return EXPRESS if str(entries[key]).strip().lower() == EXPRESS else DIRECT_JSON


def for_provider(provider: str | None) -> str:
    """:func:`resolve` against the active config; the code default when the config cannot be read."""
    try:
        from hermes_cli.config import load_config_readonly
        section = load_config_readonly().get("ui_surfaces")
    except Exception:  # health: allow BLE001 -- prompt assembly must survive any config failure; logged
        logger.debug("ui_surfaces.payload_forms unreadable; using the code defaults", exc_info=True)
        return resolve(provider, None)
    return resolve(provider, section.get("payload_forms") if isinstance(section, dict) else None)
