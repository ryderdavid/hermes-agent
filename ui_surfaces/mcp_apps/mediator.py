"""The one place MCP App view policy lives (openspec mcp-apps-host, design M4 and M8).

A host is a thin transport. For each message a view posts, it forwards the message with the view's surface
id and the time since the last real user gesture in that view, then applies the :class:`Decision` as given:
it posts ``reply`` to the view unchanged (when there is one) and does what ``apply`` says (open a link,
resize, change the display mode, deliver the replayed notifications). No host decides anything itself.

The rules (Hermes' own where the MCP Apps spec leaves consent to the host):

- Only well-formed JSON-RPC 2.0 messages of the known kinds are handled. Anything else is dropped; a request
  of an unknown kind is answered with an error and nothing is done.
- ``tools/call``: a tool of the view's own server whose ``_meta.ui.visibility`` includes ``app``. Read-only
  runs; a destructive tool (MCP's default for one that is not read-only) is always held for the owner, every
  time; any other goes through the existing trust policy, asked as "<server>'s view wants to run <tool>".
- ``resources/read``: only the view's own declared resource.
- ``ui/message``: only within :data:`GESTURE_WINDOW_MS` of a gesture; it becomes a hidden turn
  ``[app message · <server>]``, untrusted.
- ``ui/open-link``: after a gesture, http, https, mailto and tel only.
- ``ui/update-model-context``: kept on the surface, cut to about 4 KB.
- One audit line per message (``audit.py``), never a payload.

The gateway's side effects come through :class:`Ports`, so a test host and the gateway get the same decision
from the same code.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any, Protocol
from urllib.parse import urlsplit

from . import audit, record

JSONRPC = "2.0"
# The MCP Apps protocol version this host speaks (ext-apps, stable 2026-01-26).
PROTOCOL_VERSION = "2026-01-26"
GESTURE_WINDOW_MS = 5000
MAX_MESSAGE_BYTES = 262144
MAX_METHOD_CHARS = 128
MAX_ID_CHARS = 128
MAX_LINK_CHARS = 2048
LINK_SCHEMES = ("http", "https", "mailto", "tel")
MAX_VIEW_WIDTH, MAX_VIEW_HEIGHT = 4096, 8192
MAX_HOST_CONTEXT_BYTES = 16384
HOST_CONTEXT_KEYS = ("theme", "styles", "displayMode", "availableDisplayModes", "containerDimensions", "locale",
                     "timeZone", "userAgent", "platform", "deviceCapabilities", "safeAreaInsets")
# Statuses in which a view does nothing: its surface was removed or failed.
CLOSED = frozenset({"removed", "error"})

# JSON-RPC error codes. -32000 is a refusal by the host's policy; data.reason names the rule.
INVALID_PARAMS, METHOD_NOT_FOUND, REFUSED = -32602, -32601, -32000

REQUESTS = frozenset({"ui/initialize", "ping", "tools/call", "resources/read", "ui/message", "ui/open-link",
                      "ui/update-model-context", "ui/request-display-mode"})
NOTIFICATIONS = frozenset({"ui/notifications/initialized", "ui/notifications/size-changed", "notifications/message"})


@dataclass(frozen=True)
class View:
    """What the gateway knows about the surface a message came from (never what the view says it is)."""

    session_id: str
    surface_id: str
    status: str
    record: dict

    @property
    def server(self) -> str:
        return str(self.record.get("server") or "")

    @property
    def resource_uri(self) -> str:
        return str(self.record.get("resource_uri") or "")


@dataclass(frozen=True)
class ToolPolicy:
    """One tool of a server as discovery recorded it. ``needs_approval``: the existing trust policy would ask
    before a call (a write-capable tool on a ``trust: untrusted`` server with no remembered answer)."""

    app_callable: bool
    read_only: bool
    destructive: bool
    needs_approval: bool


class CallFailed(Exception):
    """The tool or resource call reached no result; ``message`` is safe to show the view."""


class Ports(Protocol):
    def tool_policy(self, server: str, tool: str) -> ToolPolicy | None: ...
    def other_server(self, server: str, name: str) -> str | None: ...
    def ask(self, view: View, tool: str, *, destructive: bool) -> bool: ...
    def call_tool(self, view: View, tool: str, arguments: dict) -> dict: ...
    def read_resource(self, view: View) -> dict: ...
    def post_message(self, view: View, block: str) -> bool: ...
    def store_context(self, view: View, context: dict) -> None: ...
    def store_display_mode(self, view: View, mode: str) -> None: ...


@dataclass(frozen=True)
class Decision:
    """What the host does with one view message. ``decision`` is ``allowed``, ``approved``, ``denied``,
    ``refused`` or ``dropped``; ``reason`` names the rule. ``reply`` is the JSON-RPC response to post to the
    view unchanged (``None``: post nothing); ``apply`` is the host's own step, if any."""

    decision: str
    reason: str | None
    reply: dict | None
    apply: dict | None
    method: str | None
    tool: str | None
    request_id: Any
    audit_line: str

    def wire(self) -> dict:
        out: dict = {"decision": self.decision, "reply": self.reply, "apply": self.apply}
        if self.reason:
            out["reason"] = self.reason
        return out


