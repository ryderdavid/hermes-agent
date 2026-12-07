"""Whether a model's inference runs on the owner's own network (surface-guardrails-and-baseline GB-D3).

"Local" is where the model runs, never where the harness that drives it runs: LM Studio, a local
Ollama, or an OpenAI-compatible endpoint at a loopback, private (RFC 1918), link-local or Tailscale
address (``100.64.0.0/10``, a ``*.ts.net`` or single-label tailnet name) is local; Claude, Codex or
Gemini driven by a CLI on the Mac Studio is not. Local agents are not offered the surface tools, and
a surface write from a turn a fallback moved onto a local model is refused (docs/ui-surfaces.md §1).

Order: a ``local:`` key on the provider's config entry, then ``ProviderProfile.local``, then, for a
profile that leaves it to the endpoint (``custom`` and its aliases) or no profile, the base URL.
"""

from __future__ import annotations

import logging
from typing import Any
from urllib.parse import urlparse

logger = logging.getLogger(__name__)

# MagicDNS names; a single-label tailnet name is already local to ``is_local_endpoint``.
_TAILNET_SUFFIX = ".ts.net"


def served_on_owner_network(base_url: Any) -> bool:
    """True for an http(s) endpoint on the owner's network. Other schemes (``acp://``) name a process
    the harness launches, not where its model runs."""
    url = str(base_url or "").strip()
    if not url:
        return False
    try:
        parsed = urlparse(url if "://" in url else f"http://{url}")
        host = (parsed.hostname or "").rstrip(".")
    except ValueError:
        return False
    if parsed.scheme.lower() not in ("http", "https") or not host:
        return False
    from agent.model_metadata import is_local_endpoint
    return is_local_endpoint(url) or host.endswith(_TAILNET_SUFFIX)


def _config_entry(config: dict, provider: str, requested: str, base_url: str) -> Any:
    """The config entry the runtime routes through: a named custom endpoint, the custom entry with
    this URL, else ``providers.<name>`` for a built-in."""
    from hermes_cli.runtime_provider_custom import (
        custom_provider_config_path_for_url, named_custom_provider_config_path)
    path = next((found for name in (requested, provider) if name
                 and (found := named_custom_provider_config_path(name, config))), None)
    if path is None and base_url and provider == "custom":
        path = custom_provider_config_path_for_url(base_url, config)
    providers = config.get("providers")
    if path is None:
        return next((providers[name] for name in (requested, provider)
                     if name and isinstance(providers, dict) and isinstance(providers.get(name), dict)), None)
    section, key = path
    container = config.get(section)
    if isinstance(container, dict):
        return container.get(key)
    return container[key] if isinstance(container, list) and isinstance(key, int) and key < len(container) else None


def _config_override(provider: str, requested: str, base_url: str, config: dict | None) -> bool | None:
    try:
        if config is None:
            from hermes_cli.config import load_config_readonly
            config = load_config_readonly()
        entry = _config_entry(config, provider, requested, base_url)
    except Exception:  # classification never fails an agent build or a tool call
        logger.debug("inference locality: config override unreadable", exc_info=True)
        return None
    value = entry.get("local") if isinstance(entry, dict) else None
    return value if isinstance(value, bool) else None


def is_local_inference(provider: Any, base_url: Any = "", *, requested_provider: Any = "",
                       config: dict | None = None) -> bool:
    """Whether a model served by *provider* at *base_url* runs on the owner's network."""
    provider, requested = str(provider or "").strip().lower(), str(requested_provider or "").strip().lower()
    url = str(base_url or "").strip()
    if (override := _config_override(provider, requested, url, config)) is not None:
        return override
    profile = None
    try:
        from providers import get_provider_profile
        profile = next((found for name in (provider, requested) if name and (found := get_provider_profile(name))), None)
    except Exception:
        logger.debug("inference locality: no profile for %s", provider, exc_info=True)
    if profile is not None and getattr(profile, "local", False) is not None:
        return bool(profile.local)
    return served_on_owner_network(url)


def runtime_is_local(runtime: dict | None, *, config: dict | None = None) -> bool:
    """For a resolved runtime (``tui_gateway.agent_factory._resolve_agent_model_runtime``)."""
    if not isinstance(runtime, dict):
        return False
    return is_local_inference(runtime.get("provider"), runtime.get("base_url"),
                              requested_provider=runtime.get("requested_provider"), config=config)


def agent_is_local(agent: Any, *, config: dict | None = None) -> bool:
    """For the provider an agent is serving its turn on now: a fallback or a one-turn model switch
    changes ``provider`` / ``base_url`` in place (``agent.route_binding.bind_route_entry``)."""
    if agent is None:
        return False
    return is_local_inference(getattr(agent, "provider", ""), getattr(agent, "base_url", ""),
                              requested_provider=getattr(agent, "requested_provider", ""), config=config)
