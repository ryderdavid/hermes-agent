"""Canvas surfaces for shared clients (docs/ui-surfaces.md, part "Canvas"): the ``ui_canvas`` toolset
decision, ``canvas_edit``'s gateway half, ``ui.canvas.apply`` (the same operation path), image storage
(``ui.canvas.image.put`` / ``get``), facts for live cards (in ``ui.surface.get``, and pushed as
``ui.canvas.facts`` while a client watches: ``ui.canvas.watch`` / ``unwatch``), and the ``ui.canvas.hint``
event. The logic lives in ``ui_surfaces/canvas*.py``; this module resolves the live session, its viewers,
its database and its home, reads what only the gateway knows (threads, sessions), and publishes.

Nothing here starts, stops, steers or changes a thread, a session, an issue or a file: cards are read."""

import contextlib
import threading

from .method_ctx import HandlerRegistry, bind_module

_registry = HandlerRegistry()
method = _registry.method

CANVAS_CAPABILITY = "ui.canvas"
CANVAS_TOOLSET = "ui_canvas"
# How often facts are read again for a canvas a client has open. Nothing runs when none is open.
CANVAS_REFRESH_SECONDS = 15.0
# Thread lifecycle events that move a thread card at once (the periodic refresh covers the rest).
_CANVAS_THREAD_EVENTS = ("subagent.spawn_requested", "subagent.start", "subagent.complete")
_CANVAS_MAX_THREAD_RESULTS = 500
_canvas_lock = threading.Lock()
_canvas_wake = threading.Event()
_canvas_watchers: dict = {}        # (id(transport), session id, surface id) -> transport
_canvas_sent: dict = {}            # (session id, surface id) -> the facts last given to its watchers
_canvas_thread_results: dict = {}  # (stored session key, subagent id) -> the reading of a finished thread
_canvas_state: dict = {"ticker": None, "book": None}


# ── the toolset ───────────────────────────────────────────────────────────────────────────────

def _canvas_toolset_offered(sid: str) -> bool:
    """Whether a viewer of *sid* draws renderer ``canvas``: only then does its agent get ``canvas_edit``."""
    from ui_surfaces import canvas, capabilities
    return capabilities.viewer_support(_surface_viewers(sid), canvas.RENDERER, canvas.VERSION).can_draw


# ── facts ─────────────────────────────────────────────────────────────────────────────────────

def _canvas_book():
    from ui_surfaces.canvas_facts import FactBook
    with _canvas_lock:
        if _canvas_state["book"] is None:
            _canvas_state["book"] = FactBook()
        return _canvas_state["book"]


def _canvas_stored_thread(db, key: str, subagent_id: str):
    """A finished thread's outcome from the conversation's stored completion reports."""
    import json
    from ui_surfaces.canvas_facts import reading
    tip = db.get_compression_tip(key) or key
    lineage = list(db.get_compression_lineage(tip) or [tip])
    rows = db._read_all(
        f"SELECT display_metadata FROM messages WHERE session_id IN ({', '.join('?' * len(lineage))}) "
        "AND display_kind = 'async_delegation_complete' ORDER BY id DESC LIMIT 200", tuple(lineage))
    for row in rows:
        with contextlib.suppress(ValueError, TypeError, AttributeError):
            for thread in json.loads(row[0] or "{}").get("threads") or []:
                if thread.get("subagent_id") == subagent_id:
                    status = str(thread.get("status") or "")
                    return reading("done" if status == "completed" else "failed", title=thread.get("goal"),
                                   detail=f"{status}, {int(thread.get('tool_count') or 0)} tool calls")
    return None


def _canvas_read_thread(sid: str, session: dict, db, subagent_id: str):
    """A coordinator thread of this conversation: finished (seen ending, or reported in the transcript),
    waiting on a question, or running."""
    from ui_surfaces.canvas_facts import reading
    key = str(session.get("session_key") or "")
    with _canvas_lock:
        finished = _canvas_thread_results.get((key, subagent_id))
    if finished is not None:
        return dict(finished)
    book = _canvas_book()
    if book.failed_recently(("thread-miss", key, subagent_id)):
        return None  # an id nobody knows: the stored reports are not searched again on every pass
    for record in _visible_subagent_records(sid, session.get("transport"), session):
        if record.get("subagent_id") != subagent_id:
            continue
        question = record.get("pending_question")
        if isinstance(question, dict):
            return reading("waiting", title=record.get("goal"), detail=question.get("text") or "Waiting for an answer")
        tool = record.get("last_tool")
        return reading("running", title=record.get("goal"),
                       detail=f"Last tool: {tool}" if tool else f"{int(record.get('tool_count') or 0)} tool calls")
    stored = _canvas_stored_thread(db, key, subagent_id) if key else None
    if stored is None:
        book.note_failure(("thread-miss", key, subagent_id))
    return stored


