"""UI surfaces for shared clients (docs/ui-surfaces.md): the per-connection ``surfaces`` advertisement,
the per-session ``ui_surfaces`` toolset, the gateway half of the ``ui_render`` and ``ui_ask`` tools,
``ui.surface.get`` / ``ui.surface.list`` / ``ui.surface.action``, the ``ui.surface.*`` events (with the streamed
parts of a card still being written, openspec surface-streaming) and the capability keys ``session.info``
advertises. The logic lives in the ``ui_surfaces`` package; this module resolves the
live session, its viewers and its database, and publishes."""

import contextlib
import threading

from .method_ctx import HandlerRegistry, bind_module

_registry = HandlerRegistry()
method = _registry.method

# Feature keys of this gateway, reported in ``session.info.capabilities`` beside the thread keys.
SURFACE_CAPABILITIES = ("ui.surfaces", "ui.a2ui", "ui.ask", "ui.canvas", "ui.canvas.create", "ui.canvas.actions",
                        "ui.canvas.selection", "ui.canvas.patch_meta", "ui.mock", "ui.mock.comment_frame",
                        "ui.vega_lite", "ui.mcp_apps")
SURFACE_TOOLSET = "ui_surfaces"
# Session-record key: ``(tool, tool_call_id)`` of surface calls refused for a local model whose tool-result
# row is not marked text-only yet (it is stored after the call returns).
_TEXT_ONLY_PENDING = "_surface_text_only_pending"
# Session-record key: tool call id -> the ``ui_surfaces.streaming.SurfaceStream`` of a ``ui_render`` / ``ui_ask``
# call still being written (``None`` for a call that is not streamed).
_SURFACE_STREAMS = "_surface_streams"
# Session-record key: a rung 1 card was drawn from an MCP result this turn, so the next MCP ``tool.completed``
# annotates its row (``_surface_mcp_card``).
_MCP_CARD_PENDING = "_surface_mcp_card_pending"
# Follow-ups being submitted right now, by (conversation, request id): a retry that arrives meanwhile waits
# for the first one's outcome instead of racing it, without any lock being held across the submit.
_surface_inflight: dict = {}


def _surface_lock(conversation: str):
    """One action at a time per conversation: its checks and its record see one state. A form's end (timeout,
    stop) takes the same lock, so an answer and a timeout cannot both win. Re-entrant: closing a form nobody
    waits on happens both inside an action and on a read. Never held across ``prompt.submit``."""
    from ui_surfaces.locks import conversation_lock
    return conversation_lock("action", conversation)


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
    """``(enabled, disabled)`` with *toolset* present exactly when *offered*. Offered, it is added to the
    selection; an unrestricted one (``None``, which never spans a viewer-negotiated toolset) is first
    spelled out (``toolsets.spelled_unrestricted``, as the onboarding fold-in does), so the agent keeps
    exactly its other tools. Not offered, it is struck from a named selection, and named in *disabled*
    (subtracted last) for an unrestricted one."""
    if offered:
        if enabled is None:
            from toolsets import spelled_unrestricted
            enabled = spelled_unrestricted()
        return (enabled if toolset in enabled else [*enabled, toolset]), disabled
    if enabled is not None:
        return [name for name in enabled if name != toolset], disabled
    return enabled, disabled if toolset in (disabled or ()) else [*(disabled or ()), toolset]


def _surface_session_toolsets(sid: str, enabled, disabled, runtime: dict | None = None) -> tuple:
    """Toolsets for the agent being built for *sid*. Decided once: the tool list is part of the cached
    prefix, so a viewer that attaches later changes nothing until the agent is rebuilt. An agent built
    for a model that runs on the owner's network (*runtime*, the resolved provider) gets neither
    toolset, whatever the viewers advertised (``agent/inference_locality.py``)."""
    from agent.inference_locality import runtime_is_local
    from ui_surfaces import diagnostics
    local = runtime_is_local(runtime)
    offered = not local and _surface_toolset_offered(sid)
    diagnostics.log("toolset", session_id=sid, tools=offered, viewers=len(_surface_viewers(sid)),
                    reason="local_model" if local else None)
    enabled, disabled = _fold_surface_toolset(offered, enabled, disabled)
    canvas = not local and _canvas_toolset_offered(sid)  # methods_canvas
    enabled, disabled = _fold_surface_toolset(canvas, enabled, disabled, CANVAS_TOOLSET)
    mocks = not local and _mock_toolset_offered(sid)  # methods_mock
    return _fold_surface_toolset(mocks, enabled, disabled, MOCK_TOOLSET)


def _surface_vega_lite_offered(sid: str, runtime: dict | None = None) -> bool:
    """Whether the agent being built for *sid* may draw Vega-Lite views with ``ui_render`` (C3-D9a): a viewer
    draws renderer ``vega_lite`` at its version, and the model is not local. Decided with the toolsets, kept on
    the agent as ``_surface_vega_lite``; it selects the prompt's Vega-Lite section."""
    from agent.inference_locality import runtime_is_local
    from ui_surfaces import capabilities, vega_lite
    return not runtime_is_local(runtime) and capabilities.viewer_support(
        _surface_viewers(sid), vega_lite.RENDERER, vega_lite.VERSION).can_draw