def _result(request_id: Any, result: dict) -> dict:
    return {"jsonrpc": JSONRPC, "id": request_id, "result": result}


def _error(request_id: Any, code: int, message: str, reason: str | None = None) -> dict:
    error: dict = {"code": code, "message": message}
    if reason:
        error["data"] = {"reason": reason}
    return {"jsonrpc": JSONRPC, "id": request_id, "error": error}


def _valid_id(value: Any) -> bool:
    return (isinstance(value, int) and not isinstance(value, bool)) or (
        isinstance(value, str) and 0 < len(value) <= MAX_ID_CHARS)


def well_formed(message: Any) -> str | None:
    """``None`` for a well-formed JSON-RPC 2.0 request or notification, else why it is dropped."""
    if not isinstance(message, dict) or message.get("jsonrpc") != JSONRPC:
        return "malformed"
    method = message.get("method")
    if not isinstance(method, str) or not 0 < len(method) <= MAX_METHOD_CHARS:
        return "malformed"  # a response, or no method: the gateway sent the view no request to answer
    if "id" in message and not _valid_id(message["id"]):
        return "malformed"
    if "params" in message and not isinstance(message["params"], dict):
        return "malformed"
    try:
        size = len(json.dumps(message, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))
    except (TypeError, ValueError):
        return "malformed"
    return "too_large" if size > MAX_MESSAGE_BYTES else None


def gesture_recent(gesture_age_ms: Any) -> bool:
    """Whether the host saw a real user gesture in this view within the window. ``None`` (no gesture yet), a
    negative or non-number age all read as no gesture."""
    return (isinstance(gesture_age_ms, (int, float)) and not isinstance(gesture_age_ms, bool)
            and 0 <= gesture_age_ms <= GESTURE_WINDOW_MS)


def link_allowed(url: Any) -> bool:
    if not isinstance(url, str) or not 0 < len(url) <= MAX_LINK_CHARS or not url.isprintable() \
            or any(ch.isspace() for ch in url):
        return False
    try:
        parts = urlsplit(url)
    except ValueError:
        return False
    if parts.scheme.lower() not in LINK_SCHEMES:
        return False
    return bool(parts.netloc) if parts.scheme.lower() in ("http", "https") else bool(parts.path)


def host_context(raw: Any) -> dict:
    """The host's own context (theme, size, display mode, platform) for ``ui/initialize``: known keys only."""
    if not isinstance(raw, dict):
        return {}
    kept = {key: raw[key] for key in HOST_CONTEXT_KEYS if key in raw}
    try:
        size = len(json.dumps(kept, ensure_ascii=False).encode("utf-8"))
    except (TypeError, ValueError):
        return {}
    return kept if size <= MAX_HOST_CONTEXT_BYTES else {}


def _clamp(value: Any, limit: int) -> int | None:
    if not isinstance(value, (int, float)) or isinstance(value, bool) or value != value:
        return None
    return int(max(0, min(limit, value)))


