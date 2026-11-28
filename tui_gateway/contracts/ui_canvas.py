"""Canvas surfaces (``methods_canvas.py``; field-level wire contract: docs/ui-surfaces.md, part "Canvas")."""

from __future__ import annotations

from .base import JsonValue, Payload, Result
from .ui_surfaces import SurfaceEnvelope
from .common import SessionParams
from .registry import event, method

_REFUSALS = ("A refusal is an error whose data.reason is unknown_surface, stale_revision, unknown_element, "
             "duplicate_element, invalid_op or limit_exceeded.")


class CanvasParams(SessionParams):
    surface_id: str


class CanvasApplyParams(CanvasParams):
    base_revision: int
    request_id: str
    ops: list[JsonValue]


class CanvasApplyResult(Result):
    revision: int


method("ui.canvas.apply", params=CanvasApplyParams, result=CanvasApplyResult,
       doc="Apply a batch of canvas operations atomically on top of base_revision. Idempotent per request_id. "
           + _REFUSALS)


class CanvasCreateParams(SessionParams):
    title: str  # at most 200 characters
    request_id: str
    name: str | None = None  # used when it is a valid name the conversation does not have yet


class CanvasCreateResult(Result):
    surface: SurfaceEnvelope


method("ui.canvas.create", params=CanvasCreateParams, result=CanvasCreateResult,
       doc="Create an empty canvas in this session (revision 1), anchored to a display-only transcript row and "
           "announced with ui.surface.snapshot. Idempotent per request_id. Refused with limit_exceeded "
           "(surfaces per conversation).")


class CanvasImagePutParams(CanvasParams):
    data_base64: str  # at most 5242880 bytes once decoded; png, jpeg or webp by its first bytes


class CanvasImageResult(Result):
    image_id: str
    content_type: str
    bytes: int


method("ui.canvas.image.put", params=CanvasImagePutParams, result=CanvasImageResult,
       doc="Store an image for a canvas of this session and get its image_id. Refused with limit_exceeded "
           "(image bytes, image types, images per canvas) or unknown_surface.")


class CanvasImageGetParams(CanvasParams):
    image_id: str


class CanvasImageGetResult(CanvasImageResult):
    data_base64: str


method("ui.canvas.image.get", params=CanvasImageGetParams, result=CanvasImageGetResult,
       doc="The bytes of an image of a canvas of this session, with the content type its bytes have. "
           "unknown_surface for any canvas that is not this session's; unknown_image for an id it does not store.")


class CanvasWatchResult(Result):
    surface_id: str
    revision: int
    facts: dict[str, JsonValue]
    refresh_seconds: float


method("ui.canvas.watch", params=CanvasParams, result=CanvasWatchResult,
       doc="The calling client has this canvas open: returns its facts and keeps them fresh with "
           "ui.canvas.facts until ui.canvas.unwatch or the end of the connection.")


class CanvasUnwatchResult(Result):
    surface_id: str
    watching: bool


method("ui.canvas.unwatch", params=CanvasParams, result=CanvasUnwatchResult,
       doc="The calling client closed this canvas.")


class CanvasFactsPayload(Payload):
    surface_id: str
    facts: dict[str, JsonValue]


event("ui.canvas.facts", CanvasFactsPayload,
      doc="Changed facts of a watched canvas's live cards, by element id. Partial; never part of the document.")


class CanvasViewport(Payload):
    x: float
    y: float
    zoom: float


class CanvasHintPayload(Payload):
    surface_id: str
    select: list[str] | None = None
    viewport: CanvasViewport | None = None


event("ui.canvas.hint", CanvasHintPayload,
      doc="A transient pointer from the other editor: a selection and/or a viewport. Changes no revision.")
