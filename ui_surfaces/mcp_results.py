"""Rung 1 for MCP tool results: a native A2UI card drawn by Hermes (openspec mcp-apps-host, design M1 and M2;
docs/ui-surfaces.md §14).

For every successful MCP tool call the gateway picks the first rung that applies. Rung 1 is A2UI the server
put in ``structuredContent`` (key ``a2ui``: a list of A2UI v1.0 messages), else the card a gateway mapper
registered for that server and tool makes from the result. Each candidate is checked like any ``ui_render``
payload against the catalog every capable viewer advertised; one that does not pass, an unknown component
included, is skipped, never drawn in part. Rung 2 is an ``mcp_app`` surface for a tool that declares a
``ui://`` view (``mcp_apps/``), where a host may show it. What is left is rung 3: the tool's text, which the
model always receives whatever is drawn.

A card is an ordinary ``a2ui`` surface (trust tier T0) whose payload also carries ``source``: the server
and tool it came from, for the chip that names the server. Its name, ``mcp:<tool's registry name>:<8 hex>``,
is outside what ``ui_render`` accepts, so the model can neither update nor shadow it.
"""

from __future__ import annotations

import hashlib
import json
import secrets
from dataclasses import dataclass, field
from typing import Any, Callable

from . import a2ui, diagnostics
from .capabilities import ViewerSupport
from .envelope import Surface
from .limits import MAX_FALLBACK_CHARS, MAX_PAYLOAD_BYTES, MAX_TITLE_CHARS
from .locks import conversation_lock
from .store import SurfaceLimitError, SurfaceStore, conversation_id

NAME_PREFIX = "mcp:"
A2UI_KEY = "a2ui"
# A text result is read as JSON for a mapper only up to this size; a larger one stays text.
_MAX_PARSE_CHARS = 1_000_000


@dataclass(frozen=True)
class Mapped:
    """What a mapper makes of a result it recognises: A2UI v1.0 messages (ids are set by the gateway)."""

    title: str
    fallback_text: str
    messages: list[dict]


@dataclass(frozen=True)
class Candidate:
    """One rung 1 card to try. ``via`` is ``server`` (A2UI the server sent) or ``mapper``."""

    server: str
    tool: str
    via: str
    label: str
    title: str
    fallback_text: str
    messages: list[dict] = field(repr=False)

    @property
    def source(self) -> dict:
        return {"kind": "mcp", "server": self.server, "label": self.label, "tool": self.tool, "via": self.via}


Mapper = Callable[[Any], "Mapped | None"]
# (server name as configured, tool name as the server names it) -> (mapper, the server's display label)
_MAPPERS: dict[tuple[str, str], tuple[Mapper, str]] = {}
_builtins_loaded = False


# Mappers draw read results only (design M2): a tool named for sending, changing or deleting is refused here,
# so a slip in a registration list cannot give one a card. Matched on the words of the tool's name.
_WRITE_WORDS = frozenset({"send", "delete", "remove", "trash", "archive", "move", "update", "edit", "set", "create",
                          "add", "draft", "compose", "reply", "forward", "rsvp", "upload", "write", "mark", "flag"})


def is_write_tool(tool: str) -> bool:
    return any(word in _WRITE_WORDS for word in tool.lower().replace("-", "_").split("_"))


def register(server: str, tool: str, mapper: Mapper, *, label: str | None = None) -> None:
    """Register *mapper* for the read tool *tool* of the MCP server configured as *server*."""
    if is_write_tool(tool):
        raise ValueError(f"{server}/{tool}: mappers draw read results only")
    _MAPPERS[(server, tool)] = (mapper, label or server)


def _load_builtins() -> None:
    global _builtins_loaded
    if not _builtins_loaded:
        _builtins_loaded = True
        from . import mcp_fastmail  # registers on import


def mapper_for(server: str, tool: str) -> tuple[Mapper, str] | None:
    _load_builtins()
    return _MAPPERS.get((server, tool))