def _canvas_read_session(db, session_id: str):
    """A stored conversation of this profile: running when a live session of it is mid-turn, closed once
    it has ended, else open."""
    from ui_surfaces.canvas_facts import reading
    if (row := db.get_session_list_row(session_id)) is None:
        return None
    tip = db.get_compression_tip(session_id) or session_id
    lineage = {session_id, tip, *(db.get_compression_lineage(tip) or ())}
    with _sessions_lock:
        running = any(record.get("running") and record.get("session_key") in lineage for record in _sessions.values())
    newest = db.get_session_list_row(tip) or row
    status = "running" if running else "closed" if newest.get("ended_at") is not None else "open"
    return reading(status, title=newest.get("title") or row.get("title") or session_id,
                   detail=f"{int(newest.get('message_count') or 0)} messages")


def _canvas_facts(sid: str, session: dict, db, surface, only: tuple = (), budget: list | None = None) -> dict:
    """Facts for every card of a canvas. With *only*, cards of other ref kinds keep the facts last sent
    (a thread event does not go and ask Beads). *budget* is the ``bd`` processes this pass may still
    start (one pass of the timer shares it among every watched canvas)."""
    from ui_surfaces import canvas_facts, canvas_service
    document = canvas_service.document_of(surface)
    refs = canvas_facts.card_refs(document)
    if not refs:
        return {}
    cwd, book = str(session.get("cwd") or "") or None, _canvas_book()
    budget = budget if budget is not None else [canvas_facts.MAX_BEAD_PROCESSES_PER_PASS]
    readers = {"thread": lambda ref: _canvas_read_thread(sid, session, db, ref),
               "session": lambda ref: _canvas_read_session(db, ref),
               "artifact": lambda ref: canvas_facts.read_artifact(ref, cwd),
               "bead": lambda ref: canvas_facts.read_bead(ref, cwd, book, budget=budget)}
    with _canvas_lock:
        held = dict(_canvas_sent.get((sid, surface.surface_id), {}))
    skipped = {element: held[element] for element, (kind, _ref) in refs.items()
               if only and kind not in only and element in held}
    if skipped:
        document = {"elements": [e for e in document["elements"] if e["id"] not in skipped]}
    with _session_home_scope(session):
        facts = canvas_facts.resolve(document, readers, book, surface.conversation_id)
    return {element: skipped.get(element) or facts[element] for element in refs if element in skipped or element in facts}


def _canvas_envelope(sid: str, session: dict, db, surface) -> dict:
    """A surface's wire envelope; a canvas's payload also carries ``facts``, read now and never stored."""
    if surface.renderer == "mock":
        from ui_surfaces.store import SurfaceStore
        return _mock_envelope(session, SurfaceStore(db), surface.conversation_id, surface)  # methods_mock
    envelope = surface.envelope()
    if surface.renderer == "canvas":
        envelope["payload"] = {**surface.payload, "facts": _canvas_facts(sid, session, db, surface)}
    return envelope


def _canvas_card_fact(sid: str, session: dict, surface, element: dict) -> dict | None:
    """What one card points at, read now (``None`` for any other element): a canvas action tells the agent."""
    if element.get("kind") != "card":
        return None
    from dataclasses import replace
    only = replace(surface, payload={"document": {"elements": [element]}})  # ask nothing about the other cards
    with _surface_store(session) as (db, _store, _conversation, _transcript):
        return _canvas_facts(sid, session, db, only).get(element.get("id")) if db is not None else None