def _carry_surface_toolset(agent, enabled, disabled) -> tuple:
    """A tool refresh keeps the build-time decision, whatever the viewers are now."""
    built = getattr(agent, "enabled_toolsets", None)
    for toolset in (SURFACE_TOOLSET, CANVAS_TOOLSET, MOCK_TOOLSET):
        offered = built is not None and toolset in built  # an agent built with it names it
        enabled, disabled = _fold_surface_toolset(offered, enabled, disabled, toolset)
    return enabled, disabled


def _without_surface_toolsets(enabled, disabled) -> tuple:
    """Toolsets for an agent that has no viewer of its own (a background side agent copies its parent's
    selection): neither surface toolset, whatever the parent had."""
    for toolset in (SURFACE_TOOLSET, CANVAS_TOOLSET, MOCK_TOOLSET):
        enabled, disabled = _fold_surface_toolset(False, enabled, disabled, toolset)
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
    if reason:
        payload["reason"] = reason
    if surface.status == "answered" and isinstance(surface.payload.get("answer"), dict):
        payload["answer"] = surface.payload["answer"]
    _emit("ui.surface.status", sid, payload)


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


def _surface_set_status(sid: str, surface_id: str, status: str, reason: str = "", *, session: dict | None = None,
                        payload: dict | None = None, expected: str | None = None):
    """Change one surface's status (and, with *payload*, what it stores), refresh its transcript row and
    tell the session's clients (``removed`` goes out as ``ui.surface.removed``). Returns the surface, or
    ``None`` when *sid* has no such surface. *session* is the record to use when *sid* may already be
    closed: a form is closed after its session is."""
    from ui_surfaces import diagnostics, service
    if (session := session or _sessions.get(sid)) is None:
        return None
    with _surface_store(session) as (db, store, conversation, transcript):
        if store is None or (before := store.get(conversation, surface_id)) is None:
            return None
        surface = store.set_status(conversation, surface_id, status, payload=payload, expected=expected)
        if surface.revision == before.revision:
            return surface
        surface = service.annotate_row(db, transcript, surface)
    if status == "removed":
        _publish_surface_removed(sid, surface)
    else:
        _publish_surface_status(sid, surface, reason)
    diagnostics.log("status", session_id=sid, surface_id=surface.surface_id, name=surface.name,
                    renderer=surface.renderer, revision=surface.revision, reason=reason or status)
    return surface


# ── local models answer in text ───────────────────────────────────────────────────────────────

def _surface_refuse_local_turn(sid: str, session: dict, tool: str, tool_call_id: str | None, *,
                               worker_target=None) -> None:
    """Refuse a surface tool call from a turn a local model serves: the provider the session's agent is on
    now, so a fallback or a model switch after the build counts. The call's tool-result row is marked
    text-only once it is stored (``_surface_tool_completed``). A delegated worker's call (*worker_target*)
    is judged by the worker's own agent, which the subagent registry holds: the session's agent is the chat's."""
    from agent.inference_locality import agent_is_local
    from ui_surfaces import canvas_service, service
    if worker_target is None:
        agent = session.get("agent")
    else:
        from tools.delegate_tool_registry import _active_subagents, _active_subagents_lock
        with _active_subagents_lock:
            agent = (_active_subagents.get(worker_target[2]) or {}).get("agent")
    if not agent_is_local(agent):
        return
    if tool_call_id and worker_target is None:  # a worker's rows are in its own transcript, not the chat's
        session.setdefault(_TEXT_ONLY_PENDING, set()).add((tool, tool_call_id))
    if tool == "canvas_edit":
        canvas_service.refuse_local_turn(True, session_id=sid)
    service.refuse_local_turn(True, session_id=sid)


def _surface_mark_text_only(db, transcript: str, session: dict) -> None:
    """Merge ``text_only: true`` into the stored tool-result row of each refused call (docs §6)."""
    from ui_surfaces import service
    pending = session.get(_TEXT_ONLY_PENDING)
    for tool, call_id in list(pending or ()):
        rows = db.tool_result_row_ids(transcript, call_id, (tool,))
        for row_id in rows:
            db.merge_message_display_metadata(transcript, row_id, {service.TEXT_ONLY_KEY: True})
        if rows:
            pending.discard((tool, call_id))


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


