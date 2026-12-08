"""Which A2UI form each provider is told to write (openspec surface-guardrails-and-baseline, GB-D5).

Default: Express for every cloud model, Direct JSON for a local one (owner decision 2026-12-07,
hermes-agent-dc5.37, after Step 0 picked Express for Claude and Codex). A local model normally gets no surface
tools at all (the local-model guardrail), so its form only matters if that guardrail lets one through.
``ui_surfaces.payload_forms`` in config.yaml (provider id -> ``express`` or ``direct_json``) overrides the
default per provider: an entry wins whatever its value, and any value other than ``express`` means Direct
JSON. Antigravity's names are aliases: a chat runs as ``antigravity`` and a background thread as
``antigravity-acp``, and an entry under any of its names (``agy`` too) counts for both; the name the agent runs
under wins over the others. The form only steers the prompt: ``a2ui.compile_surface`` accepts both from everyone.
"""

from __future__ import annotations

import logging
from typing import Any

logger = logging.getLogger(__name__)

DIRECT_JSON = "direct_json"
EXPRESS = "express"


def resolve(provider: str | None, table: Any, *, local: bool = False) -> str:
    """The form *provider* is told to write: its entry in *table* (the config mapping; anything else counts as
    empty), else Express, or Direct JSON for a *local* model."""
    entries = {str(k).strip().lower(): v for k, v in table.items()} if isinstance(table, dict) else {}
    for key in _names(provider):
        if entries.get(key) is not None:
            return EXPRESS if str(entries[key]).strip().lower() == EXPRESS else DIRECT_JSON
    return DIRECT_JSON if local else EXPRESS


def _names(provider: str | None) -> list[str]:
    """The table keys that count for *provider*, in order: its own name, then (for Antigravity) the canonical
    name and the other aliases."""
    key = (provider or "").strip().lower()
    if not key:
        return []
    from agent.antigravity_route import NAMES, PROVIDER
    if key not in NAMES:
        return [key]
    return [key] + [name for name in (PROVIDER, *sorted(NAMES - {PROVIDER})) if name != key]


def for_provider(provider: str | None, *, local: bool = False) -> str:
    """:func:`resolve` against the active config; the default when the config cannot be read."""
    try:
        from hermes_cli.config import load_config_readonly
        section = load_config_readonly().get("ui_surfaces")
    except Exception:  # health: allow BLE001 -- prompt assembly must survive any config failure; logged
        logger.debug("ui_surfaces.payload_forms unreadable; using the default", exc_info=True)
        return resolve(provider, None, local=local)
    return resolve(provider, section.get("payload_forms") if isinstance(section, dict) else None, local=local)


def for_agent(agent: Any) -> str:
    """The form *agent* is told to write, for the provider it serves its turn on now."""
    from agent.inference_locality import agent_is_local
    return for_provider(getattr(agent, "provider", None), local=agent_is_local(agent))
