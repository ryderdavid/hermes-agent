"""The canvas document and its operations (docs/ui-surfaces.md, part "Canvas").

Pure: a document is a JSON object, an operation batch is a list, and :func:`apply_ops` returns a new
document or raises :class:`CanvasRefused`, leaving its input untouched. That is what makes a batch
atomic. Nothing here names a canvas engine, a session or a file.

Only what the contract defines is checked: an element's ``id``, ``kind``, ``label`` and ``data``, and
the fields of the six known kinds. Unknown kinds, unknown fields, ``data`` and ``engine_data`` are
carried through as they came.
"""

from __future__ import annotations

import copy
import json
import math
from dataclasses import dataclass, field
from typing import Any

from .limits import (
    CANVAS_LIMITS, CANVAS_MAX_CHANGED_IDS, CANVAS_MAX_DATA_BYTES, CANVAS_MAX_DOCUMENT_BYTES,
    CANVAS_MAX_ELEMENTS, CANVAS_MAX_LABEL_CHARS, CANVAS_MAX_OPS_PER_BATCH, ELEMENT_ID_RE)

RENDERER = "canvas"
VERSION = "1"
DOCUMENT_SCHEMA = 1
KNOWN_KINDS = ("node", "note", "image", "group", "card", "edge")
TONES = ("neutral", "ok", "warn", "bad", "info")
SHAPES = ("box", "pill", "diamond")
DOCUMENT_OPS = ("create", "update", "delete", "connect", "set_engine_data")
HINT_OPS = ("select", "set_viewport")

# reason -> JSON-RPC error code. Clients switch on ``error.data.reason``; the code only groups them.
REFUSAL_CODES = {"unknown_surface": 4004, "unknown_image": 4004, "unknown_element": 4006, "invalid_op": 4007, "limit_exceeded": 4013,
                 "stale_revision": 4090, "duplicate_element": 4093}
_MESSAGES = {
    "unknown_surface": "no such canvas in this session",
    "unknown_image": "this canvas stores no image with that id",
    "unknown_element": "no element with that id",
    "invalid_op": "an operation is not valid",
    "limit_exceeded": "a canvas limit would be exceeded",
    "stale_revision": "the canvas changed; refresh it and try again",
    "duplicate_element": "an element with that id already exists",
}


class CanvasRefused(Exception):
    """A refusal: ``reason`` is one of the contract's reasons, ``data`` is the whole ``error.data``."""

    def __init__(self, reason: str, message: str = "", **extra: Any) -> None:
        self.reason, self.code = reason, REFUSAL_CODES[reason]
        self.message = message or _MESSAGES[reason]
        self.data = {"reason": reason, **extra}
        if reason == "invalid_op":
            self.data["message"] = self.message
        super().__init__(reason)


def limit_exceeded(name: str) -> CanvasRefused:
    return CanvasRefused("limit_exceeded", f"limit exceeded: {name} (at most {CANVAS_LIMITS[name]})",
                         limit=name, max=CANVAS_LIMITS[name])


class _Invalid(Exception):
    """One operation is wrong; the batch loop adds its index."""


@dataclass(frozen=True)
class Applied:
    """A batch's outcome. ``ops`` are the document operations as applied (a ``create`` carries the whole
    stored element); ``hints`` is the ``ui.canvas.hint`` payload without its ``surface_id``."""

    document: dict
    ops: list = field(default_factory=list)
    hints: dict = field(default_factory=dict)
    indexes: list = field(default_factory=list)  # where each of ``ops`` stood in the batch as sent


def empty_document() -> dict:
    return {"schema": DOCUMENT_SCHEMA, "elements": []}