def _canvas_push_facts(sid: str, surface_id: str, only: tuple = (), budget: list | None = None) -> dict:
    """Read a watched canvas's facts again and send its clients the entries that changed."""
    from ui_surfaces import canvas_facts, canvas_service, diagnostics
    if (session := _sessions.get(sid)) is None:
        return {}
    with _surface_store(session) as (db, store, conversation, _transcript):
        if store is None or not canvas_service.is_canvas(surface := store.get(conversation, surface_id)):
            return {}
        facts = _canvas_facts(sid, session, db, surface, only, budget)
    with _canvas_lock:
        delta = canvas_facts.changed(_canvas_sent.get((sid, surface_id), {}), facts)
        _canvas_sent[(sid, surface_id)] = facts
    if delta:
        _emit("ui.canvas.facts", sid, {"surface_id": surface_id, "facts": delta})
        diagnostics.log("canvas_facts", session_id=sid, surface_id=surface_id, cards=len(delta), reason="changed")
    return delta


def _canvas_watched(sid: str | None = None) -> list:
    """``(session id, surface id)`` of every canvas a live client has open, after dropping the watchers
    whose connection or session is gone."""
    with _canvas_lock:
        for key, transport in list(_canvas_watchers.items()):
            if all(transport is not peer for peer in _session_live_transports(_sessions.get(key[1]))):
                del _canvas_watchers[key]
        open_now = {key[1:] for key in _canvas_watchers}
        for stale in [key for key in _canvas_sent if key not in open_now]:
            del _canvas_sent[stale]
    return sorted(pair for pair in open_now if sid is None or pair[0] == sid)


def _canvas_refresh(sid: str | None = None, only: tuple = ()) -> int:
    """One refresh of every watched canvas (of *sid*); returns how many were read. The pass shares one
    budget of ``bd`` processes, and starts with a different canvas each time, so one session's cards
    cannot keep the others' from being read."""
    from ui_surfaces import canvas_facts
    watched = _canvas_watched(sid)
    if watched:
        turn = _canvas_state["pass"] = int(_canvas_state.get("pass") or 0) + 1
        watched = watched[turn % len(watched):] + watched[:turn % len(watched)]
    budget = [canvas_facts.MAX_BEAD_PROCESSES_PER_PASS]
    for session_id, surface_id in watched:
        with contextlib.suppress(Exception):
            _canvas_push_facts(session_id, surface_id, only, budget)
    return len(watched)


def _canvas_ticker() -> None:
    """Refresh on a timer while any canvas is open; the thread ends with the last watcher. Whatever goes
    wrong, the slot is given back when the thread ends, so the next watch starts a new one."""
    me = threading.current_thread()
    try:
        while True:
            _canvas_wake.wait(CANVAS_REFRESH_SECONDS)
            _canvas_wake.clear()
            with contextlib.suppress(Exception):
                _canvas_watched()
            with _canvas_lock:
                if not _canvas_watchers:
                    return
            with contextlib.suppress(Exception):
                _canvas_refresh()
    finally:
        with _canvas_lock:
            if _canvas_state["ticker"] is me:
                _canvas_state["ticker"] = None


def _canvas_ensure_ticker() -> None:
    with _canvas_lock:
        ticker = _canvas_state["ticker"]
        if (ticker is None or not ticker.is_alive()) and _canvas_watchers:
            # Started clean, not under the watching request's context: one timer serves the canvases of
            # every session and profile, and each read binds its own session's home.
            _canvas_state["ticker"] = threading.Thread(  # health: allow HX012 -- must not inherit one caller's profile scope
                target=_canvas_ticker, name="canvas-facts", daemon=True)
            _canvas_state["ticker"].start()


def _canvas_on_subagent(sid: str, event_type: str, kw: dict) -> None:
    """A thread started or ended: remember an ending (the live roster forgets it), and move the thread
    cards of this session's open canvases now."""
    from ui_surfaces.canvas_facts import reading
    subagent_id, session = str(kw.get("subagent_id") or ""), _sessions.get(sid)
    if event_type not in _CANVAS_THREAD_EVENTS or session is None:
        return
    key = (str(session.get("session_key") or ""), subagent_id)
    if subagent_id and event_type != "subagent.spawn_requested":
        with _canvas_lock:
            _canvas_thread_results.pop(key, None)
            if event_type == "subagent.complete":
                status = str(kw.get("status") or "completed")
                _canvas_thread_results[key] = reading(
                    "done" if status == "completed" else "failed", title=kw.get("goal"),
                    detail=kw.get("summary") or status)
                while len(_canvas_thread_results) > _CANVAS_MAX_THREAD_RESULTS:
                    _canvas_thread_results.pop(next(iter(_canvas_thread_results)))
    _canvas_refresh(sid, ("thread",))


