"""What ``ui_render`` and ``ui_ask`` do once the gateway has resolved the session (docs/ui-surfaces.md
§7): check the arguments, compile and validate the A2UI, store the surface, and keep its transcript row
annotated."""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any

from . import a2ui, diagnostics, vega_lite
from .capabilities import ViewerSupport
from .envelope import DISPLAY_KIND, Surface
from .limits import MAX_ACTION_CONTEXT_BYTES, MAX_FALLBACK_CHARS, MAX_PAYLOAD_BYTES, MAX_SURFACES_PER_CONVERSATION, MAX_TITLE_CHARS, NAME_RE
from .locks import conversation_lock
from .store import SurfaceLimitError, SurfaceRevisionConflict, SurfaceStore, conversation_id

# What an answered form's payload holds beside its messages: the context, and the keys and time around it.
ANSWER_RESERVE_BYTES = MAX_ACTION_CONTEXT_BYTES + 512
# The tools whose result row a surface is anchored to. A row of any other tool is never annotated, whatever
# its call id: annotation makes the API server expose the row's display metadata.
SURFACE_TOOLS = ("ui_render", "ui_ask", "canvas_edit", "mock_render", "mock_edit")
# A turn a local model serves draws nothing (docs/ui-surfaces.md §1): the refusal the model reads, and the
# key its tool-result row is marked with (§6).
LOCAL_MODEL_REFUSAL = ("This turn is answered by a local model, which replies in text only: nothing was drawn. "
                       "Answer in text.")
TEXT_ONLY_KEY = "text_only"
# One render at a time per conversation (``locks.conversation_lock``): a surface id is chosen from the
# name before the payload is compiled against it, and two calls with one new name must not choose two ids.


class RenderRefused(Exception):
    """``ui_render`` refused the call. ``code`` is the rule that failed; ``messages`` go back to the model."""

    def __init__(self, code: str, messages: list[str]) -> None:
        self.code, self.messages = code, messages
        super().__init__(code)


@dataclass(frozen=True)
class Rendered:
    surface: Surface
    viewer_can_draw: bool
    created: bool


def _text(args: dict, key: str) -> str:
    value = args.get(key)
    return value.strip() if isinstance(value, str) else ""


def refuse_local_turn(local_turn: bool, *, session_id: str | None = None, renderer: str = a2ui.RENDERER) -> None:
    """Refuse a ``ui_render`` / ``ui_ask`` call from a turn a local model serves; the gateway asks first,
    before anything is checked or stored. The tools are withheld from an agent built for a local model;
    this covers one that a fallback or a model switch moved there."""
    if local_turn:
        diagnostics.log("render_refused", session_id=session_id, renderer=renderer, reason="local_model")
        raise RenderRefused("local_model", [LOCAL_MODEL_REFUSAL])


def _checked_arguments(args: dict) -> tuple[str, str, str, dict | None]:
    name, title, fallback = _text(args, "name"), _text(args, "title"), _text(args, "fallback_text")
    if not NAME_RE.fullmatch(name):
        raise RenderRefused("invalid_name", [
            "name must be a short identifier: a lowercase letter, then up to 47 lowercase letters, digits or "
            "underscores (for example option_compare)."])
    if not title or len(title) > MAX_TITLE_CHARS:
        raise RenderRefused("invalid_title", [f"title is required and at most {MAX_TITLE_CHARS} characters."])
    if not fallback:
        raise RenderRefused("missing_fallback", [
            "fallback_text is required: say in plain text what the surface shows, for a client that cannot "
            "draw it."])
    if len(fallback) > MAX_FALLBACK_CHARS:
        raise RenderRefused("fallback_too_long", [f"fallback_text is at most {MAX_FALLBACK_CHARS} characters."])
    data: Any = None
    if (raw := args.get("data")) not in (None, ""):
        try:
            data = json.loads(raw) if isinstance(raw, str) else raw
        except json.JSONDecodeError as exc:
            raise RenderRefused("invalid_data", [f"data is not valid JSON: {exc.msg} at line {exc.lineno}, "
                                                 f"column {exc.colno}."]) from None
        if not isinstance(data, dict):
            raise RenderRefused("invalid_data", ["data must be a JSON object: it becomes the surface's data model."])
    return name, title, fallback, data


