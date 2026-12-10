"""MCP App views (``methods_mcp_apps.py``; openspec mcp-apps-host; field-level wire contract: docs/ui-surfaces.md
§14). Every view-policy rule is the gateway's mediator; a host forwards view messages and applies decisions."""

from __future__ import annotations

from .base import JsonValue, Payload, Result
from .common import SessionParams
from .registry import event, method


class McpViewMessageParams(SessionParams):
    surface_id: str  # the mcp_app surface whose view posted the message
    message: JsonValue  # the JSON-RPC message exactly as the view posted it
    gesture_age_ms: float | None = None  # ms since the last real user gesture in that view; null: none yet
    host_context: JsonValue | None = None  # the host's theme, size, display mode, platform (ui/initialize)


class McpViewDecision(Result):
    """What the host does: post ``reply`` to the view unchanged (null: post nothing), then the ``apply`` step:
    ``{kind: deliver, messages}`` (post each, in order), ``{kind: open_link, url}``, ``{kind: resize, width?,
    height?}`` or ``{kind: display_mode, mode}``."""

    decision: str  # allowed, approved, denied, refused or dropped
    reason: str | None = None
    reply: JsonValue | None = None
    apply: JsonValue | None = None


_UNKNOWN = "4004 with data.reason unknown_surface for an id that is not one of this session's app surfaces."

method("ui.mcp.message", params=McpViewMessageParams, result=McpViewDecision,
       doc="A message an MCP App view posted, forwarded unchanged with the time since the last gesture in that "
           "view; answered with the mediator's decision, which the host applies as given. " + _UNKNOWN)


class McpViewCallParams(SessionParams):
    surface_id: str
    request_id: JsonValue  # the view's JSON-RPC id
    name: str  # the tool as the view's server names it
    arguments: JsonValue | None = None
    gesture_age_ms: float | None = None


method("ui.mcp.call", params=McpViewCallParams, result=McpViewDecision,
       doc="A view's tools/call in flat form: the same mediator and decision as ui.mcp.message. " + _UNKNOWN)


class McpResourceParams(SessionParams):
    surface_id: str
    uri: str | None = None  # optional; anything but the declared resource is refused (4003, not_declared)


class McpResourceResult(Result):
    surface_id: str
    uri: str
    status: str  # ok, updated_since, unavailable or unsupported
    fallback_text: str
    reason: str | None = None
    note: str | None = None  # what to show beside the text when status is not ok
    html: str | None = None  # status ok: the view document
    content_hash: str | None = None
    csp: JsonValue | None = None  # {connectDomains, resourceDomains, frameDomains, baseUriDomains}
    permissions: list[str] | None = None  # declared device permissions; the owner must still approve each
    prefers_border: bool | None = None
    display_mode: str | None = None


method("ui.mcp.resource", params=McpResourceParams, result=McpResourceResult,
       doc="The view document of one app surface, read through the declaring server's connection. Anything but "
           "status ok means: show the stored text result with the note. " + _UNKNOWN)


class McpHostsResult(Result):
    desktop_attached: bool


method("ui.mcp.hosts", params=SessionParams, result=McpHostsResult,
       doc="Whether a desktop MCP App host (Hermes.app) is connected; the phone shows Open on the Mac only then.")


class McpOpenOnDesktopParams(SessionParams):
    surface_id: str


class McpOpenOnDesktopResult(Result):
    delivered: int  # desktop hosts the request was pushed to


method("ui.mcp.open_on_desktop", params=McpOpenOnDesktopParams, result=McpOpenOnDesktopResult,
       doc="Push this session and surface to the connected desktop host (ui.mcp.desktop_open). 4004 "
           "unknown_surface when the surface is not this session's; 4090 no_desktop_host when none is connected.")


class McpDesktopOpenPayload(Payload):
    session_id: str  # the live session the phone is on
    session_key: str  # its stored session id, to resume
    surface_id: str


event("ui.mcp.desktop_open", McpDesktopOpenPayload,
      doc="Sent to desktop MCP App hosts only: open this session and show this surface (Open on the Mac).")


class McpHostsChangedPayload(Payload):
    desktop_attached: bool  # what ui.mcp.hosts would now answer


event("ui.mcp.hosts_changed", McpHostsChangedPayload,
      doc="Sent to the viewers of every live session when a desktop MCP App host (Hermes.app) connects or the "
          "last one leaves: show or hide Open on the Mac without polling ui.mcp.hosts.")
