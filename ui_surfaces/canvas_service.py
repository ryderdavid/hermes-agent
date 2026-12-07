"""The one path a canvas edit takes (docs/ui-surfaces.md, part "Canvas"): the agent's ``canvas_edit`` and
the app's ``ui.canvas.apply`` both end in :func:`apply`, which checks the base revision, applies the batch
to the stored document, stores the next revision and keeps the transcript row in step.

A canvas is a surface whose renderer is ``canvas``; its payload is ``{"document": ...}``. Facts about what
its cards refer to are read when asked for (``canvas_facts``) and are never stored here.
"""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from typing import Callable

from . import canvas, diagnostics
from .envelope import CANVAS_ACTIONS, DISPLAY_KIND, Surface
from .limits import (
    CANVAS_MAX_CHANGED_IDS, MAX_FALLBACK_CHARS, MAX_SURFACES_PER_CONVERSATION, MAX_TITLE_CHARS, NAME_RE)
from .locks import conversation_lock
from .service import LOCAL_MODEL_REFUSAL, annotate_row
from .store import (
    APPLY_KIND, CREATE_KIND, SurfaceLimitError, SurfaceRevisionConflict, SurfaceStore, conversation_id)

# Remembered request ids share the surface-action table; this is the ``action`` such a row carries.
APPLY_ACTION = "canvas.apply"
CREATE_ACTION = "canvas.create"
# What an app-created canvas says until someone draws on it, and the role of its transcript row.
EMPTY_FALLBACK = "Empty canvas."
ANCHOR_ROLE = "assistant"
# One edit at a time per conversation (``locks.conversation_lock``), so the base-revision check and the
# write see the same document. The store's own ``expected_revision`` covers another process.


class EditRefused(Exception):
    """``canvas_edit`` refused for a reason only the tool has (a bad argument, a name another renderer
    uses). ``code`` is the rule; ``message`` goes back to the model."""

    def __init__(self, code: str, message: str) -> None:
        self.code, self.message = code, message
        super().__init__(code)


@dataclass(frozen=True)
class Edit:
    """An accepted batch. ``ops`` is empty when only hints were sent (the revision did not move)."""

    surface: Surface
    base_revision: int
    ops: list = field(default_factory=list)
    hints: dict = field(default_factory=dict)
    created: bool = False
    repeat: bool = False  # a request id seen before: nothing was applied again
    first_revision: int | None = None  # repeat only: the revision the first call was told
    canvases: list = field(default_factory=list)  # a read only: every canvas of the conversation
    retitled: bool = False  # the edit also changed the title: its patch carries ``title``
    refallback: bool = False  # the fallback text changed with the edit: its patch carries ``fallback_text``

    @property
    def revision(self) -> int:
        return self.first_revision if self.first_revision is not None else self.surface.revision


def document_of(surface: Surface) -> dict:
    document = surface.payload.get("document") if isinstance(surface.payload, dict) else None
    return document if isinstance(document, dict) else canvas.empty_document()


def is_canvas(surface: Surface | None) -> bool:
    return surface is not None and surface.renderer == canvas.RENDERER and surface.status != "removed"


def canvases(store: SurfaceStore, conversation: str) -> list[dict]:
    """The conversation's canvases, oldest first, as the agent is told of them: name, title, revision. The
    agent did not create the ones the user made in the app, and learns their names here."""
    return [{"name": surface.name, "title": surface.title, "revision": surface.revision}
            for surface in store.list_for(conversation, with_payload=False) if is_canvas(surface)]


def _known(store: SurfaceStore, conversation: str) -> str:
    listed = "; ".join(f"{one['name']} ({one['title']!r}, revision {one['revision']})"
                       for one in canvases(store, conversation)[:20])
    return f" Canvases in this chat: {listed}." if listed else " This chat has no canvas yet."


