"""UI surfaces for shared clients (docs/ui-surfaces.md): the per-connection ``surfaces`` advertisement,
the per-session ``ui_surfaces`` toolset, the ``ui_render`` tool's gateway half, ``ui.surface.get`` /
``ui.surface.list`` / ``ui.surface.action``, the four ``ui.surface.*`` events and the capability keys
``session.info`` advertises. The logic lives in the ``ui_surfaces`` package; this module resolves the
live session, its viewers and its database, and publishes."""

import contextlib
import threading

from .method_ctx import HandlerRegistry, bind_module

_registry = HandlerRegistry()
method = _registry.method

# Feature keys of this gateway, reported in ``session.info.capabilities`` beside the thread keys.
SURFACE_CAPABILITIES = ("ui.surfaces", "ui.a2ui", "ui.canvas")
SURFACE_TOOLSET = "ui_surfaces"
# One action at a time: a retried request id must find the first one's outcome, not race it.
_surface_action_lock = threading.Lock()


# ── negotiation ───────────────────────────────────────────────────────────────────────────────

def _client_capabilities_surfaces(transport, params: dict) -> dict:
    """``client.capabilities``: record what the calling connection draws when the call names ``surfaces``
    (an explicit ``null`` withdraws it; a call without the key changes nothing, like the other keys),
    and return the ``surfaces`` object of the result: what this gateway serves."""
    from ui_surfaces import capabilities, diagnostics, limits
    if "surfaces" in params:
        advert = capabilities.advertise(transport, params.get("surfaces"))
        a2ui = advert.renderers.get("a2ui") if advert is not None else None
        diagnostics.log(
            "negotiated", reason="supported" if advert is not None else "none",
            catalogs=len(a2ui.catalogs) if a2ui is not None else 0,
            max_payload_bytes=advert.max_payload_bytes if advert is not None else None)
    return {"schema": limits.SCHEMA, "max_payload_bytes": limits.MAX_PAYLOAD_BYTES}


def _surface_viewers(sid: str) -> list:
    """The client transports whose advertisement counts for *sid*: every live one attached to it, and the
    connection whose request is being served (a session is built for its caller before the record names it)."""
    viewers = _session_live_transports(_sessions.get(sid))
    if (caller := current_transport()) is not None and all(caller is not peer for peer in viewers):
        viewers.append(caller)
    return viewers


def _surface_toolset_offered(sid: str) -> bool:
    from ui_surfaces import capabilities
    return capabilities.any_advertised(_surface_viewers(sid))


def _fold_surface_toolset(offered: bool, enabled, disabled, toolset: str = SURFACE_TOOLSET) -> tuple:
    """``(enabled, disabled)`` with *toolset* present exactly when *offered*: added to a named
    selection, and struck from an unrestricted one (``enabled is None``) when not."""
    if offered:
        if enabled is not None and toolset not in enabled:
            enabled = [*enabled, toolset]
        return enabled, disabled
    if enabled is not None:
        return [name for name in enabled if name != toolset], disabled
    return enabled, disabled if toolset in (disabled or ()) else [*(disabled or ()), toolset]


def _surface_session_toolsets(sid: str, enabled, disabled) -> tuple:
    """Toolsets for the agent being built for *sid*. Decided once: the tool list is part of the cached
    prefix, so a viewer that attaches later changes nothing until the agent is rebuilt."""
    from ui_surfaces import diagnostics
    offered = _surface_toolset_offered(sid)
    diagnostics.log("toolset", session_id=sid, tools=offered, viewers=len(_surface_viewers(sid)))
    enabled, disabled = _fold_surface_toolset(offered, enabled, disabled)
    return _fold_surface_toolset(_canvas_toolset_offered(sid), enabled, disabled, CANVAS_TOOLSET)  # methods_canvas


def _carry_surface_toolset(agent, enabled, disabled) -> tuple:
    """A tool refresh keeps the build-time decision, whatever the viewers are now."""
    built = getattr(agent, "enabled_toolsets", None)
    for toolset in (SURFACE_TOOLSET, CANVAS_TOOLSET):
        offered = (toolset in built if built is not None
                   else toolset not in (getattr(agent, "disabled_toolsets", None) or ()))
        enabled, disabled = _fold_surface_toolset(offered, enabled, disabled, toolset)
    return enabled, disabled


# ── events ────────────────────────────────────────────────────────────────────────────────────

def _publish_surface_snapshot(sid: str, surface) -> None:
    _emit("ui.surface.snapshot", sid, {"surface": surface.envelope()})


def _publish_surface_patch(sid: str, surface, base_revision: int, messages: list, *, status: bool = False,
                           actions: bool = False) -> None:
    """Renderer messages that take a client from *base_revision* to the surface's revision."""
    payload = {"surface_id": surface.surface_id, "base_revision": base_revision, "revision": surface.revision,
               "messages": messages}
    if status:
        payload["status"] = surface.status
    if actions:
        payload["actions"] = list(surface.actions)
    _emit("ui.surface.patch", sid, payload)