# ── images ────────────────────────────────────────────────────────────────────────────────────

def _canvas_image_store(session: dict, conversation: str, surface_id: str):
    """The image store of one canvas, under the home of the session's profile."""
    from hermes_constants import get_hermes_home
    from ui_surfaces.canvas_images import ImageStore, image_directory
    with _session_home_scope(session):
        return ImageStore(image_directory(get_hermes_home(), conversation, surface_id))


def _canvas_purge_deleted(session: dict, store) -> int:
    """Remove the image files of canvases whose session was deleted (the surface rows went with the
    session, in the database; files cannot). Returns how many canvases were cleaned up."""
    from hermes_constants import get_hermes_home
    from ui_surfaces import canvas_images, diagnostics
    if not (gone := store.deleted()):
        return 0
    with _session_home_scope(session):
        home = get_hermes_home()
    for surface_id, conversation in gone:
        canvas_images.remove_directory(home, conversation, surface_id)
    store.forget_deleted([surface_id for surface_id, _conversation in gone])
    diagnostics.log("canvas_image", session_id=None, cards=len(gone), reason="session_deleted")
    return len(gone)


def _canvas_placed_images(surface) -> list:
    from ui_surfaces import canvas_service
    if surface is None:
        return []
    return [e.get("image_id") for e in canvas_service.document_of(surface)["elements"] if e.get("kind") == "image"]


def _canvas_attach_paths(session: dict, store, conversation: str, surface_id: str, ops, stored_now: list,
                         *, worker_id: str | None = None):
    """The agent's image helper: a ``create`` that carries ``image_path`` (a local file inside the allowed
    roots) has that file stored and its ``image_id`` filled in. Ids stored here are added to *stored_now*
    so a refused batch can take them back."""
    from tools.image_source import SourceTooLarge
    from ui_surfaces import canvas, canvas_paths
    from ui_surfaces.limits import CANVAS_MAX_IMAGE_BYTES
    if not isinstance(ops, list) or not any(isinstance(op, dict) and "image_path" in op for op in ops):
        return ops
    images, cwd = _canvas_image_store(session, conversation, surface_id), str(session.get("cwd") or "") or None
    if worker_id is not None:
        from tools.terminal_tool import get_session_cwd
        cwd = get_session_cwd(worker_id)
    placed, out = _canvas_placed_images(store.get(conversation, surface_id)), []
    for index, op in enumerate(ops):
        if not isinstance(op, dict) or "image_path" not in op:
            out.append(op)
            continue
        element = op.get("element")
        if op.get("op") != "create" or not isinstance(element, dict) or element.get("kind") != "image":
            raise canvas.CanvasRefused("invalid_op", "image_path belongs on a create of an image element", index=index)
        try:
            with _session_home_scope(session):
                data = canvas_paths.read_image_file(op["image_path"], cwd, CANVAS_MAX_IMAGE_BYTES)
        except SourceTooLarge:
            raise canvas.limit_exceeded("image bytes") from None
        except OSError:
            data = None
        if data is None:
            raise canvas.CanvasRefused(
                "invalid_op", "image_path is not a readable file inside the working directory or the media cache",
                index=index)
        image_id, _kind, fresh = images.put(data, placed)
        if fresh:
            stored_now.append(image_id)
        placed.append(image_id)
        out.append({"op": "create", "element": {**element, "image_id": image_id}})
    return out


# ── the one edit path, and what it publishes ──────────────────────────────────────────────────

