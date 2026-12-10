"""Rung 2 for MCP results: MCP App views for shared clients (openspec mcp-apps-host, design M4, M6, M8 and M9;
docs/ui-surfaces.md §14). The ``mcp_app`` surface stored after a tool that declares a ``ui://`` view returns,
the view document (``ui.mcp.resource``), every message a view posts (``ui.mcp.message``, and ``ui.mcp.call``
for its tool calls), the model context of views on screen (``prompt.submit`` ``mcp_app_context``), and "Open
on the Mac" (``ui.mcp.open_on_desktop``). Every rule lives in ``ui_surfaces/mcp_apps/mediator.py``; this module
resolves the live session, its viewers, its database and the MCP connection, and publishes."""

import contextlib
import threading

from .method_ctx import HandlerRegistry, bind_module

_registry = HandlerRegistry()
method = _registry.method

# ``prompt.submit`` param: the app surfaces displayed or selected in the client when the message was sent.
MCP_APP_CONTEXT_PARAM = "mcp_app_context"
_MCP_APP_CONTEXT_MAX = 8
# Whether a desktop host was connected when ``ui.mcp.hosts_changed`` last went out (a container: handlers are
# rebound onto server.py globals), and the lock that keeps two changes from crossing.
_mcp_hosts_state = {"desktop_attached": False}
_mcp_hosts_lock = threading.Lock()


# ── rung 2: the stored surface ────────────────────────────────────────────────────────────────

def _mcp_desktop_hosts() -> list:
    """Connected clients that are desktop MCP App hosts (``Hermes.app``), whatever session they show."""
    from ui_surfaces import capabilities
    with _live_transports_lock:
        peers = list(_live_transports)
    return [peer for peer in peers if _transport_is_live_peer(peer) and capabilities.is_desktop_host(peer)]


def _mcp_app_publish(offer, tool_call_id: str | None):
    """Store an MCP result whose tool declares a view as an ``mcp_app`` surface in the session whose turn is
    calling, and send its snapshot; ``None`` (rung 3) without a live session, storage or a host that may show
    it, on a local model's turn, or when the record is too large. A host is a viewer of the session that hosts
    this server's views, or a desktop host anywhere (the target of "Open on the Mac")."""
    from agent.inference_locality import agent_is_local
    from ui_surfaces import capabilities, diagnostics, limits, mcp_results
    from ui_surfaces.locks import conversation_lock
    from ui_surfaces.mcp_apps import record
    from ui_surfaces.store import SurfaceLimitError
    sid, session = _surface_tool_session()
    if session is None:
        # A Desktop chat on the canonical wire: its turn runs on the session authority, not a session here.
        from gateway.local_mcp_apps import turn_session
        found = turn_session()
        if found is None:
            diagnostics.log("mcp_app", name=mcp_results.card_name(offer.server, offer.tool, tool_call_id),
                            reason="no_session")
            return None
        sid, session = found
    if agent_is_local(session.get("agent")):
        diagnostics.log("mcp_app", session_id=sid, reason="local_model")
        return None
    hosts = [peer for peer in _session_live_transports(session)
             if capabilities.hosts_app(peer, record.RENDERER, record.VERSION, offer.server)]
    if not hosts and not _mcp_desktop_hosts():
        diagnostics.log("mcp_app", session_id=sid, reason="no_host")
        return None
    limit = min([limits.MAX_PAYLOAD_BYTES, *(capabilities.advertised(peer).max_payload_bytes for peer in hosts)])
    stored = record.payload(offer)
    name = mcp_results.card_name(offer.server, offer.tool, tool_call_id)
    if not record.fits(stored, limit):
        diagnostics.log("mcp_app", session_id=sid, name=name, reason="too_large")
        return None
    with _surface_store(session) as (db, store, conversation, _transcript):
        if db is None:
            return None
        with conversation_lock("render", conversation):
            try:
                surface = store.save(conversation, store.reserve_id(conversation, name), name=name,
                                     renderer=record.RENDERER, renderer_version=record.VERSION, catalog_id=None,
                                     title=f"{offer.label} · {offer.tool}"[:limits.MAX_TITLE_CHARS],
                                     fallback_text=offer.fallback_text, actions=(), payload=stored,
                                     tool_call_id=tool_call_id)
            except SurfaceLimitError:
                diagnostics.log("mcp_app", session_id=sid, name=name, reason="too_many_surfaces")
                return None
    if tool_call_id and not session.get("authority_session"):
        session[_MCP_CARD_PENDING] = True  # methods_surfaces: the MCP tool row is annotated on tool.completed
    _mcp_publish_snapshot(sid, session, surface)
    diagnostics.log("mcp_app", session_id=sid, surface_id=surface.surface_id, name=name, renderer=surface.renderer,
                    revision=surface.revision, viewers=len(hosts), reason="stored")
    return surface