def renderer_for(args: dict) -> tuple[str, str]:
    """``(renderer, version)`` a ``ui_render`` call writes: ``vega_lite`` when it carries a ``vega_lite``
    payload (C3-D9a), else ``a2ui``. The gateway asks the viewers about that renderer."""
    if args.get("vega_lite") not in (None, ""):
        return vega_lite.RENDERER, vega_lite.VERSION
    return a2ui.RENDERER, a2ui.VERSION


def _checked_vega_lite(args: dict, *, max_bytes: int, status: str, worker: bool) -> dict:
    """The ``vega_lite`` argument as the Hermes wrapper ``vega_lite.check`` accepted; :class:`RenderRefused`
    with the check's code and sentences otherwise."""
    if status != "ready":
        raise RenderRefused("invalid_arguments", ["A form is written in a2ui: ui_ask takes no vega_lite."])
    if worker:
        raise RenderRefused("invalid_arguments", [
            "A background thread publishes its card as a2ui or visual_file, not vega_lite."])
    if _text(args, "a2ui") or args.get("data") not in (None, ""):
        raise RenderRefused("invalid_arguments", [
            "Give the card as a2ui or as vega_lite, not both; data belongs to a2ui."])
    raw = args["vega_lite"]
    try:
        wrapper = json.loads(raw) if isinstance(raw, str) else raw
    except json.JSONDecodeError as exc:
        raise RenderRefused("invalid_spec", [f"vega_lite is not valid JSON: {exc.msg} at line {exc.lineno}, "
                                             f"column {exc.colno}."]) from None
    try:
        return vega_lite.check(wrapper, max_bytes=max_bytes)
    except vega_lite.VegaLiteError as exc:
        raise RenderRefused(exc.code, exc.messages) from None