def _publish_surface_status(sid: str, surface, reason: str = "") -> None:
    payload = {"surface_id": surface.surface_id, "revision": surface.revision, "status": surface.status}
    _emit("ui.surface.status", sid, {**payload, "reason": reason} if reason else payload)


def _publish_surface_removed(sid: str, surface) -> None:
    _emit("ui.surface.removed", sid, {"surface_id": surface.surface_id, "revision": surface.revision})


@contextlib.contextmanager
def _surface_store(session: dict):
    """``(db, store, conversation, transcript session id)`` for a live session, or four ``None`` when its
    database cannot be opened."""
    from ui_surfaces.store import SurfaceStore, conversation_id
    key = str(session.get("session_key") or "")
    with _session_db(session) as db:
        if db is None or not key:
            yield None, None, None, None
        else:
            yield db, SurfaceStore(db), conversation_id(db, key), db.get_compression_tip(key) or key


def _surface_set_status(sid: str, surface_id: str, status: str, reason: str = ""):
    """Change one surface's status, refresh its transcript row and tell the session's clients (``removed``
    goes out as ``ui.surface.removed``). Returns the surface, or ``None`` when *sid* has no such surface."""
    from ui_surfaces import diagnostics, service
    if (session := _sessions.get(sid)) is None:
        return None
    with _surface_store(session) as (db, store, conversation, transcript):
        if store is None or (before := store.get(conversation, surface_id)) is None:
            return None
        surface = store.set_status(conversation, surface_id, status)
        if surface.revision == before.revision:
            return surface
        surface = service.annotate_row(db, transcript, surface)
    if status == "removed":
        _publish_surface_removed(sid, surface)
    else:
        _publish_surface_status(sid, surface, reason)
    diagnostics.log("status", session_id=sid, surface_id=surface.surface_id, name=surface.name,
                    renderer=surface.renderer, revision=surface.revision, reason=status)
    return surface


# ── the ui_render tool's gateway half ─────────────────────────────────────────────────────────

def _surface_tool_session() -> tuple[str, dict | None]:
    """The live session a tool call belongs to: the turn's ``HERMES_UI_SESSION_ID``, else the live record
    of its stored session."""
    from gateway.session_context import get_session_env
    sid = get_session_env("HERMES_UI_SESSION_ID", "")
    if (session := _sessions.get(sid)) is not None:
        return sid, session
    key = get_session_env("HERMES_SESSION_KEY", "")
    with _sessions_lock:
        return next(((live, record) for live, record in _sessions.items()
                     if key and record.get("session_key") == key), ("", None))


def _surface_tool_render(args: dict, tool_call_id: str | None):
    """``ui_render`` for the session whose turn is calling: render, store, send the snapshot."""
    from ui_surfaces import a2ui, capabilities, service
    sid, session = _surface_tool_session()
    if session is None:
        raise service.RenderRefused("no_session", ["This chat cannot show surfaces. Answer in text."])
    support = capabilities.viewer_support(_session_live_transports(session), a2ui.RENDERER, a2ui.VERSION)
    with _surface_store(session) as (db, _store, _conversation, transcript):
        if db is None:
            raise service.RenderRefused("storage_unavailable", [
                "The surface could not be stored. Answer in text."])
        rendered = service.render(db, transcript, args, support, tool_call_id=tool_call_id, session_id=sid)
    _publish_surface_snapshot(sid, rendered.surface)
    return rendered


def _surface_tool_completed(sid: str, name, _preview, _kw) -> None:
    """``tool.completed`` fires after the tool-result row is flushed: annotate the surface's row now, so
    REST history shows it as a surface without waiting for a read."""
    from ui_surfaces import service
    if name not in ("ui_render", "canvas_edit") or (session := _sessions.get(sid)) is None:
        return
    with contextlib.suppress(Exception), _surface_store(session) as (db, _store, _conversation, transcript):
        if db is not None:
            service.annotate_pending(db, transcript)


# ── reads ─────────────────────────────────────────────────────────────────────────────────────

def _surface_unavailable(rid) -> dict:
    return _err(rid, 5031, "surface storage is unavailable")


