"""What an MCP server declares for an app view, read defensively (openspec mcp-apps-host; MCP Apps spec).

A tool says it has a view in ``_meta.ui``: ``resourceUri`` (a ``ui://`` resource on the same server) and
``visibility`` (who may call it: ``"model"``, ``"app"``; both when unstated). The resource is HTML with the
MIME type ``text/html;profile=mcp-app``; its content's ``_meta.ui`` may list the domains the view may reach
(``csp``) and the device permissions it asks for (``permissions``). Everything here is server-supplied and
untrusted: anything malformed reads as "not declared", which never widens what a view may do.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
from dataclasses import dataclass
from typing import Any

UI_SCHEME = "ui://"
MAX_URI_CHARS = 2048
MIME_TYPE = "text/html;profile=mcp-app"
# The largest view document the gateway hands a host; a larger one degrades to the text result.
MAX_RESOURCE_BYTES = 2 * 1024 * 1024
VISIBILITY = ("model", "app")
CSP_KEYS = ("connectDomains", "resourceDomains", "frameDomains", "baseUriDomains")
PERMISSION_KEYS = ("camera", "microphone", "geolocation", "clipboardWrite")
_MAX_DOMAINS = 32
_MAX_DOMAIN_CHARS = 253


def _get(obj: Any, key: str) -> Any:
    return obj.get(key) if isinstance(obj, dict) else None


def _meta_of(obj: Any) -> Any:
    """``_meta`` of an SDK model (``meta`` on mcp 2.x) or of a plain dict (a schema-cache row, a wire object)."""
    if isinstance(obj, dict):
        return obj.get("_meta", obj.get("meta"))
    return getattr(obj, "meta", None) if getattr(obj, "meta", None) is not None else getattr(obj, "_meta", None)


def ui_uri(value: Any) -> str | None:
    if isinstance(value, str) and value.startswith(UI_SCHEME) and len(value) <= MAX_URI_CHARS \
            and value.isprintable() and not any(ch.isspace() for ch in value):
        return value
    return None


def tool_ui(meta: Any) -> dict | None:
    """A tool's checked ``_meta.ui``: ``{"resourceUri": str | None, "visibility": [...]}``, or ``None`` when it
    declares none. The older flat key ``ui/resourceUri`` is read too. A malformed ``visibility`` reads as
    ``["model"]``: a view may then call nothing, so a server's mistake can only take access away."""
    if not isinstance(meta, dict):
        return None
    ui, flat = meta.get("ui"), meta.get("ui/resourceUri")
    if not isinstance(ui, dict) and flat is None:
        return None
    ui = ui if isinstance(ui, dict) else {}
    uri = ui_uri(ui.get("resourceUri", flat))
    visibility = ui.get("visibility", list(VISIBILITY))
    if not isinstance(visibility, list) or not visibility or not all(v in VISIBILITY for v in visibility):
        visibility = ["model"]
    return {"resourceUri": uri, "visibility": [v for v in VISIBILITY if v in visibility]}


def tool_ui_of(mcp_tool: Any) -> dict | None:
    """:func:`tool_ui` of an MCP ``Tool`` (SDK object or schema-cache stand-in)."""
    return tool_ui(_meta_of(mcp_tool))


def destructive_hint(mcp_tool: Any) -> bool | None:
    """The tool's ``destructiveHint`` when it is exactly ``True`` or ``False``; ``None`` when unstated."""
    annotations = getattr(mcp_tool, "annotations", None)
    if isinstance(annotations, dict):
        hint = annotations.get("destructiveHint", annotations.get("destructive_hint"))
    else:
        hint = getattr(annotations, "destructive_hint", getattr(annotations, "destructiveHint", None))
    return hint if isinstance(hint, bool) else None


def app_callable(ui: dict | None) -> bool:
    """Whether a view may call the tool (from its own server; the mediator checks that). The MCP Apps spec
    defaults ``visibility`` to ``["model", "app"]`` when omitted, so a tool without ``_meta.ui`` is callable;
    one that declares a visibility must include ``app``. Approval rules still apply to every call."""
    return ui is None or (isinstance(ui, dict) and "app" in (ui.get("visibility") or ()))


def model_visible(ui: dict | None) -> bool:
    """Whether the model is offered the tool: no ``_meta.ui``, or a visibility that includes ``model``. An app-only
    tool (``["app"]``) is hidden from the model, as the MCP Apps spec asks of hosts; its view still calls it."""
    return not isinstance(ui, dict) or "model" in (ui.get("visibility") or ())


def is_destructive(read_only: bool, hint: bool | None) -> bool:
    """MCP's defaults: a tool that is not read-only is destructive unless it says ``destructiveHint: false``."""
    return not read_only and hint is not False


# ── the resource ──────────────────────────────────────────────────────────────────────────────

class ResourceRefused(Exception):
    """The declared resource cannot be hosted: ``reason`` is ``unsupported_type``, ``too_large`` or
    ``malformed``."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


@dataclass(frozen=True)
class Resource:
    uri: str
    html: str
    content_hash: str
    csp: dict
    permissions: list[str]
    prefers_border: bool | None


def _is_app_mime(value: Any) -> bool:
    if not isinstance(value, str):
        return False
    kind, *params = [part.strip().lower() for part in value.split(";")]
    return kind == "text/html" and "profile=mcp-app" in params


def _domains(value: Any) -> list[str]:
    if not isinstance(value, list):
        return []
    return [d for d in value if isinstance(d, str) and 0 < len(d) <= _MAX_DOMAIN_CHARS and d.isprintable()
            and not any(ch.isspace() or ch in ";,'\"" for ch in d)][:_MAX_DOMAINS]


def content_hash(html: str) -> str:
    return "sha256:" + hashlib.sha256(html.encode("utf-8")).hexdigest()


def resource(uri: str, contents: Any) -> Resource:
    """The view document among a ``resources/read`` result's *contents* (wire dicts) for *uri*. Exactly one
    entry must be that URI with the MCP App MIME type, as text or base64 UTF-8."""
    if not isinstance(contents, list):
        raise ResourceRefused("malformed")
    entries = [c for c in contents if isinstance(c, dict) and c.get("uri") == uri]
    if len(entries) != 1:
        raise ResourceRefused("malformed")
    entry = entries[0]
    if not _is_app_mime(entry.get("mimeType")):
        raise ResourceRefused("unsupported_type")
    text, blob = entry.get("text"), entry.get("blob")
    if isinstance(text, str):
        raw = text.encode("utf-8")
    elif isinstance(blob, str):
        if len(blob) > MAX_RESOURCE_BYTES * 4 // 3 + 4:
            raise ResourceRefused("too_large")
        try:
            raw = base64.b64decode(blob, validate=True)
        except (binascii.Error, ValueError):
            raise ResourceRefused("malformed") from None
    else:
        raise ResourceRefused("malformed")
    if len(raw) > MAX_RESOURCE_BYTES:
        raise ResourceRefused("too_large")
    try:
        html = raw.decode("utf-8")
    except UnicodeDecodeError:
        raise ResourceRefused("malformed") from None
    ui = _get(_meta_of(entry), "ui")
    csp_raw = _get(ui, "csp")
    csp = {key: _domains(_get(csp_raw, key)) for key in CSP_KEYS}
    perms_raw = _get(ui, "permissions")
    permissions = [key for key in PERMISSION_KEYS if isinstance(perms_raw, dict) and key in perms_raw]
    border = _get(ui, "prefersBorder")
    return Resource(uri, html, content_hash(html), csp, permissions, border if isinstance(border, bool) else None)
