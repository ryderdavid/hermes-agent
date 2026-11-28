"""The one path a canvas edit takes (docs/ui-surfaces.md, part "Canvas"): the agent's ``canvas_edit`` and
the app's ``ui.canvas.apply`` both end in :func:`apply`, which checks the base revision, applies the batch
to the stored document, stores the next revision and keeps the transcript row in step.

A canvas is a surface whose renderer is ``canvas``; its payload is ``{"document": ...}``. Facts about what
its cards refer to are read when asked for (``canvas_facts``) and are never stored here.
"""

from __future__ import annotations

import threading
from dataclasses import dataclass, field, replace
from typing import Callable

from . import canvas, diagnostics
from .envelope import CANVAS_ACTIONS, Surface
from .limits import (
    CANVAS_MAX_CHANGED_IDS, MAX_FALLBACK_CHARS, MAX_SURFACES_PER_CONVERSATION, MAX_TITLE_CHARS, NAME_RE)
from .service import annotate_row
from .store import SurfaceLimitError, SurfaceRevisionConflict, SurfaceStore, conversation_id

# Remembered request ids share the surface-action table; this is the ``action`` such a row carries.
APPLY_ACTION = "canvas.apply"
# One edit at a time per process, so the base-revision check and the write see the same document.
_apply_lock = threading.Lock()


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
        raise EditRefused("invalid_title", f"title is required to create a canvas, at most {MAX_TITLE_CHARS} "
                                           "characters.")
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
        return Edit(surface, surface.revision, [], canvas.apply_ops(document_of(surface), ops).hints)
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
        with _apply_lock:
            if request_id and (earlier := store.find_action(conversation, request_id)) is not None \
                    and earlier["action"] == APPLY_ACTION:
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
                                    {"revision": edit.surface.revision})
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