@method("ui.surface.get")
def _(rid, params: dict) -> dict:
    """One surface of this session, whole. Any id that is not this session's answers like a missing one."""
    from ui_surfaces import actions, diagnostics, service
    session, err = _sess_nowait(params, rid)
    if err is not None:
        return err
    if not (surface_id := _str_param(params, "surface_id")):
        return _err(rid, 4000, "surface_id required")
    sid = params.get("session_id", "")
    with _surface_store(session) as (db, store, conversation, transcript):
        if store is None:
            return _surface_unavailable(rid)
        if (surface := store.get(conversation, surface_id)) is None:
            diagnostics.log("read", session_id=sid, reason="unknown_surface")
            refusal = actions.ActionRefused("unknown_surface")
            return _err(rid, refusal.code, refusal.message, refusal.data)
        surface = service.annotate_row(db, transcript, surface)
        envelope = _canvas_envelope(sid, session, db, surface)  # methods_canvas: a canvas also carries facts
    diagnostics.log("read", session_id=sid, surface_id=surface.surface_id, name=surface.name,
                    renderer=surface.renderer, revision=surface.revision, reason="get")
    return _ok(rid, {"surface": envelope})


@method("ui.surface.list")
def _(rid, params: dict) -> dict:
    """This session's surfaces without payloads, oldest first."""
    from ui_surfaces import service
    session, err = _sess_nowait(params, rid)
    if err is not None:
        return err
    with _surface_store(session) as (db, store, conversation, transcript):
        if store is None:
            return _surface_unavailable(rid)
        service.annotate_pending(db, transcript)
        surfaces = store.list_for(conversation)
    return _ok(rid, {"surfaces": [surface.envelope(with_payload=False) for surface in surfaces], "open_asks": []})


# ── actions ───────────────────────────────────────────────────────────────────────────────────

def _surface_action_params(params: dict):
    """``(surface_id, revision, action, request_id, context)`` or the name of the first bad param."""
    surface_id, action = _str_param(params, "surface_id"), _str_param(params, "action")
    request_id, revision, context = _str_param(params, "request_id"), params.get("revision"), params.get("context", {})
    for name, ok in (("surface_id", bool(surface_id)), ("action", bool(action)),
                     ("request_id", bool(request_id) and len(request_id) <= 128),
                     ("revision", isinstance(revision, int) and not isinstance(revision, bool)),
                     ("context", isinstance(context, dict))):
        if not ok:
            return name
    return surface_id, revision, action, request_id, context


@method("ui.surface.action")
def _(rid, params: dict) -> dict:
    """A surface's action, as a hidden user turn. It never runs a tool: the agent reads a labelled block
    and decides, under the same approval rules as a typed message."""
    from ui_surfaces import actions, diagnostics
    session, err = _sess_nowait(params, rid)
    if err is not None:
        return err
    if isinstance(checked := _surface_action_params(params), str):
        return _err(rid, 4000, f"{checked} is missing or has the wrong type")
    surface_id, revision, action, request_id, context = checked
    sid = params.get("session_id", "")

    def outcome(reason: str, surface=None):
        # Only an action the surface defines is named: any other string is the client's own text.
        diagnostics.log("action", session_id=sid, surface_id=surface.surface_id if surface else None,
                        name=surface.name if surface else None, revision=surface.revision if surface else None,
                        action=action if surface is not None and action in surface.actions else None,
                        request_id=request_id, reason=reason)

    with _surface_action_lock:
        with _surface_store(session) as (_db, store, conversation, _transcript):
            if store is None:
                return _surface_unavailable(rid)
            if (earlier := store.find_action(conversation, request_id)) is not None:
                outcome("repeat", store.get(conversation, earlier["surface_id"]))
                return _ok(rid, earlier["result"])
            stored = store.get(conversation, surface_id)
            try:
                surface = actions.check_action(stored, revision=revision, action=action, context=context)
            except actions.ActionRefused as refusal:
                outcome(refusal.reason, stored)
                return _err(rid, refusal.code, refusal.message, refusal.data)
        submitted = _methods["prompt.submit"](rid, {
            "session_id": sid, "text": actions.follow_up_text(surface, action, context), "display_kind": "hidden"})
        if not isinstance(submitted, dict) or "error" in submitted:
            refusal = actions.ActionRefused("busy")
            outcome("busy", surface)
            return _err(rid, refusal.code, refusal.message, refusal.data)
        result = {"kind": "follow_up", "revision": surface.revision}
        with _surface_store(session) as (_db, store, conversation, _transcript):
            if store is not None:
                result = store.record_action(conversation, request_id, surface_id, action, result)
    outcome("follow_up", surface)
    return _ok(rid, result)


def register(server) -> None:
    from ui_surfaces import runtime
    bind_module(globals(), server, skip=("_",))
    runtime.bind_gateway(server._surface_tool_render)
    # ``tool.completed`` is the one progress event sent after a tool-result row is durable.
    earlier = server._PROGRESS_HANDLERS.get("tool.completed")

    def completed(sid, name, preview, kw):
        if earlier is not None:
            earlier[0](sid, name, preview, kw)
        server._surface_tool_completed(sid, name, preview, kw)
    server._PROGRESS_HANDLERS["tool.completed"] = (completed, None)