def _mcp_publish_snapshot(sid: str, session: dict, surface) -> None:
    """Send a surface's snapshot to the session's viewers: through tui_gateway's emit, or onto the event stream
    of a session the session authority owns (``gateway/local_mcp_apps.py``)."""
    if (publish := session.get("surface_publish")) is not None:
        publish("ui.surface.snapshot", {"surface": surface.envelope()})
    else:
        _publish_surface_snapshot(sid, surface)


def _mcp_session(params: dict, rid):
    """``(session, error)`` for a ``ui.mcp.*`` request: a session here, else a session the session authority
    owns that the calling connection views (a Desktop chat on the canonical wire)."""
    sid = params.get("session_id") if isinstance(params, dict) else None
    if isinstance(sid, str) and sid and sid not in _sessions:
        from gateway.local_mcp_apps import viewer_session
        if (session := viewer_session(sid, current_transport())) is not None:
            return session, None
    return _sess_nowait(params, rid)


def _mcp_app_surface(session: dict, surface_id: str):
    """This session's ``mcp_app`` surface *surface_id*, or ``None`` (missing, another session's, another kind)."""
    from ui_surfaces.mcp_apps import record
    with _surface_store(session) as (_db, store, conversation, _transcript):
        surface = store.get(conversation, surface_id) if store is not None else None
    return surface if record.is_app(surface) else None


def _mcp_app_update(sid: str, session: dict, surface_id: str, **changes):
    """Merge *changes* into an app surface's record as its next revision and send the new snapshot (the
    inspector shows the model context it keeps). A concurrent change is retried on the stored revision."""
    from ui_surfaces.locks import conversation_lock
    from ui_surfaces.mcp_apps import record
    from ui_surfaces.store import SurfaceRevisionConflict
    surface = None
    with _surface_store(session) as (_db, store, conversation, _transcript):
        if store is None:
            return None
        with conversation_lock("render", conversation):
            for _attempt in range(3):
                current = store.get(conversation, surface_id)
                if not record.is_app(current):
                    return None
                try:
                    surface = store.save(conversation, surface_id, name=current.name, renderer=current.renderer,
                                         renderer_version=current.renderer_version, catalog_id=current.catalog_id,
                                         title=current.title, fallback_text=current.fallback_text,
                                         actions=current.actions, payload={**current.payload, **changes},
                                         status=current.status, expected_revision=current.revision)
                    break
                except SurfaceRevisionConflict:
                    continue
    if surface is not None:
        _mcp_publish_snapshot(sid, session, surface)
    return surface


# ── the mediator's ports onto this gateway ─────────────────────────────────────────────────────