def _canvas_apply(sid: str, session: dict, ops, *, agent: bool = False, worker_target=None, **edit):
    """Apply one batch for the agent or the app, then tell every client of the session (the originator
    too): a new canvas as ``ui.surface.snapshot``, an edit as ``ui.surface.patch`` with ``ops`` (and the
    ``updated_at``, and the title and fallback text when the edit changed them), hints as ``ui.canvas.hint``. Returns ``(edit, envelope of the canvas now)``; ``None`` when storage is unavailable."""
    from ui_surfaces import canvas_service
    stored_now, target = [], {}
    with _surface_store(session) as (db, store, conversation, transcript):
        if worker_target is not None and (_sessions.get(sid) is not session or conversation != worker_target[3]):
            raise canvas_service.EditRefused("worker_scope", "The worker's originating conversation changed.")
        if db is None:
            return None

        def images(surface_id: str):
            return _canvas_image_store(session, conversation, surface_id)

        try:
            applied = canvas_service.apply(
                db, transcript, ops, session_id=sid, **edit,
                image_exists=lambda surface_id, image_id: images(surface_id).exists(image_id),
                prepare=(lambda surface_id, batch: _canvas_attach_paths(
                    session, store, conversation, target.setdefault("id", surface_id), batch, stored_now,
                    worker_id=worker_target[2] if worker_target is not None else None))
                if agent else None)
        except Exception:
            for image_id in stored_now:  # a refused batch leaves no image behind
                with contextlib.suppress(Exception):
                    images(target["id"]).delete(image_id)
            raise
        if worker_target is not None and applied.created:
            from dataclasses import replace
            from ui_surfaces.service import anchor_worker_surface
            applied = replace(applied, surface=anchor_worker_surface(db, transcript, applied.surface, worker_target[2]))
        # Facts are read where someone will look at them: a new canvas (its snapshot), and a read by the
        # agent. An edit, a move or a hint reads nothing: a watched canvas gets its facts from the timer.
        wants_facts = applied.created or (agent and not applied.ops)
        envelope = (_canvas_envelope(sid, session, db, applied.surface) if wants_facts
                    else {**applied.surface.envelope(), "payload": {**applied.surface.payload, "facts": {}}})
    surface = applied.surface
    if applied.created:
        _emit("ui.surface.snapshot", sid, {"surface": envelope})
    elif applied.ops and not applied.repeat:
        _emit("ui.surface.patch", sid, {
            "surface_id": surface.surface_id, "base_revision": applied.base_revision, "revision": surface.revision,
            "ops": applied.ops, "updated_at": surface.updated_at,
            **({"title": surface.title} if applied.retitled else {}),
            **({"fallback_text": surface.fallback_text} if applied.refallback else {})})
    if applied.hints:
        _emit("ui.canvas.hint", sid, {"surface_id": surface.surface_id, **applied.hints})
    if applied.ops and not applied.repeat and _canvas_watchers:
        _canvas_wake.set()  # a watched canvas is read again by the timer thread, now, not on this request
    return applied, envelope


def _canvas_tool_edit(args: dict, tool_call_id: str | None, *, worker_target=None):
    """``canvas_edit`` for the session whose turn is calling. Returns ``(edit, envelope, viewer can draw)``."""
    from ui_surfaces import canvas, canvas_service, capabilities
    sid, session = worker_target[:2] if worker_target is not None else _surface_tool_session()
    if session is None:
        raise canvas_service.EditRefused("no_session", "This chat cannot show a canvas. Answer in text.")
    if worker_target is None:
        _surface_refuse_local_turn(sid, session, "canvas_edit", tool_call_id)  # methods_surfaces
    done = _canvas_apply(sid, session, args.get("ops"), agent=True, name=args.get("surface"),
                         worker_target=worker_target,
                         base_revision=args.get("base_revision"), title=args.get("title"),
                         fallback_text=args.get("fallback_text"), tool_call_id=tool_call_id)
    if done is None:
        raise canvas_service.EditRefused("storage_unavailable", "The canvas could not be stored. Answer in text.")
    support = capabilities.viewer_support(_session_live_transports(session), canvas.RENDERER, canvas.VERSION)
    return done[0], done[1], support.can_draw


def _canvas_refusal(rid, refused) -> dict:
    return _err(rid, refused.code, refused.message, refused.data)


def _canvas_of_session(rid, params: dict):
    """``(session, surface id, None)`` for a canvas RPC, or an error response in the last slot."""
    session, err = _sess_nowait(params, rid)
    if err is not None:
        return None, "", err
    if not (surface_id := _str_param(params, "surface_id")):
        return None, "", _err(rid, 4000, "surface_id required")
    return session, surface_id, None