def create_empty(db, session_key: str, *, title, name=None, request_id: str | None = None,
                 session_id: str | None = None) -> Edit:
    """The app's ``ui.canvas.create``: an empty canvas at revision 1, anchored to a transcript row that
    display reads show and no model read loads. *name* is used when it is a valid name the conversation
    does not have; otherwise the canvas is called ``canvas_<n>``. Idempotent by *request_id* (``repeat``).
    Raises :class:`canvas.CanvasRefused` (``limit_exceeded``) at the surface limit."""
    store, conversation, title = SurfaceStore(db), conversation_id(db, session_key), _text(title)
    logged = {"session_id": session_id, "renderer": canvas.RENDERER, "request_id": request_id}
    with conversation_lock("canvas", conversation):
        if request_id and (earlier := store.find_action(conversation, request_id, CREATE_KIND)) is not None \
                and (surface := store.get(conversation, earlier["surface_id"])):
            diagnostics.log("canvas_applied", **logged, surface_id=surface.surface_id, name=surface.name,
                            revision=surface.revision, reason="repeat")
            return Edit(surface, 0, repeat=True)
        taken = {surface.name for surface in store.list_for(conversation, with_payload=False)}
        if not isinstance(name, str) or not NAME_RE.fullmatch(name) or name in taken:
            name = next(f"canvas_{n}" for n in range(1, len(taken) + 2) if f"canvas_{n}" not in taken)
        try:
            surface = store.save(
                conversation, store.reserve_id(conversation, name), name=name, renderer=canvas.RENDERER,
                renderer_version=canvas.VERSION, catalog_id=None, title=title, fallback_text=EMPTY_FALLBACK,
                actions=CANVAS_ACTIONS, payload={"document": canvas.empty_document()})
        except SurfaceLimitError:
            diagnostics.log("canvas_refused", **logged, reason="limit_exceeded")
            raise canvas.limit_exceeded("surfaces per conversation") from None
        row = db.append_display_row(session_key, role=ANCHOR_ROLE, content=EMPTY_FALLBACK,
                                    display_kind=DISPLAY_KIND, display_metadata=surface.row_metadata())
        store.set_anchor(conversation, surface.surface_id, row)
        if request_id:
            store.record_action(conversation, request_id, surface.surface_id, CREATE_ACTION,
                                {"surface_id": surface.surface_id}, CREATE_KIND)
        surface = store.get(conversation, surface.surface_id)
    diagnostics.log("canvas_applied", **logged, surface_id=surface.surface_id, name=surface.name,
                    revision=surface.revision, ops=0, elements=0, reason="created")
    return Edit(surface, 0, created=True)


def _stale(store: SurfaceStore, surface: Surface, base_revision) -> canvas.CanvasRefused:
    before = None
    if isinstance(base_revision, int) and not isinstance(base_revision, bool):
        payload = store.revision_payload(surface.conversation_id, surface.surface_id, base_revision)
        before = payload.get("document") if isinstance(payload, dict) else None
    changed = canvas.changed_ids(before, document_of(surface))[:CANVAS_MAX_CHANGED_IDS]
    return canvas.CanvasRefused("stale_revision", revision=surface.revision, changed=changed)


def _check_images(applied: canvas.Applied, document: dict, image_exists: Callable[[str], bool] | None) -> None:
    """Every image an operation places must be one this canvas stores. Images already in the document are
    not asked about again."""
    if image_exists is None:
        return
    known = {e.get("image_id") for e in document.get("elements", []) if e.get("kind") == "image"}
    for index, op in zip(applied.indexes, applied.ops):
        placed = None
        if op["op"] == "create" and op["element"].get("kind") == "image":
            placed = op["element"].get("image_id")
        elif op["op"] == "update":
            placed = op["patch"].get("image_id")
        if isinstance(placed, str) and placed not in known and not image_exists(placed):
            raise canvas.CanvasRefused("invalid_op", "no stored image has that image_id; store the image first",
                                       index=index)


def _text(value) -> str:
    return value.strip() if isinstance(value, str) else ""


def _create(store: SurfaceStore, conversation: str, name: str, title: str, fallback: str, ops,
            tool_call_id: str | None, surface_id: str, image_exists) -> Edit:
    if not title or len(title) > MAX_TITLE_CHARS:
        raise EditRefused("invalid_title", f"No canvas is named {name} in this chat, and title is required to "
                                           f"create one (at most {MAX_TITLE_CHARS} characters)."
                                           + _known(store, conversation))
    if not fallback:
        raise EditRefused("missing_fallback", "fallback_text is required to create a canvas: say in plain text "
                                              "what it shows, for a client that cannot draw it.")
    applied = canvas.apply_ops(canvas.empty_document(), ops)
    _check_images(applied, canvas.empty_document(), image_exists)
    try:
        surface = store.save(
            conversation, surface_id, name=name, renderer=canvas.RENDERER, renderer_version=canvas.VERSION,
            catalog_id=None, title=title, fallback_text=fallback, actions=CANVAS_ACTIONS, payload={"document": applied.document},
            tool_call_id=tool_call_id)
    except SurfaceLimitError:
        raise EditRefused("too_many_surfaces", f"This conversation already has {MAX_SURFACES_PER_CONVERSATION} "
                                               "surfaces. Edit one by reusing its name.") from None
    return Edit(surface, 0, applied.ops, applied.hints, created=True)