def render(db, session_key: str, args: dict, support: ViewerSupport, *, tool_call_id: str | None = None,
           session_id: str | None = None, status: str = "ready", worker: bool = False,
           worker_file: str | None = None, reserved_id: str | None = None) -> Rendered:
    """Create or update the surface ``args["name"]`` of *session_key*'s conversation. Nothing is stored
    when the call is refused. With *status* ``waiting`` (``ui_ask``) the surface must define an action:
    a form nobody can submit would hold its turn until the timeout. *reserved_id* is the id a new surface
    takes: the one its streamed parts already carried (``streaming``). A call with ``vega_lite`` stores a
    ``vega_lite`` surface instead (C3-D9a); *support* is then the viewers' answer for that renderer."""
    name = _text(args, "name")
    renderer = renderer_for(args)[0]
    try:
        name, title, fallback, data = _checked_arguments(args)
        if renderer == vega_lite.RENDERER:
            wrapper = _checked_vega_lite(args, max_bytes=min(support.max_payload_bytes, MAX_PAYLOAD_BYTES),
                                         status=status, worker=worker)
            return _store_vega_lite(db, session_key, name, title, fallback, wrapper, support,
                                    tool_call_id=tool_call_id, session_id=session_id, reserved_id=reserved_id)
        catalog = a2ui.choose_catalog(support.catalogs if support.can_draw else None)
        if catalog is None:
            raise RenderRefused("no_shared_catalog", [
                "The app and this gateway share no A2UI catalog, so nothing can be drawn. Answer in text."])
        store, conversation = SurfaceStore(db), conversation_id(db, session_key)
        with conversation_lock("render", conversation):
            existing = store.find_by_name(conversation, name)
            if worker:
                base = args.get("base_revision")
                current = existing.revision if existing is not None else None
                if base != current or (base is not None and type(base) is not int):
                    raise RenderRefused("stale_revision", [f"Current card revision: {current}. "
                                        "Nothing was applied; verify the intended base before retrying."])
            if existing is not None and existing.renderer != a2ui.RENDERER:
                raise RenderRefused("name_in_use", [
                    f"{name} is a {existing.renderer} surface in this chat. Use another name."])
            surface_id = existing.surface_id if existing else reserved_id or store.reserve_id(conversation, name)
            try:
                # A form's payload later gains its answer (the submitted context, at most
                # MAX_ACTION_CONTEXT_BYTES): room for it is kept now, so an answer never passes the limit.
                compiled = a2ui.compile_surface(
                    _text(args, "a2ui"), surface_id=surface_id, catalog_id=catalog, data=data,
                    max_payload_bytes=min(support.max_payload_bytes, MAX_PAYLOAD_BYTES)
                    - (ANSWER_RESERVE_BYTES if status == "waiting" else 0))
            except a2ui.A2uiError as exc:
                raise RenderRefused(exc.code, exc.messages) from None
            if worker:
                _check_worker_file_refs(compiled.payload, worker_file)
            if status == "waiting" and not compiled.actions:
                raise RenderRefused("no_actions", [
                    "A form needs a way to answer: give a Button, a DecisionCard choice or an OptionCompare "
                    "option an Event action, for example Button(Text(\"Submit\"), action=Event(\"submit\", "
                    "{value: $/value}))."])
            try:
                surface = store.save(
                    conversation, surface_id, name=name, renderer=a2ui.RENDERER, renderer_version=a2ui.VERSION,
                    catalog_id=compiled.catalog_id, title=title, fallback_text=fallback, actions=compiled.actions,
                    payload=compiled.payload, status=status, tool_call_id=tool_call_id,
                    expected_revision=existing.revision if worker and existing is not None else None)
            except SurfaceRevisionConflict:
                raise RenderRefused("stale_revision", ["The card changed while you were publishing it."]) from None
            except SurfaceLimitError:
                raise RenderRefused("too_many_surfaces", [
                    f"This conversation already has {MAX_SURFACES_PER_CONVERSATION} surfaces. Update one by "
                    "reusing its name."]) from None
    except RenderRefused as refused:
        diagnostics.log("render_refused", session_id=session_id, renderer=renderer, reason=refused.code,
                        name=name if NAME_RE.fullmatch(name) else None)
        raise
    return _rendered(db, session_key, surface, support, existing is None, session_id=session_id)


def _rendered(db, session_key: str, surface: Surface, support: ViewerSupport, created: bool, *,
              session_id: str | None) -> Rendered:
    if not created:
        annotate_row(db, session_key, surface)
    diagnostics.log("rendered", session_id=session_id, surface_id=surface.surface_id, name=surface.name,
                    renderer=surface.renderer, revision=surface.revision,
                    reason="drawn" if support.can_draw else "no_capable_viewer")
    return Rendered(surface, support.can_draw, created)


def _store_vega_lite(db, session_key: str, name: str, title: str, fallback: str, wrapper: dict,
                     support: ViewerSupport, *, tool_call_id: str | None, session_id: str | None,
                     reserved_id: str | None) -> Rendered:
    """Store a checked Vega-Lite view as the ``vega_lite`` surface *name*. Stored even when no viewer draws
    it, as an ``a2ui`` card is: a viewer without ``vega_lite`` shows its ``fallback_text``. It takes no
    actions: brushing and filters stay inside the trusted page."""
    store, conversation = SurfaceStore(db), conversation_id(db, session_key)
    with conversation_lock("render", conversation):
        existing = store.find_by_name(conversation, name)
        if existing is not None and existing.renderer != vega_lite.RENDERER:
            raise RenderRefused("name_in_use", [
                f"{name} is a {existing.renderer} surface in this chat. Use another name."])
        surface_id = existing.surface_id if existing else reserved_id or store.reserve_id(conversation, name)
        try:
            surface = store.save(
                conversation, surface_id, name=name, renderer=vega_lite.RENDERER, renderer_version=vega_lite.VERSION,
                catalog_id=None, title=title, fallback_text=fallback, actions=(), payload=wrapper,
                tool_call_id=tool_call_id)
        except SurfaceLimitError:
            raise RenderRefused("too_many_surfaces", [
                f"This conversation already has {MAX_SURFACES_PER_CONVERSATION} surfaces. Update one by "
                "reusing its name."]) from None
    return _rendered(db, session_key, surface, support, existing is None, session_id=session_id)