def interface_servers(tool_names) -> list[str]:
    """The MCP servers among *tool_names* (registry names, ``mcp__<server>__<tool>``) that have an interface
    Hermes can draw: a mapped tool (rung 1), or a tool whose discovery recorded a ``ui://`` view (rung 2). Sorted,
    so a prompt built from it is stable."""
    from tools import mcp_tool as core
    from tools.mcp_tool_schema import mcp_prefixed_tool_name
    from tools.mcp_tool_scope import _key_name
    _load_builtins()
    names = set(tool_names or ())
    with core._lock:
        viewed = [(_key_name(key), tool) for key, tools in core._tool_ui_meta.items()
                  for tool, ui in tools.items() if isinstance(ui, dict) and ui.get("resourceUri")]
    return sorted({server for server, tool in [*_MAPPERS, *viewed] if mcp_prefixed_tool_name(server, tool) in names})


def _parsed(structured: Any, text: str) -> Any:
    """The result as data: ``structuredContent`` when it is an object, else the text when it is JSON."""
    if isinstance(structured, dict):
        return structured
    stripped = (text or "").strip()
    if stripped[:1] in "[{" and len(stripped) <= _MAX_PARSE_CHARS:
        try:
            return json.loads(stripped)
        except ValueError:
            return None
    return None


def _string(value: Any, limit: int) -> str:
    return value.strip()[:limit] if isinstance(value, str) else ""


def candidates(server: str, tool: str, structured: Any, text: str) -> list[Candidate]:
    """The rung 1 cards to try for one result, in order: the server's own A2UI, then a mapper's card."""
    out: list[Candidate] = []
    found = mapper_for(server, tool)
    label = found[1] if found else server
    if isinstance(structured, dict) and isinstance(messages := structured.get(A2UI_KEY), list) and messages:
        fallback = (_string(structured.get("fallback_text"), MAX_FALLBACK_CHARS) or _string(text, MAX_FALLBACK_CHARS)
                    or f"A card from {label} ({tool}).")
        out.append(Candidate(server, tool, "server", label,
                             _string(structured.get("title"), MAX_TITLE_CHARS) or f"{label} · {tool}",
                             fallback, messages))
    if found is not None and (data := _parsed(structured, text)) is not None:
        try:
            mapped = found[0](data)
        except Exception:  # a mapper meeting a shape it never saw falls back to text, never fails the call
            mapped = None
        if mapped is not None:
            out.append(Candidate(server, tool, "mapper", label, mapped.title[:MAX_TITLE_CHARS],
                                 mapped.fallback_text[:MAX_FALLBACK_CHARS], mapped.messages))
    return out


def card_name(server: str, tool: str, tool_call_id: str | None) -> str:
    """``mcp:<registry name>:<8 hex>``: one card per call (the hex comes from the call id when there is one)."""
    from tools.mcp_tool_schema import mcp_prefixed_tool_name
    tag = hashlib.sha256(tool_call_id.encode()).hexdigest()[:8] if tool_call_id else secrets.token_hex(4)
    return f"{NAME_PREFIX}{mcp_prefixed_tool_name(server, tool)}:{tag}"


def anchor_tool(name: str) -> str | None:
    """The registry name of the tool whose result row a card called *name* is anchored to."""
    if not name.startswith(NAME_PREFIX):
        return None
    tool = name[len(NAME_PREFIX):].rpartition(":")[0]
    return tool or None