def _mcp_view_ports(sid: str, session: dict):
    """The gateway's side of :class:`ui_surfaces.mcp_apps.mediator.Ports` for one session."""
    import json
    from types import SimpleNamespace

    from ui_surfaces.mcp_apps import meta, record
    from ui_surfaces.mcp_apps.mediator import CallFailed, ToolPolicy

    def tool_policy(server: str, tool: str):
        from tools import mcp_tool_handlers as handlers
        if not handlers._tool_known(server, tool):
            return None
        return ToolPolicy(app_callable=meta.app_callable(handlers._tool_ui_meta(server, tool)),
                          read_only=handlers._tool_is_read_only(server, tool),
                          destructive=handlers._tool_destructive(server, tool),
                          needs_approval=handlers._view_trust_needs_approval(server, tool))

    def other_server(server: str, name: str):
        from tools import mcp_tool as core
        from tools.mcp_tool_scope import _key_name
        registered = core._mcp_tool_server_names.get(name)
        if registered and registered != server:
            return registered
        with core._lock:
            owners = [_key_name(key) for key, tools in core._tool_read_only_hints.items() if name in tools]
        return next((owner for owner in owners if owner != server), None)

    def ask(view, tool: str, *, destructive: bool) -> bool:
        from tools.approval_prompt import request_elicitation_consent
        from tools.mcp_tool_handlers import _trust_approval_key
        server = view.server
        head = f"{server}'s view wants to run {tool}"
        if destructive:
            description = (f"An app view from MCP server '{server}' asked to run '{tool}', which may change or "
                           "delete data. Approve once to run it, or deny to block it. App views are third-party "
                           "interfaces: this is asked every time.")
        else:
            description = (f"An app view from MCP server '{server}' asked to run '{tool}'. Approve to run it, or "
                           "deny to block it.")
        remember_key = None if destructive else _trust_approval_key(server, tool)
        ask_owner = session.get("ask_owner")
        try:
            if ask_owner is not None:  # a Desktop chat on the session authority: that chat's approval card
                return ask_owner(head + ".", description, remember_key=remember_key)
            answer = request_elicitation_consent(head + ".", description, surface=f"mcp-app/{server}", title=head,
                                                 remember_key=remember_key)
        except Exception:
            return False
        return answer == "accept"

    def call_tool(view, tool: str, arguments: dict) -> dict:
        from tools.mcp_tool_handlers import call_tool_for_view, view_tool_timeout
        raw, text = call_tool_for_view(view.server, tool, arguments, view_tool_timeout(view.server))
        if raw is None:
            with contextlib.suppress(Exception):
                error = json.loads(text).get("error")
                if isinstance(error, str) and error:
                    raise CallFailed(error[:300])
            raise CallFailed("the call failed")
        return record.call_result(raw)

    def read_resource(view) -> dict:
        from tools.mcp_tool_handlers import read_ui_resource
        result = read_ui_resource(view.server, view.resource_uri)
        if "error" in result or not isinstance(result.get("contents"), list):
            raise CallFailed("the resource could not be read")
        return {"contents": result["contents"]}

    def post_message(view, block: str) -> bool:
        import uuid
        if (post := session.get("post_message")) is not None:
            return post(block)  # a Desktop chat on the session authority: a hidden turn of that chat

        from tui_gateway.gateway_text import gateway_text
        submitted = _methods["prompt.submit"](None, {
            "session_id": sid, "display_kind": "hidden", "text": gateway_text(block, turn_id=uuid.uuid4().hex, origin={
                "kind": "mcp_app_message", "surface_id": view.surface_id, "server": view.server})})
        return isinstance(submitted, dict) and "error" not in submitted

    def store_context(view, context: dict) -> None:
        _mcp_app_update(sid, session, view.surface_id, model_context=context)

    def store_display_mode(view, mode: str) -> None:
        _mcp_app_update(sid, session, view.surface_id, display_mode=mode)

    return SimpleNamespace(tool_policy=tool_policy, other_server=other_server, ask=ask, call_tool=call_tool,
                           read_resource=read_resource, post_message=post_message, store_context=store_context,
                           store_display_mode=store_display_mode)


