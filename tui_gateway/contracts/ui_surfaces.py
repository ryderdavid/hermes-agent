"""UI surfaces (``methods_surfaces.py``; field-level wire contract: docs/ui-surfaces.md)."""

from __future__ import annotations

from pydantic import BaseModel, ConfigDict, Field

from .base import JsonValue, Params, Payload, Result, WireEnum
from .common import SessionParams
from .registry import event, method


class _Advertised(BaseModel):
    """A client's own description of itself: a key this gateway does not know is ignored, so a newer
    app never has its whole ``client.capabilities`` call refused by an older gateway."""

    model_config = ConfigDict(extra="ignore", populate_by_name=True)


class SurfaceRendererSupport(_Advertised):
    versions: list[str] = Field(default_factory=list)
    catalogs: list[str] | None = None  # renderer ``a2ui``: the catalog ids the client draws
    servers: list[str] | None = None  # renderer ``mcp_app``: the MCP servers whose views it hosts; absent = all


class ClientSurfaces(_Advertised):
    """``client.capabilities.surfaces``: what the calling client can draw."""

    schema_version: int = Field(alias="schema")
    renderers: dict[str, SurfaceRendererSupport] = Field(default_factory=dict)
    max_payload_bytes: int | None = None
    capabilities: list[str] | None = None  # optional surface features: ``ui.surface.stream``


class GatewaySurfaces(Result):
    """``client.capabilities`` result ``surfaces``: the envelope schema and payload limit of this gateway."""

    schema_version: int = Field(alias="schema")
    max_payload_bytes: int


class SurfaceStatus(WireEnum):
    streaming = "streaming"
    ready = "ready"
    waiting = "waiting"
    answered = "answered"
    error = "error"
    removed = "removed"


class SurfaceSummary(Result):
    """The envelope without its payload (``ui.surface.list`` rows)."""

    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    schema_version: int = Field(alias="schema")
    surface_id: str
    name: str
    renderer: str
    renderer_version: str
    catalog_id: str | None = None  # renderer ``a2ui`` only
    revision: int
    title: str
    fallback_text: str
    status: SurfaceStatus
    actions: list[str]
    message_id: str | None = None  # absent until the transcript row exists
    created_at: str
    updated_at: str


class SizeHintKind(WireEnum):
    text = "text"
    rows = "rows"
    chart = "chart"
    diagram = "diagram"
    table = "table"
    control = "control"
    media = "media"


class SizeHintBlock(Result):
    """One block of a surface, top to bottom. ``lines`` comes with ``text``; ``count`` with ``rows``,
    ``table`` (data rows) and ``control``; ``aspect`` (width / height) with ``chart`` and ``diagram``."""

    kind: SizeHintKind
    lines: int | None = None
    count: int | None = None
    aspect: float | None = None


class SizeHint(Result):
    """What a client reserves height from before it draws (docs/ui-surfaces.md §2): structure, never pixels."""

    v: int
    blocks: list[SizeHintBlock]


class SurfaceEnvelope(SurfaceSummary):
    """One surface at one revision. ``payload`` is the renderer's own format: for ``a2ui``,
    ``{"messages": [...]}``, the A2UI v1.0 messages that rebuild the surface from nothing."""

    payload: JsonValue
    size_hint: SizeHint | None = None  # renderers ``a2ui`` and ``vega_lite``; absent when none can be given


class SurfaceGetParams(SessionParams):
    surface_id: str


class SurfaceGetResult(Result):
    surface: SurfaceEnvelope


method("ui.surface.get", params=SurfaceGetParams, result=SurfaceGetResult,
       doc="One surface of this session at its current revision; 4004 for any id that is not this session's.")


class SurfaceListResult(Result):
    surfaces: list[SurfaceSummary]
    open_asks: list[str]


method("ui.surface.list", params=SessionParams, result=SurfaceListResult,
       doc="This session's surfaces, oldest first, without payloads, and the ids of the forms waiting for an "
           "answer (open_asks).")