class Mediator:
    """Decides every message of every view, whichever host forwarded it."""

    def __init__(self, ports: Ports, *, host_name: str = "Hermes", host_version: str = "1") -> None:
        self.ports = ports
        self.host_info = {"name": host_name, "version": host_version}

    def handle(self, view: View, message: Any, gesture_age_ms: Any = None, host_ctx: Any = None) -> Decision:
        reason = well_formed(message)
        if reason is not None:
            return self._decide(view, None, None, None, "dropped", reason)
        method, request_id = message["method"], message.get("id")
        params = message.get("params") or {}
        if method in REQUESTS and "id" not in message:
            return self._decide(view, method, None, None, "dropped", "needs_id")
        if method in NOTIFICATIONS and "id" in message:
            return self._decide(view, method, None, request_id, "dropped", "unexpected_id")
        if method not in REQUESTS and method not in NOTIFICATIONS:
            if "id" not in message:
                return self._decide(view, method, None, None, "dropped", "unknown_method")
            return self._decide(view, method, None, request_id, "refused", "unknown_method",
                                reply=_error(request_id, METHOD_NOT_FOUND, f"method not found: {method}"))
        if view.status in CLOSED and method != "ping":
            reply = _error(request_id, REFUSED, "this view is closed", "view_closed") if "id" in message else None
            return self._decide(view, method, None, request_id, "refused" if reply else "dropped", "view_closed",
                                reply=reply)
        handler = getattr(self, "_" + method.replace("/", "_").replace("-", "_"))
        return handler(view, request_id, params, gesture_age_ms, host_ctx)

    # ── bookkeeping ──────────────────────────────────────────────────────────────────────────

    def _decide(self, view: View, method: str | None, tool: str | None, request_id: Any, decision: str,
                reason: str | None, *, reply: dict | None = None, apply: dict | None = None) -> Decision:
        # A method or tool name the view made up is its own text, not a name: the line says only that it was unknown.
        known = method in REQUESTS or method in NOTIFICATIONS
        line = audit.log(session_id=view.session_id, surface_id=view.surface_id, server=view.server or None,
                         method=method if known else None, tool=tool if reason != "unknown_tool" else None,
                         decision=decision, reason=reason,
                         request_id=request_id if _valid_id(request_id) else None)
        return Decision(decision, reason, reply, apply, method, tool, request_id, line)

    def _refuse(self, view: View, method: str, request_id: Any, reason: str, message: str, *,
                tool: str | None = None, code: int = REFUSED) -> Decision:
        return self._decide(view, method, tool, request_id, "refused", reason,
                            reply=_error(request_id, code, message, reason))

    # ── start-up and housekeeping ────────────────────────────────────────────────────────────

    def _ui_initialize(self, view, request_id, params, gesture_age_ms, host_ctx) -> Decision:
        result = {"protocolVersion": PROTOCOL_VERSION, "hostInfo": self.host_info,
                  "hostCapabilities": {"openLinks": {}, "serverTools": {}, "serverResources": {}, "logging": {},
                                       "updateModelContext": {"text": {}}, "message": {"text": {}}},
                  "hostContext": {**host_context(host_ctx), "displayMode": view.record.get("display_mode", "inline")}}
        return self._decide(view, "ui/initialize", None, request_id, "allowed", None,
                            reply=_result(request_id, result))

    def _ui_notifications_initialized(self, view, request_id, params, gesture_age_ms, host_ctx) -> Decision:
        # The view is ready: it gets the stored tool input, then the tool result (design M6, restore order).
        return self._decide(view, "ui/notifications/initialized", None, None, "allowed", None,
                            apply={"kind": "deliver", "messages": record.replay(view.record)})

    def _ping(self, view, request_id, params, gesture_age_ms, host_ctx) -> Decision:
        return self._decide(view, "ping", None, request_id, "allowed", None, reply=_result(request_id, {}))

    def _notifications_message(self, view, request_id, params, gesture_age_ms, host_ctx) -> Decision:
        # A view's log line: accepted and discarded (its text is never logged).
        return self._decide(view, "notifications/message", None, None, "allowed", "discarded")

    def _ui_notifications_size_changed(self, view, request_id, params, gesture_age_ms, host_ctx) -> Decision:
        width, height = _clamp(params.get("width"), MAX_VIEW_WIDTH), _clamp(params.get("height"), MAX_VIEW_HEIGHT)
        if width is None and height is None:
            return self._decide(view, "ui/notifications/size-changed", None, None, "dropped", "invalid_params")
        size = {key: value for key, value in (("width", width), ("height", height)) if value is not None}
        return self._decide(view, "ui/notifications/size-changed", None, None, "allowed", None,
                            apply={"kind": "resize", **size})

    def _ui_request_display_mode(self, view, request_id, params, gesture_age_ms, host_ctx) -> Decision:
        mode, current = params.get("mode"), view.record.get("display_mode", "inline")
        if mode not in record.DISPLAY_MODES:
            return self._decide(view, "ui/request-display-mode", None, request_id, "refused", "unsupported_mode",
                                reply=_result(request_id, {"mode": current}))
        if mode != current:
            self.ports.store_display_mode(view, mode)
        return self._decide(view, "ui/request-display-mode", None, request_id, "allowed", None,
                            reply=_result(request_id, {"mode": mode}), apply={"kind": "display_mode", "mode": mode})

    # ── tools and resources ──────────────────────────────────────────────────────────────────

    def _tools_call(self, view, request_id, params, gesture_age_ms, host_ctx) -> Decision:
        method, name, arguments = "tools/call", params.get("name"), params.get("arguments", {})
        if not isinstance(name, str) or not name or len(name) > MAX_METHOD_CHARS or not isinstance(arguments, dict):
            return self._refuse(view, method, request_id, "invalid_params", "tools/call needs a name and object "
                                "arguments", code=INVALID_PARAMS)
        policy = self.ports.tool_policy(view.server, name)
        if policy is None:
            if self.ports.other_server(view.server, name) is not None:
                return self._refuse(view, method, request_id, "other_server",
                                    "a view may call only its own server's tools", tool=name)
            return self._refuse(view, method, request_id, "unknown_tool", "no such tool on this server", tool=name)
        if not policy.app_callable:
            return self._refuse(view, method, request_id, "not_app_callable",
                                "this tool is not marked as callable by apps", tool=name)
        decision, reason = "allowed", "read_only" if policy.read_only else None
        if not policy.read_only and (policy.destructive or policy.needs_approval):
            reason = "destructive" if policy.destructive else "trust_policy"
            decision = "approved" if self.ports.ask(view, name, destructive=policy.destructive) else "denied"
        if decision == "denied":
            return self._decide(view, method, name, request_id, "denied", reason,
                                reply=_error(request_id, REFUSED, "the owner did not approve this call", "denied"))
        try:
            result = self.ports.call_tool(view, name, arguments)
        except CallFailed as failed:
            return self._decide(view, method, name, request_id, decision, "call_failed",
                                reply=_error(request_id, REFUSED, str(failed) or "the call failed", "call_failed"))
        return self._decide(view, method, name, request_id, decision, reason, reply=_result(request_id, result))

    def _resources_read(self, view, request_id, params, gesture_age_ms, host_ctx) -> Decision:
        if params.get("uri") != view.resource_uri:
            return self._refuse(view, "resources/read", request_id, "not_declared",
                                "a view may read only its own declared resource")
        try:
            result = self.ports.read_resource(view)
        except CallFailed as failed:
            return self._decide(view, "resources/read", None, request_id, "allowed", "call_failed",
                                reply=_error(request_id, REFUSED, str(failed) or "the read failed", "call_failed"))
        return self._decide(view, "resources/read", None, request_id, "allowed", None,
                            reply=_result(request_id, result))

    # ── what a view asks of the chat ─────────────────────────────────────────────────────────

    def _ui_message(self, view, request_id, params, gesture_age_ms, host_ctx) -> Decision:
        if not gesture_recent(gesture_age_ms):
            return self._refuse(view, "ui/message", request_id, "no_gesture",
                                "a view may post to the chat only right after the owner used it")
        text = record.message_text(params)
        if not text:
            return self._refuse(view, "ui/message", request_id, "invalid_params", "ui/message needs user text",
                                code=INVALID_PARAMS)
        if not self.ports.post_message(view, record.message_block(view.record, text)):
            return self._refuse(view, "ui/message", request_id, "not_delivered", "the chat did not take the message")
        return self._decide(view, "ui/message", None, request_id, "allowed", None, reply=_result(request_id, {}))

    def _ui_open_link(self, view, request_id, params, gesture_age_ms, host_ctx) -> Decision:
        if not gesture_recent(gesture_age_ms):
            return self._refuse(view, "ui/open-link", request_id, "no_gesture",
                                "a view may open a link only right after the owner used it")
        url = params.get("url")
        if not link_allowed(url):
            return self._refuse(view, "ui/open-link", request_id, "scheme_not_allowed",
                                "only http, https, mailto and tel links open")
        return self._decide(view, "ui/open-link", None, request_id, "allowed", None, reply=_result(request_id, {}),
                            apply={"kind": "open_link", "url": url})

    def _ui_update_model_context(self, view, request_id, params, gesture_age_ms, host_ctx) -> Decision:
        context = record.capped_context(params)
        self.ports.store_context(view, context)
        return self._decide(view, "ui/update-model-context", None, request_id, "allowed",
                            "truncated" if context["truncated"] else None, reply=_result(request_id, {}))