def _edit(store: SurfaceStore, surface: Surface, base_revision, ops, title: str, fallback: str,
          image_exists) -> Edit:
    if not canvas.has_document_ops(ops):
        return Edit(surface, surface.revision, [], canvas.apply_ops(document_of(surface), ops).hints,
                    canvases=canvases(store, surface.conversation_id))
    if base_revision != surface.revision or isinstance(base_revision, bool):
        raise _stale(store, surface, base_revision)
    applied = canvas.apply_ops(document_of(surface), ops)
    _check_images(applied, document_of(surface), image_exists)
    title = title or surface.title
    try:
        saved = store.save(
            surface.conversation_id, surface.surface_id, name=surface.name, renderer=canvas.RENDERER,
            renderer_version=canvas.VERSION, catalog_id=None, title=title,
            fallback_text=fallback or canvas.summary(title, applied.document), actions=CANVAS_ACTIONS,
            payload={"document": applied.document}, status=surface.status, expected_revision=surface.revision)
    except SurfaceRevisionConflict:  # another process wrote between the read and the write
        raise _stale(store, store.get(surface.conversation_id, surface.surface_id) or surface, base_revision) from None
    return Edit(saved, surface.revision, applied.ops, applied.hints, retitled=title != surface.title,
                refallback=saved.fallback_text != surface.fallback_text)


def refuse_local_turn(local_turn: bool, *, session_id: str | None = None) -> None:
    """Refuse every ``canvas_edit`` call, a read too, from a turn a local model serves (``service``'s rule
    for ``ui_render``); the gateway asks before it opens the store."""
    if local_turn:
        diagnostics.log("canvas_refused", session_id=session_id, renderer=canvas.RENDERER, reason="local_model")
        raise EditRefused("local_model", LOCAL_MODEL_REFUSAL)


def apply(db, session_key: str, ops, *, surface_id: str | None = None, name: str | None = None,
          base_revision=None, title=None, fallback_text=None, request_id: str | None = None,
          tool_call_id: str | None = None, session_id: str | None = None,
          image_exists: Callable[[str, str], bool] | None = None,
          prepare: Callable[[str, list], list] | None = None) -> Edit:
    """Apply one batch to a canvas of *session_key*'s conversation.

    The app names the canvas by *surface_id* and can only edit one that exists; the agent names it by
    *name*, and a name the conversation does not have yet creates the canvas at revision 1. *prepare*
    (the agent's image helper) may rewrite the batch once the canvas's id is known; *image_exists*
    ``(surface_id, image_id)`` says whether that canvas stores an image. Raises
    :class:`canvas.CanvasRefused` or :class:`EditRefused`; nothing is stored when it does."""
    store, conversation = SurfaceStore(db), conversation_id(db, session_key)
    title, fallback = _text(title), _text(fallback_text)
    logged = {"session_id": session_id, "renderer": canvas.RENDERER, "request_id": request_id}
    surface = None
    try:
        if len(fallback) > MAX_FALLBACK_CHARS:
            raise EditRefused("fallback_too_long", f"fallback_text is at most {MAX_FALLBACK_CHARS} characters.")
        with conversation_lock("canvas", conversation):
            if request_id and (earlier := store.find_action(conversation, request_id, APPLY_KIND)) is not None:
                surface = store.get(conversation, earlier["surface_id"])
                if is_canvas(surface):
                    diagnostics.log("canvas_applied", **logged, surface_id=surface.surface_id, name=surface.name,
                                    revision=surface.revision, reason="repeat")
                    return Edit(surface, surface.revision, repeat=True, first_revision=earlier["result"]["revision"])
            surface = store.get(conversation, surface_id) if surface_id else store.find_by_name(conversation, name or "")
            if surface_id is not None and not is_canvas(surface):
                surface = None
                raise canvas.CanvasRefused("unknown_surface")
            if surface is not None and not is_canvas(surface):
                raise EditRefused("not_a_canvas", f"{name} is not a canvas in this chat. Use another name.")
            if surface is None and not NAME_RE.fullmatch(name or ""):
                raise EditRefused("invalid_name", "surface must be a short identifier: a lowercase letter, then "
                                                  "up to 47 lowercase letters, digits or underscores.")
            target = surface.surface_id if surface is not None else store.reserve_id(conversation, name)
            if prepare is not None:
                ops = prepare(target, ops)
            stored = (lambda image_id: image_exists(target, image_id)) if image_exists is not None else None
            if surface is None:
                edit = _create(store, conversation, name, title, fallback, ops, tool_call_id, target, stored)
            else:
                edit = _edit(store, surface, base_revision, ops, title, fallback, stored)
            if request_id and edit.ops:
                store.record_action(conversation, request_id, edit.surface.surface_id, APPLY_ACTION,
                                    {"revision": edit.surface.revision}, APPLY_KIND)
    except (canvas.CanvasRefused, EditRefused) as refused:
        diagnostics.log("canvas_refused", **logged, surface_id=surface.surface_id if surface else None,
                        name=surface.name if surface else None, revision=surface.revision if surface else None,
                        reason=getattr(refused, "reason", None) or refused.code)
        raise
    surface = edit.surface
    if edit.ops and not edit.created:
        surface = annotate_row(db, session_key, surface)
    diagnostics.log("canvas_applied", **logged, surface_id=surface.surface_id, name=surface.name,
                    revision=surface.revision, ops=len(edit.ops), elements=len(document_of(surface)["elements"]),
                    reason="created" if edit.created else "edited" if edit.ops else "hints")
    return replace(edit, surface=surface)