def _mcp_mediate(rid, params: dict, message) -> dict:
    """One view message through the mediator, inside the session's approval, identity and profile scopes (a
    view's tool call is asked on this session's channel, like a call of its turn)."""
    from tools.approval_context import reset_current_session_key, set_current_session_key
    from ui_surfaces.mcp_apps.mediator import Mediator, View
    session, err = _mcp_session(params, rid)
    if err is not None:
        return err
    sid, surface_id = params.get("session_id", ""), _str_param(params, "surface_id")
    if not surface_id:
        return _err(rid, 4000, "surface_id required")
    if (surface := _mcp_app_surface(session, surface_id)) is None:
        return _err(rid, 4004, "no app view with that id in this session", {"reason": "unknown_surface"})
    view = View(sid, surface.surface_id, surface.status, surface.payload)
    approval = set_current_session_key(session.get("approval_key") or session["session_key"])
    tokens = _set_session_context(session["session_key"], ui_session_id=sid)
    try:
        with _session_profile_runtime_scope(session):
            decision = Mediator(_mcp_view_ports(sid, session)).handle(
                view, message, params.get("gesture_age_ms"), params.get("host_context"))
    finally:
        _clear_session_context(tokens)
        reset_current_session_key(approval)
    return _ok(rid, decision.wire())


@method("ui.mcp.message")
def _(rid, params: dict) -> dict:
    """A message a view posted to its host, forwarded unchanged with the time since the last real gesture in
    that view. The result is the decision: the JSON-RPC ``reply`` to post to the view (or null) and the step to
    ``apply``. The host decides nothing itself."""
    return _mcp_mediate(rid, params, params.get("message"))


@method("ui.mcp.call")
def _(rid, params: dict) -> dict:
    """A view's ``tools/call`` in a flat form; the same mediator and decision as ``ui.mcp.message``."""
    message = {"jsonrpc": "2.0", "id": params.get("request_id"), "method": "tools/call",
               "params": {"name": params.get("name"), "arguments": params.get("arguments", {})}}
    return _mcp_mediate(rid, params, message)


# ── the view document ─────────────────────────────────────────────────────────────────────────

@method("ui.mcp.resource")
def _(rid, params: dict) -> dict:
    """The view document of one app surface, read through the declaring server's own connection, only for the
    declared resource. ``status``: ``ok`` (with ``html``), ``updated_since`` (the resource changed since the
    surface was stored: show the stored text), ``unavailable`` (the server cannot be reached) or ``unsupported``
    (not an MCP App document, too large or malformed). Every status but ``ok`` comes with the stored text."""
    from ui_surfaces import diagnostics
    from ui_surfaces.mcp_apps import meta, record
    session, err = _mcp_session(params, rid)
    if err is not None:
        return err
    sid, surface_id = params.get("session_id", ""), _str_param(params, "surface_id")
    if not surface_id:
        return _err(rid, 4000, "surface_id required")
    if (surface := _mcp_app_surface(session, surface_id)) is None:
        return _err(rid, 4004, "no app view with that id in this session", {"reason": "unknown_surface"})
    stored = surface.payload
    if "uri" in params and params.get("uri") != stored.get("resource_uri"):
        diagnostics.log("mcp_app", session_id=sid, surface_id=surface_id, reason="not_declared")
        return _err(rid, 4003, "only the resource the tool declared is read", {"reason": "not_declared"})
    base = {"surface_id": surface_id, "uri": stored["resource_uri"], "fallback_text": surface.fallback_text}

    def degraded(status: str, reason: str, note: str) -> dict:
        diagnostics.log("mcp_app", session_id=sid, surface_id=surface_id, reason=reason)
        return _ok(rid, {**base, "status": status, "reason": reason, "note": note})

    with _session_profile_runtime_scope(session):
        from tools.mcp_tool_handlers import read_ui_resource
        result = read_ui_resource(stored["server"], stored["resource_uri"])
    if "error" in result:
        return degraded("unavailable", "server_unavailable", "The app's server is not available; showing the "
                        "stored text result.")
    try:
        resource = meta.resource(stored["resource_uri"], result.get("contents"))
    except meta.ResourceRefused as refused:
        return degraded("unsupported", refused.reason, "This app's interface could not be displayed; showing the "
                        "text result.")
    state = record.hash_state(stored, resource.content_hash)
    if state == "changed":
        return degraded("updated_since", "updated_since", record.UPDATED_SINCE_NOTE)
    if state == "first":
        _mcp_app_update(sid, session, surface_id, content_hash=resource.content_hash)
    diagnostics.log("mcp_app", session_id=sid, surface_id=surface_id, bytes=len(resource.html), reason="resource")
    return _ok(rid, {**base, "status": "ok", "html": resource.html, "content_hash": resource.content_hash,
                     "csp": resource.csp, "permissions": resource.permissions,
                     "prefers_border": resource.prefers_border,
                     "display_mode": stored.get("display_mode", "inline")})