def _surface_tool_render(args: dict, tool_call_id: str | None, *, worker_target=None, worker_media: str | None = None,
                         worker_file: str | None = None):
    """``ui_render`` for the session whose turn is calling: render, store, send the snapshot."""
    from ui_surfaces import service
    sid, session = worker_target[:2] if worker_target is not None else _surface_tool_session()
    if session is None:
        raise service.RenderRefused("no_session", ["This chat cannot show surfaces. Answer in text."])
    if worker_target is not None:
        _surface_refuse_local_turn(sid, session, "ui_render", tool_call_id, worker_target=worker_target)
        return _surface_render_stored(sid, session, args, tool_call_id, None, worker_target=worker_target,
                                      worker_media=worker_media, worker_file=worker_file)
    with _surface_stream_call(sid, session, "ui_render", tool_call_id, args) as stream:
        _surface_refuse_local_turn(sid, session, "ui_render", tool_call_id)
        return _surface_render_stored(sid, session, args, tool_call_id, stream)


def _surface_render_stored(sid: str, session: dict, args: dict, tool_call_id: str | None, stream, *,
                           worker_target=None, worker_media: str | None = None, worker_file: str | None = None):
    """Render, store and send the snapshot; *stream* (the call's streamed parts, or ``None``) is committed by it.
    The viewers are asked about the renderer the call writes: ``a2ui``, or ``vega_lite`` (C3-D9a)."""
    from ui_surfaces import asks, capabilities, service
    support = capabilities.viewer_support(_session_live_transports(session), *service.renderer_for(args))
    with _surface_store(session) as (db, store, conversation, transcript):
        if worker_target is not None and (_sessions.get(sid) is not session or conversation != worker_target[3]):
            raise service.RenderRefused("worker_scope", ["The worker's originating conversation changed."])
        if db is None:
            raise service.RenderRefused("storage_unavailable", [
                "The surface could not be stored. Answer in text."])
        name = args.get("name") if isinstance(args.get("name"), str) else ""
        if (existing := store.find_by_name(conversation, name.strip())) is not None and asks.find(
                conversation, existing.surface_id) is not None:
            raise service.RenderRefused("ask_pending", [
                f"{existing.name} is a form still waiting for the user's answer. It cannot be redrawn until "
                "it is answered or its ui_ask call ends."])
        rendered = service.render(db, transcript, args, support, tool_call_id=tool_call_id, session_id=sid,
                                  worker=worker_target is not None, worker_file=worker_file,
                                  reserved_id=stream.surface_id if stream is not None else None)
        if worker_target is not None:
            from dataclasses import replace
            rendered = replace(rendered, surface=service.anchor_worker_surface(
                db, str(transcript), rendered.surface, worker_target[2], media=worker_media))
    _surface_stream_commit(sid, session, stream, rendered.surface)
    _publish_surface_snapshot(sid, rendered.surface)
    return rendered


# ── rung 1: native cards from MCP results (openspec mcp-apps-host) ────────────────────────────

def _surface_mcp_card(candidates: list, tool_call_id: str | None):
    """Draw the first rung 1 card of an MCP result that passes the viewers' catalog in the session whose turn
    is calling; ``None`` (rung 3, the text alone) without a live session, a capable viewer or storage, or on a
    turn a local model serves: a local turn draws nothing, whoever wrote the card (docs/ui-surfaces.md §1)."""
    from agent.inference_locality import agent_is_local
    from ui_surfaces import a2ui, capabilities, diagnostics, mcp_results
    sid, session = _surface_tool_session()
    if session is None:
        return None
    if agent_is_local(session.get("agent")):
        diagnostics.log("mcp_card", session_id=sid, reason="local_model")
        return None
    support = capabilities.viewer_support(_session_live_transports(session), a2ui.RENDERER, a2ui.VERSION)
    if not support.can_draw:
        diagnostics.log("mcp_card", session_id=sid, reason="no_capable_viewer")
        return None
    with _surface_store(session) as (db, _store, _conversation, transcript):
        if db is None:
            return None
        surface = mcp_results.publish(db, transcript, candidates, support, tool_call_id=tool_call_id, session_id=sid)
    if surface is None:
        return None
    if tool_call_id:
        session[_MCP_CARD_PENDING] = True
    _publish_surface_snapshot(sid, surface)
    return surface


# ── streamed parts (openspec surface-streaming) ───────────────────────────────────────────────

def _surface_stream_route_ok(agent) -> bool:
    """Whether *agent*'s provider path hands a call's arguments over while they are written: a listener is
    attached, streaming is on, the route is not ACP (no argument deltas), and a provider that runs as a
    local process (``process://``) says its client streams them (``streams_tool_arguments``)."""
    if agent is None or getattr(agent, "tool_args_listener", None) is None or getattr(agent, "_disable_streaming", False):
        return False
    if str(getattr(agent, "api_mode", "") or "") == "antigravity_acp":
        return False
    if str(getattr(agent, "base_url", "") or "").startswith("process://"):
        return getattr(getattr(agent, "client", None), "streams_tool_arguments", False) is True
    return True


def _surface_stream_capabilities(agent) -> tuple:
    """``ui.surface.stream`` for ``session.info.capabilities`` when the session agent's provider path streams."""
    from ui_surfaces.capabilities import STREAM_CAPABILITY
    return (STREAM_CAPABILITY,) if _surface_stream_route_ok(agent) else ()