def dumps(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def document_bytes(document: dict) -> int:
    return len(dumps(document).encode("utf-8"))


def _number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def _check_common(element: Any) -> None:
    if not isinstance(element, dict):
        raise _Invalid("an element must be a JSON object")
    if not isinstance(element.get("id"), str) or not ELEMENT_ID_RE.fullmatch(element["id"]):
        raise _Invalid("id must be a lowercase letter, then up to 47 lowercase letters, digits or underscores")
    if not isinstance(element.get("kind"), str) or not element["kind"]:
        raise _Invalid("kind must be a non-empty string")
    if not isinstance(element.get("label"), str) or len(element["label"]) > CANVAS_MAX_LABEL_CHARS:
        raise _Invalid(f"label must be a string of at most {CANVAS_MAX_LABEL_CHARS} characters")
    if "data" in element and (not isinstance(element["data"], dict)
                              or len(dumps(element["data"]).encode("utf-8")) > CANVAS_MAX_DATA_BYTES):
        raise _Invalid(f"data must be a JSON object of at most {CANVAS_MAX_DATA_BYTES} bytes")


def _check_choice(element: dict, key: str, choices: tuple) -> None:
    if key in element and element[key] not in choices:
        raise _Invalid(f"{key} must be one of {', '.join(choices)}")


def _check_kind(element: dict) -> None:
    kind = element["kind"]
    if kind not in KNOWN_KINDS:
        return  # a kind this gateway does not know: kept as it came
    if kind == "edge":
        for end in ("source", "target"):
            if not isinstance(element.get(end), str) or not element[end]:
                raise _Invalid(f"an edge needs {end}: the id of an element")
        if "directed" in element and not isinstance(element["directed"], bool):
            raise _Invalid("directed must be true or false")
        return
    for key in ("x", "y", "w", "h"):
        if not _number(element.get(key)):
            raise _Invalid(f"{key} must be a number")
    if element["w"] < 0 or element["h"] < 0:
        raise _Invalid("w and h must not be negative")
    if "parent" in element and (not isinstance(element["parent"], str) or not element["parent"]):
        raise _Invalid("parent must be the id of a group (or, for a note, of an image)")
    if kind in ("node", "note"):
        _check_choice(element, "tone", TONES)
    if kind == "node":
        _check_choice(element, "shape", SHAPES)
    if kind == "image":
        # No shape is asked of the id here: whether it names a stored image is checked where an operation
        # places it (canvas_service), and this gateway only ever issues ``img_`` and 16 hex digits.
        if not isinstance(element.get("image_id"), str) or not element["image_id"]:
            raise _Invalid("an image needs image_id: the id this gateway issued for a stored image")
        if "alt" in element and not isinstance(element["alt"], str):
            raise _Invalid("alt must be a string")
    if kind == "card":
        ref = element.get("ref")
        if (not isinstance(ref, dict) or not isinstance(ref.get("kind"), str) or not ref["kind"]
                or not isinstance(ref.get("id"), str) or not ref["id"] or len(ref["id"]) > 1024):
            raise _Invalid('a card needs ref: {"kind": "thread" | "bead" | "session" | "artifact", "id": "<string>"}')


def check_element(element: Any) -> None:
    """Raise :class:`CanvasRefused` (``invalid_op``) unless *element* is a well-formed element on its own."""
    try:
        _check_common(element)
        _check_kind(element)
    except _Invalid as exc:
        raise CanvasRefused("invalid_op", str(exc)) from None


def _check_links(element: dict, by_id: dict) -> None:
    """References an element makes to others: an edge's ends, a child's parent."""
    kind = element["kind"]
    if kind == "edge":
        for end in ("source", "target"):
            other = by_id.get(element[end])
            if other is None:
                raise CanvasRefused("unknown_element", id=element[end])
            if other["kind"] == "edge":
                raise _Invalid(f"{end} must not be an edge")
        return
    if kind not in KNOWN_KINDS or "parent" not in element:
        return
    parent = by_id.get(element["parent"])
    if parent is None:
        raise CanvasRefused("unknown_element", id=element["parent"])
    allowed = parent["kind"] == "group" or (kind == "note" and parent["kind"] == "image") \
        or parent["kind"] not in KNOWN_KINDS
    if not allowed:
        raise _Invalid("parent must be a group (or, for a note, an image)")
    seen, cursor = {element["id"]}, parent
    while cursor is not None:  # a group inside itself would never draw
        if cursor["id"] in seen:
            raise _Invalid("parent would make a loop")
        seen.add(cursor["id"])
        cursor = by_id.get(cursor.get("parent")) if isinstance(cursor.get("parent"), str) else None


def check_document(document: Any) -> dict:
    """*document* if it is a well-formed canvas document within the limits, else :class:`CanvasRefused`."""
    if not isinstance(document, dict) or document.get("schema") != DOCUMENT_SCHEMA \
            or not isinstance(document.get("elements"), list):
        raise CanvasRefused("invalid_op", 'a document is {"schema": 1, "elements": [...]}')
    if "engine_data" in document and not isinstance(document["engine_data"], dict):
        raise CanvasRefused("invalid_op", "engine_data must be a JSON object")
    by_id: dict = {}
    for element in document["elements"]:
        check_element(element)
        if element["id"] in by_id:
            raise CanvasRefused("duplicate_element", id=element["id"])
        by_id[element["id"]] = element
    for element in document["elements"]:
        try:
            _check_links(element, by_id)
        except _Invalid as exc:
            raise CanvasRefused("invalid_op", str(exc)) from None
    _check_size(document)
    return document


def _check_size(document: dict) -> None:
    if len(document["elements"]) > CANVAS_MAX_ELEMENTS:
        raise limit_exceeded("elements")
    if document_bytes(document) > CANVAS_MAX_DOCUMENT_BYTES:
        raise limit_exceeded("document bytes")


# ── operations ───────────────────────────────────────────────────────────────────────────────

def _object(op: dict, key: str) -> dict:
    if not isinstance(op.get(key), dict):
        raise _Invalid(f"{op['op']} needs {key}: a JSON object")
    return op[key]


def _target(op: dict, by_id: dict) -> dict:
    if not isinstance(op.get("id"), str) or not op["id"]:
        raise _Invalid(f"{op['op']} needs id")
    if op["id"] not in by_id:
        raise CanvasRefused("unknown_element", id=op["id"])
    return by_id[op["id"]]


def _add(elements: list, by_id: dict, element: dict) -> dict:
    if isinstance(element, dict):
        element.setdefault("label", "")
    _check_common(element)
    if element["id"] in by_id:
        raise CanvasRefused("duplicate_element", id=element["id"])
    _check_kind(element)
    _check_links(element, {**by_id, element["id"]: element})
    elements.append(element)
    by_id[element["id"]] = element
    return element


def _op_create(op: dict, elements: list, by_id: dict) -> dict:
    return {"op": "create", "element": _add(elements, by_id, copy.deepcopy(_object(op, "element")))}


def _op_connect(op: dict, elements: list, by_id: dict) -> dict:
    edge = {key: copy.deepcopy(value) for key, value in op.items() if key != "op"}
    edge["kind"] = "edge"
    _add(elements, by_id, edge)
    return {"op": "connect", **{key: value for key, value in edge.items() if key != "kind"}}


def _op_update(op: dict, elements: list, by_id: dict) -> dict:
    element, patch = _target(op, by_id), _object(op, "patch")
    if "id" in patch or "kind" in patch:
        raise _Invalid("a patch may not change id or kind")
    for key, value in patch.items():
        if value is None:
            element.pop(key, None)
        else:
            element[key] = copy.deepcopy(value)
    _check_common(element)
    _check_kind(element)
    _check_links(element, by_id)
    return {"op": "update", "id": element["id"], "patch": copy.deepcopy(patch)}


def _op_delete(op: dict, elements: list, by_id: dict) -> dict:
    gone = _target(op, by_id)["id"]
    kept = [e for e in elements if e["id"] != gone
            and not (e["kind"] == "edge" and gone in (e.get("source"), e.get("target")))]
    for element in kept:
        if element.get("parent") == gone:
            del element["parent"]
    elements[:] = kept
    by_id.clear()
    by_id.update((e["id"], e) for e in kept)
    return {"op": "delete", "id": gone}


def _hint_select(op: dict, hints: dict) -> None:
    ids = op.get("ids")
    if not isinstance(ids, list) or len(ids) > CANVAS_MAX_ELEMENTS or not all(isinstance(i, str) for i in ids):
        raise _Invalid("select needs ids: a list of element ids")
    hints["select"] = list(ids)


def _hint_viewport(op: dict, hints: dict) -> None:
    if not all(_number(op.get(key)) for key in ("x", "y", "zoom")) or op["zoom"] <= 0:
        raise _Invalid("set_viewport needs numbers x, y and a zoom above 0")
    hints["viewport"] = {"x": op["x"], "y": op["y"], "zoom": op["zoom"]}


def _op_set_engine_data(op: dict, document: dict) -> dict:
    """Replace the document's ``engine_data`` (``null`` removes it). The value is an engine's own: only
    that it is a JSON object is checked, and it is stored as it came."""
    if "engine_data" not in op or not (op["engine_data"] is None or isinstance(op["engine_data"], dict)):
        raise _Invalid("set_engine_data needs engine_data: a JSON object, or null to remove it")
    if op["engine_data"] is None:
        document.pop("engine_data", None)
    else:
        document["engine_data"] = copy.deepcopy(op["engine_data"])
    return {"op": "set_engine_data", "engine_data": copy.deepcopy(op["engine_data"])}


_DOCUMENT_HANDLERS = {"create": _op_create, "update": _op_update, "delete": _op_delete, "connect": _op_connect}
_HINT_HANDLERS = {"select": _hint_select, "set_viewport": _hint_viewport}


def has_document_ops(ops: Any) -> bool:
    """Whether a batch would change the document at all (hints alone change no revision)."""
    return isinstance(ops, list) and any(isinstance(op, dict) and op.get("op") not in HINT_OPS for op in ops)


def apply_ops(document: dict, ops: Any) -> Applied:
    """*ops* applied to a copy of *document*, all or nothing."""
    if not isinstance(ops, list):
        raise CanvasRefused("invalid_op", "ops must be a JSON array of operations", index=0)
    if len(ops) > CANVAS_MAX_OPS_PER_BATCH:
        raise limit_exceeded("operations per batch")
    result = copy.deepcopy(document)
    elements = result["elements"]
    by_id = {element["id"]: element for element in elements}
    applied, hints, indexes = [], {}, []
    for index, op in enumerate(ops):
        try:
            if not isinstance(op, dict) or not isinstance(op.get("op"), str):
                raise _Invalid('an operation is a JSON object with "op"')
            if op["op"] in _HINT_HANDLERS:
                _HINT_HANDLERS[op["op"]](op, hints)
            elif op["op"] in _DOCUMENT_HANDLERS:
                applied.append(_DOCUMENT_HANDLERS[op["op"]](op, elements, by_id))
                indexes.append(index)
            elif op["op"] == "set_engine_data":
                applied.append(_op_set_engine_data(op, result))
                indexes.append(index)
            else:
                raise _Invalid(f"unknown op {op['op'][:40]!r}: use create, update, delete, connect, "
                               "set_engine_data, select or set_viewport")
        except _Invalid as exc:
            raise CanvasRefused("invalid_op", str(exc), index=index) from None
        except CanvasRefused as refused:
            refused.data.setdefault("index", index)
            raise
    if applied:
        _check_size(result)
    return Applied(result, applied, hints, indexes)


# ── what changed, and what a text-only client is told ────────────────────────────────────────

def changed_ids(before: dict | None, after: dict) -> list[str]:
    """Ids created, changed or deleted between two documents, at most ``CANVAS_MAX_CHANGED_IDS``. With no
    *before* (a revision no longer kept) every current id counts as changed."""
    now = {element["id"]: element for element in after.get("elements", [])}
    if before is None:
        return list(now)[:CANVAS_MAX_CHANGED_IDS]
    was = {element["id"]: element for element in before.get("elements", [])}
    changed = [key for key, element in now.items() if was.get(key) != element]
    changed += [key for key in was if key not in now]
    return changed[:CANVAS_MAX_CHANGED_IDS]


_PLURALS = {"node": "nodes", "note": "notes", "image": "images", "group": "groups", "card": "cards", "edge": "edges"}


def summary(title: str, document: dict) -> str:
    """A short plain-text account of a canvas: what a client that cannot draw it shows."""
    elements = document.get("elements", [])
    if not elements:
        return f"Canvas \"{title}\": empty."
    counts: dict[str, int] = {}
    for element in elements:
        kind = element["kind"] if element["kind"] in KNOWN_KINDS else "other"
        counts[kind] = counts.get(kind, 0) + 1
    parts = [f"{counts[kind]} {_PLURALS[kind] if counts[kind] != 1 else kind}" for kind in KNOWN_KINDS if kind in counts]
    if "other" in counts:
        parts.append(f"{counts['other']} other")
    labels = [" ".join(element["label"].split())[:60] for element in elements
              if element["kind"] != "edge" and element.get("label", "").strip()][:10]
    text = f"Canvas \"{title}\": {', '.join(parts)}."
    return f"{text} Labels: {'; '.join(labels)}." if labels else text