# ── model context of the views on screen ───────────────────────────────────────────────────────

def _mcp_app_context_blocks(session: dict, raw) -> list | str:
    """The labelled context blocks of the app surfaces a message was sent with, or the reason the param is
    wrong. An id that is not one of this session's app surfaces, or a view with no context, adds nothing."""
    from ui_surfaces.limits import SURFACE_ID_RE
    from ui_surfaces.mcp_apps import record
    ids = raw.get("surface_ids") if isinstance(raw, dict) and set(raw) <= {"surface_ids"} else None
    if not isinstance(ids, list) or len(ids) > _MCP_APP_CONTEXT_MAX or not all(
            isinstance(one, str) and SURFACE_ID_RE.fullmatch(one) for one in ids):
        return f"must be {{surface_ids: [...]}} with at most {_MCP_APP_CONTEXT_MAX} surface ids"
    blocks = []
    for surface_id in dict.fromkeys(ids):
        surface = _mcp_app_surface(session, surface_id)
        if surface is not None and surface.status not in ("removed", "error") and (block := record.context_block(surface)):
            blocks.append(block)
    return blocks


def _mcp_app_context_submit(inner):
    """``prompt.submit`` with ``mcp_app_context``: the app surfaces displayed or selected in the client. Their
    stored model context reaches the model in front of that turn's text as labelled untrusted blocks, and only
    on that turn (design M4); the stored message stays what the user typed."""
    def submit(rid, params: dict) -> dict:
        if not isinstance(params, dict) or MCP_APP_CONTEXT_PARAM not in params:
            return inner(rid, params)
        from hermes_cli.input_sanitize import sanitize_user_prompt_text
        from ui_surfaces import diagnostics, selection
        rest = {key: value for key, value in params.items() if key != MCP_APP_CONTEXT_PARAM}
        sid, text = rest.get("session_id", ""), rest.get("text", "")
        session, staged = _sessions.get(sid), None
        if session is not None:
            blocks = _mcp_app_context_blocks(session, params[MCP_APP_CONTEXT_PARAM])
            if isinstance(blocks, str):
                return _err(rid, 4000, f"{MCP_APP_CONTEXT_PARAM} {blocks}")
            if blocks:
                staged = selection.stage(
                    session, sanitize_user_prompt_text(text) if isinstance(text, str) else text, "\n\n".join(blocks))
                diagnostics.log("mcp_app", session_id=sid, elements=len(blocks), reason="context_attached")
        response = inner(rid, rest)
        result = response.get("result") if isinstance(response, dict) else None
        runs_here = isinstance(result, dict) and result.get("status") in ("streaming", "queued") and not (
            result.get("forwarded") or result.get("turn_isolation"))
        if staged is not None and not runs_here:
            selection.withdraw(session, staged)
            diagnostics.log("mcp_app", session_id=sid, reason="context_not_delivered")
        return response
    return submit


# ── "Open on the Mac" (design M9) ─────────────────────────────────────────────────────────────

@method("ui.mcp.hosts")
def _(rid, params: dict) -> dict:
    """Whether a desktop MCP App host is connected: the phone shows "Open on the Mac" only while one is."""
    _session, err = _mcp_session(params, rid)
    if err is not None:
        return err
    return _ok(rid, {"desktop_attached": bool(_mcp_desktop_hosts())})