def _check_worker_file_refs(payload: dict, published_path: str | None) -> None:
    for message in payload.get("messages", []):
        for key in ("createSurface", "updateComponents"):
            for component in message.get(key, {}).get("components", []):
                if component.get("component") == "FileRef" and (
                    published_path is None or component.get("path") != published_path
                ):
                    raise RenderRefused("visual_path", ["Publish the visual with visual_file instead of a raw FileRef."])


def anchor_worker_surface(db, session_key: str, surface: Surface, worker_id: str, *, media: str | None = None) -> Surface:
    """A child tool result lives in another transcript; anchor its visual in the owner chat."""
    with conversation_lock("worker_anchor", surface.conversation_id):
        store = SurfaceStore(db)
        surface = store.get(surface.conversation_id, surface.surface_id) or surface
        if surface.message_id is not None or surface.anchor_tool_call_id:
            return annotate_row(db, session_key, surface)
        content = f"{surface.fallback_text}\n\n{media}" if media else surface.fallback_text
        row = db.append_display_row(session_key, role="assistant", content=content,
                                    display_kind=DISPLAY_KIND,
                                    display_metadata={**surface.row_metadata(), "worker_id": worker_id})
        store.set_anchor(surface.conversation_id, surface.surface_id, row)
        return store.get(surface.conversation_id, surface.surface_id) or surface


def anchor_tools(surface: Surface) -> tuple[str, ...]:
    """The tools whose result row *surface* may be anchored to: the surface tools, or for a rung 1 card drawn
    from an MCP result (``mcp_results``) exactly the MCP tool it came from."""
    from .mcp_results import anchor_tool
    tool = anchor_tool(surface.name)
    return (tool,) if tool else SURFACE_TOOLS


def annotate_row(db, session_key: str, surface: Surface) -> Surface:
    """Keep the surface's transcript row annotated (§6): find the tool-result row of the call that created
    it, in every generation a compaction left, stamp ``display_kind`` and the current metadata, and
    remember the newest as ``message_id``. A no-op until that row is stored."""
    if not surface.anchor_tool_call_id:
        if surface.message_id is not None:  # a canvas the user created: its own display-only row
            db.set_message_display(session_key, surface.message_id, display_kind=DISPLAY_KIND,
                                   display_metadata=surface.row_metadata())
        return surface
    rows = db.tool_result_row_ids(session_key, surface.anchor_tool_call_id, anchor_tools(surface))
    if not rows:
        return surface
    for row_id in rows:
        db.set_message_display(session_key, row_id, display_kind=DISPLAY_KIND, display_metadata=surface.row_metadata())
    if surface.message_id == rows[-1]:
        return surface
    store = SurfaceStore(db)
    store.set_anchor(surface.conversation_id, surface.surface_id, rows[-1])
    return store.get(surface.conversation_id, surface.surface_id) or surface


def annotate_pending(db, session_key: str) -> list[Surface]:
    """Annotate every surface of the conversation; returns those whose row was found for the first time."""
    newly = []
    for surface in SurfaceStore(db).list_for(conversation_id(db, session_key), with_payload=False):
        annotated = annotate_row(db, session_key, surface)
        if surface.message_id is None and annotated.message_id is not None:
            newly.append(annotated)
    return newly
