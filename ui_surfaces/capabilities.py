"""What the attached viewers can draw (docs/ui-surfaces.md §1).

A client says once per connection, in ``client.capabilities {surfaces}``, which renderers, versions and
catalogs it draws, the largest payload it accepts, and in ``capabilities`` the optional surface features it
handles (``ui.surface.stream``: streamed parts, openspec surface-streaming). The value is kept on the connection's transport
object, so it ends with the connection. A session asks the question over every viewer attached to it.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Iterable

from .limits import MAX_PAYLOAD_BYTES, SCHEMA

_ATTRIBUTE = "ui_surfaces_advert"
# The client handles ``ui.surface.stream`` and ``ui.surface.stream_abort`` (docs/ui-surfaces.md §3).
STREAM_CAPABILITY = "ui.surface.stream"


# The client is a desktop MCP App host (``Hermes.app``) that takes ``ui.mcp.open_on_desktop`` pushes (design M9).
DESKTOP_HOST_CAPABILITY = "ui.mcp.desktop_host"


@dataclass(frozen=True)
class RendererSupport:
    versions: tuple[str, ...]
    catalogs: tuple[str, ...] = ()
    # Renderer ``mcp_app``: the MCP servers whose views this client hosts (a phone's per-server opt-in);
    # ``None`` when the client did not name any, which means every server (a desktop host).
    servers: tuple[str, ...] | None = None


@dataclass(frozen=True)
class ClientSurfaces:
    """One connection's advertisement, already checked."""

    renderers: dict[str, RendererSupport]
    max_payload_bytes: int = MAX_PAYLOAD_BYTES
    capabilities: tuple[str, ...] = ()


@dataclass(frozen=True)
class ViewerSupport:
    """The answer for one renderer over a session's attached viewers. ``catalogs`` are the catalogs
    every capable viewer draws; ``max_payload_bytes`` is the smallest limit among them and the gateway's."""

    can_draw: bool
    catalogs: tuple[str, ...] = ()
    max_payload_bytes: int = MAX_PAYLOAD_BYTES
    viewers: int = 0
    capable: int = 0


def _strings(value: Any) -> tuple[str, ...]:
    return tuple(item for item in value if isinstance(item, str) and item) if isinstance(value, list) else ()


def parse_client_surfaces(raw: Any) -> ClientSurfaces | None:
    """A client's ``surfaces`` value, or ``None`` when it supports none: absent, another schema, or no
    usable renderer. Unknown keys and unknown renderers are kept out, never an error."""
    if not isinstance(raw, dict) or raw.get("schema") != SCHEMA or not isinstance(raw.get("renderers"), dict):
        return None
    renderers = {
        name: RendererSupport(_strings(spec.get("versions")), _strings(spec.get("catalogs")),
                              _strings(spec["servers"]) if isinstance(spec.get("servers"), list) else None)
        for name, spec in raw["renderers"].items()
        if isinstance(name, str) and isinstance(spec, dict) and _strings(spec.get("versions"))}
    if not renderers:
        return None
    limit = raw.get("max_payload_bytes")
    usable = isinstance(limit, int) and not isinstance(limit, bool) and limit > 0
    return ClientSurfaces(renderers, min(limit, MAX_PAYLOAD_BYTES) if usable else MAX_PAYLOAD_BYTES,
                          _strings(raw.get("capabilities")))


def advertise(transport: Any, raw: Any) -> ClientSurfaces | None:
    """Record *transport*'s advertisement (``None`` clears it) and return what was kept. A transport
    that cannot carry it (the stdio TUI) supports no surfaces."""
    parsed = parse_client_surfaces(raw)
    try:
        setattr(transport, _ATTRIBUTE, parsed)
    except AttributeError:
        return None
    return parsed


def advertised(transport: Any) -> ClientSurfaces | None:
    value = getattr(transport, _ATTRIBUTE, None)
    return value if isinstance(value, ClientSurfaces) else None


def takes_stream(transport: Any, renderer: str, version: str) -> bool:
    """Whether *transport* draws *renderer* at *version* and takes its streamed parts."""
    advert = advertised(transport)
    return (advert is not None and STREAM_CAPABILITY in advert.capabilities and renderer in advert.renderers
            and version in advert.renderers[renderer].versions)


def any_advertised(transports: Iterable[Any]) -> bool:
    """Whether a viewer among *transports* draws surfaces at all: the agent-build question."""
    return any(advertised(transport) is not None for transport in transports)


# A viewer that hosts only MCP App views (renderer ``mcp_app``, e.g. Hermes.app's desktop host) advertises
# surfaces but draws nothing the card tools (ui_render / ui_ask) write, so it alone never offers them.
VIEW_ONLY_RENDERERS = frozenset({"mcp_app"})


def draws_cards(transports: Iterable[Any]) -> bool:
    """Whether a viewer among *transports* advertises a renderer other than the view-only ones."""
    return any(advert is not None and any(name not in VIEW_ONLY_RENDERERS for name in advert.renderers)
               for advert in map(advertised, transports))


def viewer_support(transports: Iterable[Any], renderer: str, version: str) -> ViewerSupport:
    """Whether any viewer among *transports* draws *renderer* at *version*, with which catalogs and how
    large a payload."""
    peers = list(transports)
    capable = [advert for advert in map(advertised, peers)
               if advert is not None and renderer in advert.renderers and version in advert.renderers[renderer].versions]
    if not capable:
        return ViewerSupport(False, viewers=len(peers))
    first, *rest = (advert.renderers[renderer].catalogs for advert in capable)
    catalogs = tuple(catalog for catalog in first if all(catalog in other for other in rest))
    return ViewerSupport(True, catalogs, min(advert.max_payload_bytes for advert in capable),
                         viewers=len(peers), capable=len(capable))


def hosts_app(transport: Any, renderer: str, version: str, server: str) -> bool:
    """Whether *transport* hosts MCP App views (*renderer* at *version*) of the MCP server *server*."""
    advert = advertised(transport)
    support = advert.renderers.get(renderer) if advert is not None else None
    return (support is not None and version in support.versions
            and (support.servers is None or server in support.servers))


def is_desktop_host(transport: Any) -> bool:
    advert = advertised(transport)
    return advert is not None and DESKTOP_HOST_CAPABILITY in advert.capabilities