def _surface_stream_viewers(session: dict) -> list:
    from ui_surfaces import a2ui, capabilities
    return [peer for peer in _session_live_transports(session)
            if capabilities.takes_stream(peer, a2ui.RENDERER, a2ui.VERSION)]


def _surface_attach_stream_listener(sid: str, agent, enabled_toolsets) -> None:
    """Hear the argument fragments of *agent*'s calls when it was built with the surface tools."""
    import types
    if agent is None:
        return
    offered = SURFACE_TOOLSET in (enabled_toolsets or ())
    with contextlib.suppress(Exception):
        agent.tool_args_listener = types.SimpleNamespace(
            begin=lambda: _surface_stream_drop(sid, "retried"),
            fragment=lambda call_id, tool, text: _surface_stream_fragment(sid, call_id, tool, text)) if offered else None


def _surface_stream_send(event: str, sid: str, session: dict, payload: dict) -> None:
    """Send a stream event to the viewers that advertised ``ui.surface.stream``, and to no other. It skips
    the replay ring and carries no ``seq``: a reconnect discards provisional parts anyway."""
    from agent.notification_presentation import event_presentation_muted
    if event_presentation_muted(event, sid) or not (viewers := _surface_stream_viewers(session)):
        return
    frame = _event_frame(event, sid, payload)
    for peer in viewers:
        with contextlib.suppress(Exception):  # one wedged peer must not stall the rest
            peer.write(frame)


def _surface_stream_target(session: dict, name: str):
    """``(surface_id, pending revision, catalog)`` for a streamed call named *name*, or ``None`` when the call
    cannot draw (the snapshot path then explains why, at completion)."""
    from ui_surfaces import a2ui, asks, capabilities
    from ui_surfaces.envelope import new_surface_id
    from ui_surfaces.limits import NAME_RE
    support = capabilities.viewer_support(_session_live_transports(session), a2ui.RENDERER, a2ui.VERSION)
    if not NAME_RE.fullmatch(name) or not support.can_draw or (catalog := a2ui.choose_catalog(support.catalogs)) is None:
        return None
    with _surface_store(session) as (_db, store, conversation, _transcript):
        if store is None:
            return None
        existing = store.find_by_name(conversation, name)
    if existing is None:
        return new_surface_id(), 1, catalog
    if existing.renderer != a2ui.RENDERER or asks.find(conversation, existing.surface_id) is not None:
        return None
    return existing.surface_id, existing.revision + 1, catalog


def _surface_stream_fragment(sid: str, call_id: str, tool: str, text: str) -> None:
    """A fragment of a call's arguments (``agent.tool_arg_stream``), on the provider stream's thread."""
    from agent.inference_locality import agent_is_local
    from ui_surfaces import diagnostics, streaming
    if tool not in streaming.STREAM_TOOLS or (session := _sessions.get(sid)) is None:
        return
    streams = session.setdefault(_SURFACE_STREAMS, {})
    if call_id not in streams:
        agent = session.get("agent")
        if not _surface_stream_route_ok(agent) or agent_is_local(agent) or not _surface_stream_viewers(session):
            streams[call_id] = None  # not streamed: the snapshot comes at completion
            return
        streams[call_id] = streaming.SurfaceStream(tool, call_id, lambda name: _surface_stream_target(session, name))
    if (stream := streams.get(call_id)) is None:
        return
    with stream.lock:
        if stream.settled:
            return
        first = not stream.sent
        for part in stream.feed(text):
            _surface_stream_send("ui.surface.stream", sid, session, part)
            if first:
                first = False
                diagnostics.log("stream", session_id=sid, surface_id=stream.surface_id, name=stream.name,
                                revision=stream.revision, reason="streaming")


def _surface_stream_take(session: dict | None, tool: str, call_id: str | None, name):
    """The stream of the call that is now running, by its id, or else the open one of the same tool and name
    (a call can run under another id than it streamed with). Taken out of the session's record."""
    streams = (session or {}).get(_SURFACE_STREAMS)
    if not streams:
        return None
    if call_id in streams:
        return streams.pop(call_id)
    name = name.strip() if isinstance(name, str) else None
    key = next((key for key, stream in list(streams.items()) if stream is not None and stream.tool == tool
                and stream.name == name and not stream.settled), None)
    return streams.pop(key, None) if key is not None else None


def _surface_stream_abort(sid: str, session: dict, stream, reason: str) -> None:
    """Withdraw *stream*'s parts (``ui.surface.stream_abort``) unless it already ended; viewers fall back to the
    last committed revision, or nothing."""
    from ui_surfaces import diagnostics
    if stream is None:
        return
    with stream.lock:
        if stream.settled:
            return
        stream.settled = True
        if not stream.sent:
            return
        _surface_stream_send("ui.surface.stream_abort", sid, session, {
            "surface_id": stream.surface_id, "revision": stream.revision, "reason": reason})
    diagnostics.log("stream", session_id=sid, surface_id=stream.surface_id, name=stream.name,
                    revision=stream.revision, reason=f"abort_{reason}")