class SurfaceActionParams(SessionParams):
    surface_id: str
    revision: int
    action: str
    request_id: str
    context: JsonValue = Field(default_factory=dict)  # a JSON object, at most 16384 bytes serialized


class SurfaceActionKind(WireEnum):
    follow_up = "follow_up"
    answer = "answer"


class SurfaceActionResult(Result):
    kind: SurfaceActionKind
    revision: int
    # kind ``follow_up`` only. ``turn_id`` is the id the reply's message.start / message.delta frames carry
    # (null when another process runs the turn); ``queued`` says the turn waits behind a running one.
    turn_id: str | None = None
    queued: bool | None = None


method("ui.surface.action", params=SurfaceActionParams, result=SurfaceActionResult,
       doc="Send a surface's action to the agent: the answer to a waiting ui_ask form (kind answer), else a "
           "hidden turn (kind follow_up). Idempotent per request_id; a refusal is an "
           "error whose data.reason is unknown_surface, stale_revision, unknown_action, too_large, "
           "not_actionable or busy.")


class SurfaceSnapshotPayload(Payload):
    surface: SurfaceEnvelope
    resolved: list[JsonValue] | None = None  # renderer ``mock``: comments this revision closed, [{n, reply}]
    removed_mids: list[str] | None = None  # renderer ``mock``: data-mids this revision removed


event("ui.surface.snapshot", SurfaceSnapshotPayload,
      doc="The whole surface at a revision: on create and on any change not sent as a patch.")


class SurfacePatchPayload(Payload):
    surface_id: str
    base_revision: int
    revision: int
    messages: list[JsonValue] | None = None  # renderer ``a2ui``: A2UI messages
    ops: list[JsonValue] | None = None  # renderer ``canvas``: the document operations that were applied
    status: SurfaceStatus | None = None
    actions: list[str] | None = None
    updated_at: str | None = None  # renderer ``canvas``: the surface's ``updated_at`` at ``revision``
    title: str | None = None  # renderer ``canvas``: present when the edit changed it
    fallback_text: str | None = None  # renderer ``canvas``: present when the edit changed it


event("ui.surface.patch", SurfacePatchPayload,
      doc="What takes a client from base_revision to revision: A2UI messages, or a canvas's operations.")


class SurfaceStatusPayload(Payload):
    surface_id: str
    revision: int
    status: SurfaceStatus
    reason: str | None = None  # status ``error``: ``timeout`` or ``interrupted`` for a form that was not answered
    answer: JsonValue | None = None  # status ``answered``: ``{"action", "context", "answered_at"}``, now in the payload


event("ui.surface.status", SurfaceStatusPayload,
      doc="A status change; it raises revision. The payload is unchanged, except that an answered form's "
          "payload gains the `answer` this event carries.")


class SurfaceRemovedPayload(Payload):
    surface_id: str
    revision: int


event("ui.surface.removed", SurfaceRemovedPayload, doc="The surface was removed; its transcript row keeps the fallback text.")


class SurfaceStreamPayload(Payload):
    surface_id: str
    revision: int  # the pending revision: the committed revision plus one
    seq: int  # 0, 1, 2, … within one pending revision
    messages: list[JsonValue]  # whole A2UI messages, as the SDK emitted them, in its order
    size_hint: SizeHint | None = None  # present when the structure so far changed it


event("ui.surface.stream", SurfaceStreamPayload,
      doc="Provisional A2UI messages of a surface's pending revision while the model writes it; sent only to "
          "a client that advertised ui.surface.stream. Committed by the snapshot at that revision.")


class SurfaceStreamAbortPayload(Payload):
    surface_id: str
    revision: int
    reason: str  # invalid, error, stopped, retried, superseded, not_drawn


event("ui.surface.stream_abort", SurfaceStreamAbortPayload,
      doc="The pending revision's streamed parts are withdrawn: show the last committed revision, or nothing.")