@method("ui.canvas.apply")
def _(rid, params: dict) -> dict:
    """The app's edits: the same operations, the same path and the same refusals as the agent's tool."""
    from ui_surfaces import canvas
    session, surface_id, err = _canvas_of_session(rid, params)
    if err is not None:
        return err
    request_id, base_revision, ops = _str_param(params, "request_id"), params.get("base_revision"), params.get("ops")
    for name, ok in (("request_id", bool(request_id) and len(request_id) <= 128),
                     ("base_revision", isinstance(base_revision, int) and not isinstance(base_revision, bool)),
                     ("ops", isinstance(ops, list))):
        if not ok:
            return _err(rid, 4000, f"{name} is missing or has the wrong type")
    try:
        done = _canvas_apply(params.get("session_id", ""), session, ops, surface_id=surface_id,
                             base_revision=base_revision, request_id=request_id)
    except canvas.CanvasRefused as refused:
        return _canvas_refusal(rid, refused)
    return _surface_unavailable(rid) if done is None else _ok(rid, {"revision": done[0].revision})


@method("ui.canvas.create")
def _(rid, params: dict) -> dict:
    """The app creates an empty canvas. Nothing is sent to the model: its transcript row is display-only,
    and the agent learns of the canvas when it reads or lists canvases with ``canvas_edit``."""
    from ui_surfaces import canvas, canvas_service
    from ui_surfaces.limits import MAX_TITLE_CHARS
    session, err = _sess_nowait(params, rid)
    if err is not None:
        return err
    title, request_id, name = _str_param(params, "title"), _str_param(params, "request_id"), params.get("name")
    for field, ok in (("title", bool(title) and len(title) <= MAX_TITLE_CHARS),
                      ("request_id", bool(request_id) and len(request_id) <= 128),
                      ("name", name is None or isinstance(name, str))):
        if not ok:
            return _err(rid, 4000, f"{field} is missing or has the wrong type")
    sid = params.get("session_id", "")
    if _ensure_session_db_row(session) is False:
        return _surface_unavailable(rid)
    with _surface_store(session) as (db, _store, _conversation, transcript):
        if db is None:
            return _surface_unavailable(rid)
        try:
            made = canvas_service.create_empty(db, transcript, title=title, name=name, request_id=request_id,
                                               session_id=sid)
        except canvas.CanvasRefused as refused:
            return _canvas_refusal(rid, refused)
        envelope = _canvas_envelope(sid, session, db, made.surface)
    if made.created:
        _emit("ui.surface.snapshot", sid, {"surface": envelope})
    return _ok(rid, {"surface": envelope})


@contextlib.contextmanager
def _canvas_images_of(rid, params: dict):
    """``(image store, placed image ids, None)`` for an image RPC on a canvas of this session; any id
    that is not one answers ``unknown_surface``, like another session's."""
    from ui_surfaces import canvas, canvas_service
    session, surface_id, err = _canvas_of_session(rid, params)
    if err is not None:
        yield None, [], err
        return
    with _surface_store(session) as (_db, store, conversation, _transcript):
        if store is None:
            yield None, [], _surface_unavailable(rid)
        elif not canvas_service.is_canvas(surface := store.get(conversation, surface_id)):
            yield None, [], _canvas_refusal(rid, canvas.CanvasRefused("unknown_surface"))
        else:
            yield _canvas_image_store(session, conversation, surface_id), _canvas_placed_images(surface), None