def _surface_stream_commit(sid: str, session: dict, stream, surface) -> None:
    """The call stored *surface*: its snapshot, sent next, commits the stream's pending revision. A stream
    whose parts named another surface id or revision is withdrawn first."""
    from ui_surfaces import diagnostics
    if stream is None:
        return
    if stream.sent and (stream.surface_id, stream.revision) != (surface.surface_id, surface.revision):
        _surface_stream_abort(sid, session, stream, "superseded")
        return
    with stream.lock:
        stream.settled = True
    if stream.sent:
        diagnostics.log("stream", session_id=sid, surface_id=surface.surface_id, name=surface.name,
                        revision=surface.revision, reason="committed")


def _surface_stream_drop(sid: str, reason: str, session: dict | None = None) -> None:
    """Withdraw every stream of *sid* whose call never ran: on a new model response (*reason* ``retried``: the
    earlier one was dropped or retried) and at the end of a turn (``stopped``)."""
    if (session := session or _sessions.get(sid)) is None:
        return
    for stream in list((session.pop(_SURFACE_STREAMS, None) or {}).values()):
        _surface_stream_abort(sid, session, stream, reason)


def _surface_stream_end_turn(sid: str, session: dict) -> None:
    with contextlib.suppress(Exception):
        _surface_stream_drop(sid, "stopped", session)


@contextlib.contextmanager
def _surface_stream_call(sid: str, session: dict, tool: str, tool_call_id: str | None, args: dict):
    """Around a ``ui_render`` / ``ui_ask`` call: yields its stream (or ``None``); a refusal or error withdraws
    the streamed parts, and so does a call that ends without committing them."""
    from ui_surfaces import service
    stream = _surface_stream_take(session, tool, tool_call_id, args.get("name"))
    try:
        yield stream
    except service.RenderRefused:
        _surface_stream_abort(sid, session, stream, "invalid")
        raise
    except BaseException:
        _surface_stream_abort(sid, session, stream, "error")
        raise
    finally:
        _surface_stream_abort(sid, session, stream, "not_drawn")


# ── the ui_ask tool's gateway half ────────────────────────────────────────────────────────────

def _surface_ask_stopped(sid: str, session: dict) -> bool:
    """Whether the turn a form is holding was stopped, or its session closed. The interrupt bit of the
    calling (tool) thread is the one the agent loop sets for every tool when a turn is interrupted; the
    session checks cover a close, which may not interrupt the agent first."""
    from tools.interrupt import is_interrupted
    return bool(is_interrupted() or _sessions.get(sid) is not session or session.get("_closing")
                or session.get("_finalized"))


def _surface_tool_ask(args: dict, tool_call_id: str | None) -> dict:
    """``ui_ask`` for the session whose turn is calling: draw the form as ``waiting`` and hold the call
    until the form is answered, the timeout passes, or the turn or session ends. Returns the outcome
    ``{"answered", "reason"?, "action"?, "context"?, "surface"?, "seconds"?}``."""
    from ui_surfaces import service
    sid, session = _surface_tool_session()
    if session is None:
        raise service.RenderRefused("no_session", ["This chat cannot show forms. Ask in plain text."])
    with _surface_stream_call(sid, session, "ui_ask", tool_call_id, args) as stream:
        return _surface_ask_held(sid, session, args, tool_call_id, stream)