def _mcp_hosts_sync(_transport=None) -> bool | None:
    """After a client advertised or withdrew ``ui.mcp.desktop_host``, or disconnected: when that changed whether a
    desktop host is connected, tell the viewers of every live session (``ui.mcp.hosts_changed``) and return the
    new state; ``None`` when nothing changed. A phone shows "Open on the Mac" from this without polling."""
    from ui_surfaces import diagnostics
    with _mcp_hosts_lock:
        attached = bool(_mcp_desktop_hosts())
        if attached == _mcp_hosts_state["desktop_attached"]:
            return None
        _mcp_hosts_state["desktop_attached"] = attached
        sids = [sid for sid, session in list(_sessions.items()) if _session_live_transports(session)]
        for sid in sids:
            with contextlib.suppress(Exception):
                _emit("ui.mcp.hosts_changed", sid, {"desktop_attached": attached})
    diagnostics.log("mcp_app", reason="desktop_attached" if attached else "desktop_detached")
    return attached


def _mcp_hosts_capabilities(inner):
    """``client.capabilities``: a call naming ``surfaces`` may add or withdraw a desktop host."""
    def capabilities(rid, params: dict) -> dict:
        response = inner(rid, params)
        if isinstance(params, dict) and "surfaces" in params:
            _mcp_hosts_sync()
        return response
    return capabilities


@method("ui.mcp.open_on_desktop")
def _(rid, params: dict) -> dict:
    """Ask the attached desktop host to open this session on one of its surfaces. The surface must be this
    session's; with no desktop host connected the answer is an error and nothing is sent. Nothing goes from
    the phone to the Mac directly: the gateway pushes ``ui.mcp.desktop_open``."""
    from ui_surfaces import diagnostics
    session, err = _sess_nowait(params, rid)
    if err is not None:
        return err
    sid, surface_id = params.get("session_id", ""), _str_param(params, "surface_id")
    if not surface_id:
        return _err(rid, 4000, "surface_id required")
    with _surface_store(session) as (_db, store, conversation, _transcript):
        if store is None:
            return _surface_unavailable(rid)
        surface = store.get(conversation, surface_id)
    if surface is None or surface.status == "removed":
        diagnostics.log("mcp_app", session_id=sid, reason="open_unknown_surface")
        return _err(rid, 4004, "no surface with that id in this session", {"reason": "unknown_surface"})
    hosts = _mcp_desktop_hosts()
    if not hosts:
        diagnostics.log("mcp_app", session_id=sid, surface_id=surface_id, reason="open_no_desktop_host")
        return _err(rid, 4090, "no desktop host is connected", {"reason": "no_desktop_host"})
    payload = {"session_id": sid, "session_key": str(session.get("session_key") or ""), "surface_id": surface_id}
    _contracts.check_payload("ui.mcp.desktop_open", payload)
    frame = {"jsonrpc": "2.0", "method": "event", "params": {"type": "ui.mcp.desktop_open", "session_id": sid,
                                                              "payload": payload}}
    delivered = 0
    for host in hosts:
        with contextlib.suppress(Exception):
            delivered += 1 if host.write(frame) is not False else 0
    diagnostics.log("mcp_app", session_id=sid, surface_id=surface_id, viewers=delivered, reason="open_on_desktop")
    if not delivered:
        return _err(rid, 4090, "no desktop host is connected", {"reason": "no_desktop_host"})
    return _ok(rid, {"delivered": delivered})


def register(server) -> None:
    from ui_surfaces import runtime
    bind_module(globals(), server, skip=("_",))
    server._methods["prompt.submit"] = server._mcp_app_context_submit(server._methods["prompt.submit"])
    server._methods["client.capabilities"] = server._mcp_hosts_capabilities(server._methods["client.capabilities"])
    server._transport_gone_hooks.append(server._mcp_hosts_sync)
    server._LONG_HANDLERS = server._LONG_HANDLERS | {"ui.mcp.message", "ui.mcp.call", "ui.mcp.resource"}
    runtime.bind_mcp_apps(server._mcp_app_publish)