@method("ui.canvas.image.put")
def _(rid, params: dict) -> dict:
    """Store an image for a canvas of this session; the result's ``image_id`` goes into an ``image``
    element. The type is read from the bytes."""
    import base64
    import binascii
    from ui_surfaces import canvas, diagnostics
    from ui_surfaces.limits import CANVAS_MAX_IMAGE_BYTES
    encoded = params.get("data_base64")
    if not isinstance(encoded, str) or not encoded:
        return _err(rid, 4000, "data_base64 is missing or has the wrong type")
    with _canvas_images_of(rid, params) as (images, placed, err):
        if err is not None:
            return err
        try:
            if len(encoded) > (CANVAS_MAX_IMAGE_BYTES * 4) // 3 + 8:
                raise canvas.limit_exceeded("image bytes")
            try:
                data = base64.b64decode(encoded, validate=True)
            except (binascii.Error, ValueError):
                return _err(rid, 4000, "data_base64 is not base64")
            image_id, kind, _fresh = images.put(data, placed)
        except canvas.CanvasRefused as refused:
            diagnostics.log("canvas_image", session_id=params.get("session_id"), surface_id=params.get("surface_id"),
                            reason=refused.reason)
            return _canvas_refusal(rid, refused)
    diagnostics.log("canvas_image", session_id=params.get("session_id"), surface_id=params.get("surface_id"),
                    image_id=image_id, bytes=len(data), reason="stored")
    return _ok(rid, {"image_id": image_id, "content_type": kind, "bytes": len(data)})


@method("ui.canvas.image.get")
def _(rid, params: dict) -> dict:
    """The bytes of an image of a canvas of this session, with the type its bytes say it is."""
    import base64
    from ui_surfaces import canvas
    with _canvas_images_of(rid, params) as (images, _placed, err):
        if err is not None:
            return err
        image_id = _str_param(params, "image_id")
        if (found := images.get(image_id)) is None:
            return _canvas_refusal(rid, canvas.CanvasRefused("unknown_image"))
    data, kind = found
    return _ok(rid, {"image_id": image_id, "content_type": kind, "bytes": len(data),
                     "data_base64": base64.b64encode(data).decode("ascii")})


# ── watching ──────────────────────────────────────────────────────────────────────────────────

@method("ui.canvas.watch")
def _(rid, params: dict) -> dict:
    """The calling client has this canvas open: answer with its facts now, and keep them fresh
    (``ui.canvas.facts``) until ``ui.canvas.unwatch``, or until the connection or the session ends."""
    from ui_surfaces import canvas, canvas_service, diagnostics
    session, surface_id, err = _canvas_of_session(rid, params)
    if err is not None:
        return err
    sid, transport = params.get("session_id", ""), current_transport()
    with _surface_store(session) as (db, store, conversation, _transcript):
        if store is None:
            return _surface_unavailable(rid)
        if not canvas_service.is_canvas(surface := store.get(conversation, surface_id)):
            return _canvas_refusal(rid, canvas.CanvasRefused("unknown_surface"))
        facts = _canvas_facts(sid, session, db, surface)
    with _canvas_lock:
        if transport is not None:
            _canvas_watchers[(id(transport), sid, surface_id)] = transport
        _canvas_sent[(sid, surface_id)] = facts
        watchers = len(_canvas_watchers)
    _canvas_ensure_ticker()
    diagnostics.log("canvas_watch", session_id=sid, surface_id=surface_id, revision=surface.revision,
                    watchers=watchers, reason="watch")
    return _ok(rid, {"surface_id": surface_id, "revision": surface.revision, "facts": facts,
                     "refresh_seconds": CANVAS_REFRESH_SECONDS})


@method("ui.canvas.unwatch")
def _(rid, params: dict) -> dict:
    """The calling client closed this canvas. Always succeeds; the timer stops with the last watcher."""
    from ui_surfaces import diagnostics
    _session, surface_id, err = _canvas_of_session(rid, params)
    if err is not None:
        return err
    sid, transport = params.get("session_id", ""), current_transport()
    with _canvas_lock:
        _canvas_watchers.pop((id(transport), sid, surface_id), None)
        watchers = len(_canvas_watchers)
    _canvas_watched()
    _canvas_wake.set()  # let an idle timer notice now
    diagnostics.log("canvas_watch", session_id=sid, surface_id=surface_id, watchers=watchers, reason="unwatch")
    return _ok(rid, {"surface_id": surface_id, "watching": False})


def register(server) -> None:
    from ui_surfaces import runtime
    bind_module(globals(), server, skip=("_",))
    runtime.bind_canvas(server._canvas_tool_edit)
    earlier = server._progress_subagent

    def progress_subagent(sid, name, preview, kw, event_type):
        earlier(sid, name, preview, kw, event_type)
        with contextlib.suppress(Exception):
            server._canvas_on_subagent(sid, event_type, kw)
    server._progress_subagent = progress_subagent