def _surface_ask_held(sid: str, session: dict, args: dict, tool_call_id: str | None, stream) -> dict:
    """The body of ``ui_ask``: *stream* (its streamed parts, or ``None``) is committed by the form's snapshot."""
    from tools.approval_human_wait import activity_heartbeat, human_wait_window
    from tools.human_input_hooks import human_input_request
    from ui_surfaces import a2ui, asks, capabilities, diagnostics, service
    _surface_refuse_local_turn(sid, session, "ui_ask", tool_call_id)
    if (seconds := asks.timeout_seconds(args.get("timeout_seconds"))) is None:
        raise service.RenderRefused("invalid_timeout", [
            f"timeout_seconds must be a positive number of seconds, at most {asks.MAX_TIMEOUT_SECONDS}."])
    support = capabilities.viewer_support(_session_live_transports(session), a2ui.RENDERER, a2ui.VERSION)
    if not support.can_draw:
        diagnostics.log("ask", session_id=sid, reason="no_viewer", viewers=support.viewers)
        return {"answered": False, "reason": "no_viewer"}
    with _surface_store(session) as (db, _store, conversation, transcript):
        if db is None:
            raise service.RenderRefused("storage_unavailable", ["The form could not be stored. Ask in plain text."])
        try:
            ask = asks.begin(conversation, sid)
        except asks.AskPending:
            diagnostics.log("ask", session_id=sid, reason="ask_pending")
            raise service.RenderRefused("ask_pending", [
                "Another form is still waiting for the user's answer in this chat. Only one ui_ask can wait at "
                "a time: wait for that call to end."]) from None
        try:
            rendered = service.render(db, transcript, args, support, tool_call_id=tool_call_id, session_id=sid,
                                      status="waiting", reserved_id=stream.surface_id if stream is not None else None)
        except BaseException:
            asks.settle(ask, "interrupted")
            raise
        surface = rendered.surface
        ask.surface_id = surface.surface_id
    ended = {"state": "interrupted"}  # what an exception anywhere below counts as

    def close() -> None:
        # An answer settles the ask inside ``ui.surface.action``, under this lock: whoever is first wins, and
        # the loser sees the winner's outcome. Settling twice is harmless, so every way out calls this.
        with _surface_lock(ask.conversation):
            if asks.settle(ask, "timeout" if ended["state"] == "timeout" else "interrupted"):
                _surface_set_status(sid, surface.surface_id, "error", ask.outcome, session=session,
                                    expected="waiting")
    try:
        # From here the conversation's one ask slot is taken and a form is stored as waiting. Whatever
        # fails (the publish, the log line, the wait itself) must release both.
        _surface_stream_commit(sid, session, stream, surface)
        _publish_surface_snapshot(sid, surface)
        diagnostics.log("ask", session_id=sid, surface_id=surface.surface_id, name=surface.name,
                        revision=surface.revision, reason="waiting")
        with human_input_request("ui_ask", prompt=surface.title) as human, human_wait_window():
            try:
                ended["state"] = asks.wait(ask, seconds, stopped=lambda: _surface_ask_stopped(sid, session),
                                           tick=activity_heartbeat("waiting for the user's answer"))
            finally:
                close()
                human.outcome = str(ask.outcome)
    finally:
        close()
    diagnostics.log("ask", session_id=sid, surface_id=surface.surface_id, name=surface.name, reason=ask.outcome)
    out = {"answered": ask.outcome == "answered", "surface": surface, "seconds": seconds}
    return {**out, **ask.answer} if ask.outcome == "answered" else {**out, "reason": ask.outcome}


def _surface_close_orphan_ask(sid: str, session: dict, surface):
    """A ``waiting`` surface with no call parked on it (the gateway that asked has stopped) can never be
    answered: mark it ``error`` / ``interrupted``. Returns the surface as it now is."""
    from ui_surfaces import asks
    if surface.status != "waiting" or asks.find(surface.conversation_id, surface.surface_id) is not None:
        return surface
    with _surface_lock(surface.conversation_id):  # a form whose wait just ended is closed by its own call, under this lock
        # *surface* was read before the lock was taken: an answer may have landed since (and taken its ask
        # away with it). Read again, and let the store change the status only if it is still ``waiting``.
        with _surface_store(session) as (_db, store, conversation, _transcript):
            current = store.get(conversation, surface.surface_id) if store is not None else None
        if current is None or current.status != "waiting" or asks.find(
                current.conversation_id, current.surface_id) is not None:
            return current or surface
        return _surface_set_status(sid, surface.surface_id, "error", "interrupted", session=session,
                                   expected="waiting") or current


def _surface_answer(sid: str, session: dict, surface, action: str, context: dict, request_id: str):
    """An action on a waiting form: the answer its ``ui_ask`` call is parked on. Stores the surface as
    ``answered`` with what was submitted, remembers the request id, wakes the call. Returns the result
    of ``ui.surface.action``, or ``None`` when no call is parked (the caller refuses the action). The
    caller holds the action lock."""
    from ui_surfaces import asks
    from ui_surfaces.envelope import utc_now
    if (ask := asks.find(surface.conversation_id, surface.surface_id)) is None:
        return None
    answer = {"action": action, "context": context}
    stored = _surface_set_status(sid, surface.surface_id, "answered", session=session, payload={
        **surface.payload, "answer": {**answer, "answered_at": utc_now()}})
    if stored is None or stored.status != "answered":
        return None
    asks.settle(ask, "answered", answer)
    result = {"kind": "answer", "revision": stored.revision}
    with _surface_store(session) as (_db, store, conversation, _transcript):
        if store is not None:
            result = store.record_action(conversation, request_id, surface.surface_id, action, result)
    if ask.session_id != sid:  # the form's own session hears it too when the answer came in on another
        _publish_surface_status(ask.session_id, stored)
    return result


def _surface_tool_completed(sid: str, name, _preview, _kw) -> None:
    """``tool.completed`` fires after the tool-result row is flushed: annotate the surface's row now, so
    REST history shows it as a surface without waiting for a read, and mark a refused local call's row."""
    from ui_surfaces import service
    if (session := _sessions.get(sid)) is None:
        return
    if name not in service.SURFACE_TOOLS and not (str(name or "").startswith("mcp__")
                                                  and session.pop(_MCP_CARD_PENDING, None)):
        return
    with contextlib.suppress(Exception), _surface_store(session) as (db, _store, _conversation, transcript):
        if db is not None:
            service.annotate_pending(db, transcript)
            _surface_mark_text_only(db, transcript, session)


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
        surface = service.annotate_row(db, transcript, _surface_close_orphan_ask(sid, session, surface))
        envelope = _canvas_envelope(sid, session, db, surface)  # methods_canvas: a canvas also carries facts
    diagnostics.log("read", session_id=sid, surface_id=surface.surface_id, name=surface.name,
                    renderer=surface.renderer, revision=surface.revision, reason="get")
    return _ok(rid, {"surface": envelope})