def publish(db, session_key: str, found: list[Candidate], support: ViewerSupport, *,
            tool_call_id: str | None = None, session_id: str | None = None) -> Surface | None:
    """Store the first candidate that passes the viewers' catalog as a new surface; ``None`` (rung 3) when none
    does, the viewers share no catalog, or the conversation is full."""
    if not found:
        return None
    name = card_name(found[0].server, found[0].tool, tool_call_id)
    catalog = a2ui.choose_catalog(support.catalogs if support.can_draw else None)
    if catalog is None:
        diagnostics.log("mcp_card", session_id=session_id, name=name, reason="no_shared_catalog")
        return None
    store, conversation = SurfaceStore(db), conversation_id(db, session_key)
    with conversation_lock("render", conversation):
        surface_id = store.reserve_id(conversation, name)
        for candidate in found:
            try:
                compiled = a2ui.compile_surface(json.dumps(candidate.messages), surface_id=surface_id,
                                                catalog_id=catalog,
                                                max_payload_bytes=min(support.max_payload_bytes, MAX_PAYLOAD_BYTES))
            except a2ui.A2uiError as exc:
                diagnostics.log("mcp_card", session_id=session_id, name=name, reason=f"{candidate.via}_{exc.code}")
                continue
            try:
                surface = store.save(conversation, surface_id, name=name, renderer=a2ui.RENDERER,
                                     renderer_version=a2ui.VERSION, catalog_id=compiled.catalog_id,
                                     title=candidate.title, fallback_text=candidate.fallback_text,
                                     actions=compiled.actions,
                                     payload={**compiled.payload, "source": candidate.source},
                                     tool_call_id=tool_call_id)
            except SurfaceLimitError:
                diagnostics.log("mcp_card", session_id=session_id, name=name, reason="too_many_surfaces")
                return None
            diagnostics.log("mcp_card", session_id=session_id, surface_id=surface.surface_id, name=name,
                            renderer=surface.renderer, revision=surface.revision, reason=f"drawn_{candidate.via}")
            return surface
    return None


def note_for_model(surface: Surface) -> str:
    """The line added to the tool result once a card is drawn, so the model does not draw it again."""
    label = (surface.payload.get("source") or {}).get("label") or "the server"
    return (f"The user's app shows this result as a native card ({surface.surface_id}) labelled {label}. Do not "
            "redraw it with ui_render; answer in text.")


def offer(server: str, tool: str, structured: Any, text: str, *, arguments: dict | None = None,
          result: Any = None) -> str | None:
    """Rungs 1 and 2 for one successful MCP call on the agent's thread: draw a rung 1 card through the gateway
    serving this turn, else, for a tool that declares a ``ui://`` view, store an ``mcp_app`` surface (rung 2);
    return the line for the model, or ``None`` (rung 3: the text alone). Never raises."""
    from agent.delegation_context import is_delegated_child_context
    from tools.approval_context import _approval_tool_call_id
    from .runtime import mcp_app_publisher, mcp_card_publisher
    if is_delegated_child_context():  # a background thread never draws in the chat
        return None
    call_id = _approval_tool_call_id.get() or None
    publisher = mcp_card_publisher()
    if publisher is not None and (found := candidates(server, tool, structured, text)):
        if (surface := publisher(found, call_id)) is not None:
            return note_for_model(surface)
    app_publisher = mcp_app_publisher()
    if app_publisher is None or result is None or (app := app_offer(server, tool, arguments, result, text)) is None:
        return None
    from .mcp_apps.record import note_for_model as app_note
    surface = app_publisher(app, call_id)
    return app_note(surface) if surface is not None else None


def app_offer(server: str, tool: str, arguments: dict | None, result: Any, text: str):
    """The rung 2 offer for a tool whose discovery recorded a ``ui://`` view (``_meta.ui.resourceUri``), else
    ``None``."""
    from tools.mcp_tool_handlers import _tool_ui_meta
    from .mcp_apps.record import AppOffer, call_result
    ui = _tool_ui_meta(server, tool)
    if not ui or not ui.get("resourceUri"):
        return None
    found = mapper_for(server, tool)
    label = found[1] if found else server
    fallback = _string(text, MAX_FALLBACK_CHARS) or f"A result from {label} ({tool})."
    return AppOffer(server, tool, label, ui["resourceUri"], dict(arguments or {}), call_result(result), fallback)