@method("ui.surface.list")
def _(rid, params: dict) -> dict:
    """This session's surfaces without payloads, oldest first, and the forms a ``ui_ask`` call is waiting
    on (``open_asks``), so a client that reconnects shows them again."""
    from ui_surfaces import service
    session, err = _sess_nowait(params, rid)
    if err is not None:
        return err
    sid = params.get("session_id", "")
    with _surface_store(session) as (db, store, conversation, transcript):
        if store is None:
            return _surface_unavailable(rid)
        service.annotate_pending(db, transcript)
        with contextlib.suppress(Exception):
            _canvas_purge_deleted(session, store)  # methods_canvas: files of canvases whose session was deleted
        surfaces = [_surface_close_orphan_ask(sid, session, surface)
                    for surface in store.list_for(conversation, with_payload=False)]
    return _ok(rid, {"surfaces": [surface.envelope(with_payload=False) for surface in surfaces],
                     "open_asks": [surface.surface_id for surface in surfaces if surface.status == "waiting"]})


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
    """A surface's action: the answer to its waiting ``ui_ask``, or else a hidden user turn. It never runs
    a tool: the agent reads the answer as a tool result, or a labelled block as input, and decides, under
    the same approval rules as a typed message."""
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

    with _surface_store(session) as (_db, store, conversation, _transcript):
        if store is None:
            return _surface_unavailable(rid)
    key, lock = (conversation, request_id), _surface_lock(conversation)
    with lock:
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
        if surface.status == "waiting":
            if (result := _surface_answer(sid, session, surface, action, context, request_id)) is not None:
                outcome("answer", surface)
                return _ok(rid, result)
            closed = _surface_close_orphan_ask(sid, session, surface)
            refusal = actions.ActionRefused("not_actionable", status=closed.status)
            outcome(refusal.reason, closed)
            return _err(rid, refusal.code, refusal.message, refusal.data)
        extra = ()
        if surface.renderer == "canvas":  # ask_about / start_thread on one element: still only a request
            try:
                element = actions.canvas_element(surface, context)
            except ValueError as wrong:
                return _err(rid, 4000, str(wrong))
            except actions.ActionRefused as refusal:
                outcome(refusal.reason, surface)
                return _err(rid, refusal.code, refusal.message, refusal.data)
            extra = actions.canvas_action_lines(action, element, _canvas_card_fact(sid, session, surface, element))
        if (first := _surface_inflight.get(key)) is None:
            _surface_inflight[key] = done = threading.Event()
    if first is not None:  # the same request id is being submitted right now: answer with its outcome
        first.wait(60)
        return _methods["ui.surface.action"](rid, params) if first.is_set() else _err(
            rid, actions.REFUSAL_CODES["busy"], "the first request with this id is still being submitted",
            {"reason": "busy"})
    try:  # the submit runs with no lock held: it may wait on the turn it interrupts
        result = _surface_follow_up(rid, sid, session, surface, action, request_id,
                                    actions.follow_up_text(surface, action, context, extra))
    finally:
        with lock:
            _surface_inflight.pop(key, None)
        done.set()
    outcome("follow_up" if result is not None else "busy", surface)
    if result is None:
        refusal = actions.ActionRefused("busy")
        return _err(rid, refusal.code, refusal.message, refusal.data)
    return _ok(rid, result)


def _surface_follow_up(rid, sid: str, session: dict, surface, action: str, request_id: str, block: str):
    """Submit a follow-up's block as a hidden turn and remember the outcome under its request id. Returns the
    ``ui.surface.action`` result, or ``None`` when the session refused the prompt (nothing is recorded)."""
    import uuid

    from tui_gateway.gateway_text import gateway_text
    from tui_gateway.stream_segments import SESSION_KEY
    # The block is data from a surface: as a gateway text nothing on the submit path acts on its content,
    # and it names its turn, so the client can match the reply exactly.
    turn_id = uuid.uuid4().hex
    submitted = _methods["prompt.submit"](rid, {
        "session_id": sid, "display_kind": "hidden", "text": gateway_text(block, turn_id=turn_id, origin={
            "kind": "surface_action", "surface_id": surface.surface_id, "request_id": request_id,
            "action": action})})
    if not isinstance(submitted, dict) or "error" in submitted:
        return None
    accepted = submitted.get("result") if isinstance(submitted.get("result"), dict) else {}
    status = accepted.get("status")
    if status in ("steered", "redirected"):  # folded into the running turn: the reply is that turn's
        turn_id = getattr(session.get(SESSION_KEY), "turn_id", None)
    elif status not in ("streaming", "queued") or accepted.get("forwarded"):
        turn_id = None  # another process runs it and names the turn itself
    result = {"kind": "follow_up", "revision": surface.revision, "turn_id": turn_id, "queued": status == "queued"}
    with _surface_lock(surface.conversation_id), _surface_store(session) as (_db, store, conversation, _transcript):
        if store is not None:
            result = store.record_action(conversation, request_id, surface.surface_id, action, result)
    return result


# ── a canvas selection sent with a message ────────────────────────────────────────────────────

def _surface_selection_block(sid: str, session: dict, chosen) -> str:
    """The model-only block for a ``surface_context``, or ``""`` when its canvas is not this session's
    (missing, another session's, removed, not a canvas): a message is never refused for that."""
    from ui_surfaces import canvas_service, diagnostics, mock_service, selection
    with _surface_store(session) as (_db, store, conversation, _transcript):
        surface = store.get(conversation, chosen.surface_id) if store is not None else None
    on_mock = mock_service.is_mock(surface)
    if not (on_mock if chosen.comments else canvas_service.is_canvas(surface) or on_mock):
        diagnostics.log("selection", session_id=sid, reason="unknown_surface" if store is not None else "no_storage")
        return ""
    diagnostics.log("selection", session_id=sid, surface_id=surface.surface_id, name=surface.name,
                    revision=surface.revision, elements=len(chosen.element_ids) + len(chosen.comments),
                    reason="attached")
    return selection.mock_note(surface, chosen) if on_mock else selection.note(surface, chosen)


def _surface_record_comments(session: dict, chosen) -> None:
    """The comments of a delivered message are open on their mock from now on (MS7)."""
    from ui_surfaces import mock_comments
    with _surface_store(session) as (_db, store, conversation, _transcript):
        if store is not None:
            mock_comments.record(store, conversation, chosen.surface_id, list(chosen.comments))


def _surface_context_submit(inner):
    """``prompt.submit`` with ``surface_context``: check it, hold its block for the turn that runs this
    prompt, and hand the rest to the ordinary handler. The block reaches the model in front of that turn's
    text (``_surface_context_note``) and is never shown: the stored message stays what the user typed."""
    def submit(rid, params: dict) -> dict:
        if not isinstance(params, dict) or params.get("surface_context") is None:
            return inner(rid, params)
        from hermes_cli.input_sanitize import sanitize_user_prompt_text
        from ui_surfaces import diagnostics, selection
        try:
            chosen = selection.parse(params["surface_context"])
        except ValueError as wrong:
            return _err(rid, 4000, f"surface_context {wrong}")
        rest = {key: value for key, value in params.items() if key != "surface_context"}
        sid, text = rest.get("session_id", ""), rest.get("text", "")
        session, staged = _sessions.get(sid), None
        if session is not None and (block := _surface_selection_block(sid, session, chosen)):
            # Staged before the handler runs: an idle session's turn may start before it returns.
            staged = selection.stage(
                session, sanitize_user_prompt_text(text) if isinstance(text, str) else text, block)
        response = inner(rid, rest)
        result = response.get("result") if isinstance(response, dict) else None
        runs_here = isinstance(result, dict) and result.get("status") in ("streaming", "queued") and not (
            result.get("forwarded") or result.get("turn_isolation"))
        if staged is not None and not runs_here:
            # Refused, steered into the running turn, or run by another process: no turn here will carry it.
            selection.withdraw(session, staged)
            diagnostics.log("selection", session_id=sid, surface_id=chosen.surface_id, reason="not_delivered")
        elif staged is not None and chosen.comments:
            _surface_record_comments(session, chosen)
        return response
    return submit


def _surface_context_note(session: dict, text) -> str:
    """The selection block staged for the prompt this turn runs (``prompt_turn._prepare_turn_input``), and
    any host notes waiting for the next turn (an owner's waiver, ``methods_mock``)."""
    from ui_surfaces import selection
    return "\n\n".join(part for part in (selection.take(session, text), *_mock_host_notes(session)) if part)


def register(server) -> None:
    from ui_surfaces import runtime
    bind_module(globals(), server, skip=("_",))
    server._methods["prompt.submit"] = server._surface_context_submit(server._methods["prompt.submit"])
    runtime.bind_gateway(server._surface_tool_render)
    runtime.bind_asker(server._surface_tool_ask)
    runtime.bind_mcp_cards(server._surface_mcp_card)
    # ``tool.completed`` is the one progress event sent after a tool-result row is durable.
    earlier = server._PROGRESS_HANDLERS.get("tool.completed")

    def completed(sid, name, preview, kw):
        if earlier is not None:
            earlier[0](sid, name, preview, kw)
        server._surface_tool_completed(sid, name, preview, kw)
    server._PROGRESS_HANDLERS["tool.completed"] = (completed, None)
