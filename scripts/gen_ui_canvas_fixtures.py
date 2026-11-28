"""The canvas part of the UI-surface golden fixtures (docs/ui-surfaces.md, part "Canvas"), rendered into
``tests/fixtures/ui_surfaces/canvas/`` by ``scripts/gen_ui_surface_fixtures.py`` (which also writes the
manifest and runs ``--check``). Everything is computed by the ``ui_surfaces`` package: the documents by
``canvas.apply_ops``, the refusals by the code that raises them.
"""

from __future__ import annotations

import base64
import copy

from ui_surfaces import actions, canvas, limits, selection
from ui_surfaces.envelope import CANVAS_ACTIONS, Surface

SESSION = "ui-7f3a9c21"
SURFACE_ID = "s_c4a11e5d7b20"
CREATED, UPDATED = "2026-11-28T09:00:00Z", "2026-11-28T09:14:03Z"
READ_AT = "2026-11-28T09:14:03Z"
# A real 1x1 PNG, so a client test can decode it.
PNG_1X1 = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNkYPhfDwAChwGA60e6kgAAAABJRU5ErkJggg==")
IMAGE_ID = "img_5f1c2a9b8e3d4c70"

ALL_KINDS = {"schema": 1, "elements": [
    {"id": "backend", "kind": "group", "label": "Backend", "x": 0, "y": 0, "w": 520, "h": 320},
    {"id": "api", "kind": "node", "label": "API", "x": 40, "y": 60, "w": 160, "h": 60, "parent": "backend",
     "tone": "ok", "shape": "box", "data": {"owner": "ryder", "tags": ["v2"]}},
    {"id": "db", "kind": "node", "label": "Database", "x": 300, "y": 60, "w": 160, "h": 60, "parent": "backend",
     "shape": "pill"},
    {"id": "decide", "kind": "node", "label": "Cache?", "x": 170, "y": 200, "w": 120, "h": 80, "parent": "backend",
     "tone": "warn", "shape": "diamond"},
    {"id": "todo", "kind": "note", "label": "Ask about rate limits", "x": 560, "y": 40, "w": 180, "h": 90, "tone": "info"},
    {"id": "shot", "kind": "image", "label": "Dashboard", "x": 560, "y": 160, "w": 240, "h": 160,
     "image_id": IMAGE_ID, "alt": "A screenshot of the dashboard"},
    {"id": "shot_pin", "kind": "note", "label": "This number is wrong", "x": 700, "y": 180, "w": 140, "h": 60,
     "parent": "shot", "tone": "bad"},
    {"id": "thread_a", "kind": "card", "label": "", "x": 40, "y": 360, "w": 220, "h": 110,
     "ref": {"kind": "thread", "id": "sa-0-1a2b3c4d"}},
    {"id": "bead_a", "kind": "card", "label": "", "x": 280, "y": 360, "w": 220, "h": 110,
     "ref": {"kind": "bead", "id": "hermes-a1b2"}},
    {"id": "session_a", "kind": "card", "label": "", "x": 520, "y": 360, "w": 220, "h": 110,
     "ref": {"kind": "session", "id": "20261127_101500_abc123"}},
    {"id": "file_a", "kind": "card", "label": "", "x": 760, "y": 360, "w": 220, "h": 110,
     "ref": {"kind": "artifact", "id": "docs/report.md"}},
    {"id": "gone_a", "kind": "card", "label": "", "x": 1000, "y": 360, "w": 220, "h": 110,
     "ref": {"kind": "thread", "id": "sa-9-deadbeef"}},
    {"id": "reads", "kind": "edge", "label": "reads", "source": "api", "target": "db"},
    {"id": "maybe", "kind": "edge", "label": "", "source": "api", "target": "decide", "directed": False},
    {"id": "scribble", "kind": "stroke", "label": "", "points": [[10, 10], [14.5, 22], [30, 8]], "width": 2.5,
     "color": "primary", "future_field": {"nested": [1, None, {"k": "v"}]}},
], "engine_data": {"engine": "another-engine", "version": "7.1", "data": {"layout": {"api": {"z": 3}}, "grid": 8}}}

FACTS = {
    "thread_a": {"title": "Fix the model picker", "status": "running", "detail": "Last tool: terminal",
                 "read_at": READ_AT, "stale": False},
    "bead_a": {"title": "Ship the canvas", "status": "waiting", "detail": "blocked, task, P1",
               "read_at": READ_AT, "stale": False},
    "session_a": {"title": "Budget review", "status": "closed", "detail": "42 messages",
                  "read_at": READ_AT, "stale": False},
    "file_a": {"title": "report.md", "status": "open", "detail": "12.4 kB, modified 2026-11-28T08:51:20Z",
               "read_at": "2026-11-28T09:02:11Z", "stale": True},
    "gone_a": {"stale": True, "status": "unknown"},
}


def _surface(document: dict, revision: int = 1, *, fallback: str | None = None) -> Surface:
    return Surface(
        surface_id=SURFACE_ID, conversation_id="20261128_080000_a1b2c3", name="release_plan",
        renderer=canvas.RENDERER, renderer_version=canvas.VERSION, catalog_id=None, revision=revision,
        title="Release plan", fallback_text=fallback or canvas.summary("Release plan", document), status="ready",
        actions=CANVAS_ACTIONS, payload={"document": document}, created_at=CREATED,
        updated_at=UPDATED if revision > 1 else CREATED, message_id=1907)


def _envelope(document: dict, revision: int = 1, facts: dict | None = None, **kw) -> dict:
    envelope = _surface(document, revision, **kw).envelope()
    envelope["payload"] = {**envelope["payload"], "facts": facts or {}}
    return envelope


def _event(kind: str, payload: dict) -> dict:
    return {"jsonrpc": "2.0", "method": "event", "params": {"type": kind, "session_id": SESSION, "payload": payload}}


def _patch(base: int, ops: list, before: dict, after: dict, *, was: str = "Release plan",
           title: str = "Release plan") -> dict:
    """A canvas ``ui.surface.patch``: the operations, the time, and the title and fallback text when the
    edit changed them (the fallback is the summary the gateway writes when an edit gives none)."""
    patch = {"surface_id": SURFACE_ID, "base_revision": base, "revision": base + 1, "ops": ops, "updated_at": UPDATED}
    if title != was:
        patch["title"] = title
    if canvas.summary(title, after) != canvas.summary(was, before):
        patch["fallback_text"] = canvas.summary(title, after)
    return patch


def _apply_request(ops: list, base_revision: int, request_id: str, rid: int = 51) -> dict:
    return {"jsonrpc": "2.0", "id": rid, "method": "ui.canvas.apply", "params": {
        "session_id": SESSION, "surface_id": SURFACE_ID, "base_revision": base_revision, "request_id": request_id,
        "ops": ops}}


def _error(refused: canvas.CanvasRefused, rid: int = 51) -> dict:
    return {"jsonrpc": "2.0", "id": rid, "error": {"code": refused.code, "message": refused.message,
                                                   "data": refused.data}}


def _refusal_of(document: dict, ops: list) -> canvas.CanvasRefused:
    try:
        canvas.apply_ops(document, ops)
    except canvas.CanvasRefused as refused:
        return refused
    raise SystemExit("a fixture batch was expected to be refused")


def _node(element_id: str, label: str, x: int, y: int, **over) -> dict:
    return {"id": element_id, "kind": "node", "label": label, "x": x, "y": y, "w": 160, "h": 60, **over}


def _sequence() -> dict:
    document = canvas.apply_ops(canvas.empty_document(), [
        {"op": "create", "element": _node("plan", "Plan", 0, 0)},
        {"op": "create", "element": _node("build", "Build", 220, 0)},
        {"op": "connect", "id": "e_plan_build", "source": "plan", "target": "build", "label": "then"}]).document
    start, revision, steps, events = copy.deepcopy(document), 1, [], []
    batches = [
        ("app", "The owner adds a group and a node inside it, and links it. `create` without a label is stored "
                "with an empty one, and the patch carries the element as stored.",
         [{"op": "create", "element": {"id": "release", "kind": "group", "label": "Release", "x": 420, "y": -40,
                                       "w": 400, "h": 220}},
          {"op": "create", "element": {"id": "ship", "kind": "node", "x": 460, "y": 20, "w": 160, "h": 60,
                                       "parent": "release"}},
          {"op": "connect", "id": "e_build_ship", "source": "build", "target": "ship"}]),
        ("agent", "The agent relabels, recolours and moves; a null removes an optional field (`tone` here; "
                  "`label` and the geometry are not optional).",
         [{"op": "update", "id": "ship", "patch": {"label": "Ship", "tone": "ok", "shape": "pill"}},
          {"op": "update", "id": "e_plan_build", "patch": {"label": "", "directed": False}},
          {"op": "update", "id": "plan", "patch": {"x": -40, "data": {"owner": "ryder"}}},
          {"op": "update", "id": "ship", "patch": {"shape": None}}]),
        ("app", "Hints only: the revision does not move, no patch is sent, and the hint goes to every client.",
         [{"op": "select", "ids": ["ship", "build"]}, {"op": "set_viewport", "x": 380, "y": -60, "zoom": 1.25}]),
        ("app", "Deleting `build` also deletes both edges that touch it. One document operation and one hint in "
                "the same batch: the patch carries the operation, the hint is sent apart.",
         [{"op": "delete", "id": "build"}, {"op": "select", "ids": ["plan"]}]),
        ("agent", "Deleting the group clears `parent` on its child; the child stays.",
         [{"op": "delete", "id": "release"}]),
        ("app", "A move changes no label and no count, so the summary stands: the patch carries `updated_at` "
                "and no `fallback_text`.",
         [{"op": "update", "id": "ship", "patch": {"x": 480}}]),
        ("agent", "The agent renames the canvas in the call that edits it (`title` beside `ops`): the patch "
                  "carries the new `title`, and the `fallback_text` that names it.",
         [{"op": "update", "id": "plan", "patch": {"tone": "info"}}], "Release plan v2"),
    ]
    title = "Release plan"
    for number, (origin, comment, ops, *renamed) in enumerate(batches, start=1):
        applied = canvas.apply_ops(document, ops)
        step_events, was, title = [], title, (renamed[0] if renamed else title)
        if applied.ops:
            step_events.append(_event("ui.surface.patch", _patch(
                revision, applied.ops, document, applied.document, was=was, title=title)))
        if applied.hints:
            step_events.append(_event("ui.canvas.hint", {"surface_id": SURFACE_ID, **applied.hints}))
        base, revision, document = revision, revision + (1 if applied.ops else 0), applied.document
        step = {"_comment": comment, "origin": origin, "ops": ops, "base_revision": base, "events": step_events,
                "revision_after": revision, "document_after": copy.deepcopy(document),
                "fallback_text_after": canvas.summary(title, document) if applied.ops else None}
        if origin == "app":
            step["request"] = _apply_request(ops, base, f"7d0c3f52-0000-4000-8000-00000000000{number}")
            step["response"] = {"jsonrpc": "2.0", "id": 51, "result": {"revision": revision}}
        else:
            step["tool_args"] = {"surface": "release_plan", "base_revision": base, "ops": ops,
                                 **({"title": title} if renamed else {})}
        steps.append(step)
        events += step_events
    return {
        "_comment": "A canvas edited in turn by the app (ui.canvas.apply) and the agent (canvas_edit), on one "
                    "revision line. Each step gives the batch, the events every client of the session receives "
                    "(the sender too), and the document afterwards. `events` is every event in order. In a "
                    "tool call `ops` travels as a JSON string; it is shown parsed here. When a step changes "
                    "the document and gives no fallback_text, the stored one becomes `fallback_text_after`. A "
                    "patch carries `updated_at`, and `fallback_text` and `title` when the edit changed them, "
                    "so a client that applies it needs no read.",
        "session_id": SESSION, "surface_id": SURFACE_ID,
        "start": {"revision": 1, "document": start, "fallback_text": canvas.summary("Release plan", start)},
        "steps": steps, "events": events,
        "end": {"revision": revision, "document": document, "title": title}}


def _conflict() -> dict:
    from tools.canvas_edit_tool import _refusal
    base = canvas.apply_ops(canvas.empty_document(), [
        {"op": "create", "element": _node("plan", "Plan", 0, 0)},
        {"op": "create", "element": _node("build", "Build", 220, 0)},
        {"op": "connect", "id": "e1", "source": "plan", "target": "build"}]).document
    owner_ops = [{"op": "update", "id": "plan", "patch": {"label": "Plan (owner's wording)", "x": 300}},
                 {"op": "delete", "id": "build"}, {"op": "create", "element": _node("test", "Test", 220, 120)}]
    current = canvas.apply_ops(base, owner_ops).document
    agent_ops = [{"op": "update", "id": "plan", "patch": {"label": "Planning"}}]
    refused = canvas.CanvasRefused("stale_revision", revision=2, changed=canvas.changed_ids(base, current))
    retry = canvas.apply_ops(current, [{"op": "update", "id": "plan", "patch": {"tone": "info"}}])
    import json
    return {
        "_comment": "The owner edited after the agent's base. The agent's batch (base_revision 1) is refused "
                    "with the current revision and the ids changed since revision 1 (created, changed and "
                    "deleted; at most 50; every current id when revision 1 is no longer kept). Nothing is "
                    "applied and the owner's edit stands. The app gets the same refusal from ui.canvas.apply "
                    "as a JSON-RPC error. The agent then retries on revision 2.",
        "session_id": SESSION, "surface_id": SURFACE_ID,
        "base": {"revision": 1, "document": base},
        "owner_edit": {"request": _apply_request(owner_ops, 1, "7d0c3f52-0000-4000-8000-0000000000a1"),
                       "response": {"jsonrpc": "2.0", "id": 51, "result": {"revision": 2}}},
        "current": {"revision": 2, "document": current},
        "agent_call": {"tool": "canvas_edit",
                       "tool_args": {"surface": "release_plan", "base_revision": 1, "ops": json.dumps(agent_ops)},
                       "tool_result": json.loads(_refusal(refused, lambda: current["elements"]))},
        "request": _apply_request(agent_ops, 1, "7d0c3f52-0000-4000-8000-0000000000a2"),
        "response": _error(refused),
        "expect": {"revision": 2, "document": current, "events": []},
        "retry": {"tool_args": {"surface": "release_plan", "base_revision": 2,
                                "ops": json.dumps([{"op": "update", "id": "plan", "patch": {"tone": "info"}}])},
                  "revision_after": 3, "document_after": retry.document}}


def _refusals() -> dict:
    document = canvas.apply_ops(canvas.empty_document(), [
        {"op": "create", "element": _node("plan", "Plan", 0, 0)},
        {"op": "create", "element": _node("build", "Build", 220, 0)}]).document
    cases = [
        ("unknown_element", "An operation names an id the canvas does not have (also an edge end or a parent).",
         [{"op": "update", "id": "plan", "patch": {"x": 10}}, {"op": "delete", "id": "nope"}]),
        ("duplicate_element", "A create or connect reuses an id.",
         [{"op": "create", "element": _node("plan", "Again", 0, 0)}]),
        ("invalid_op", "An operation is malformed: `index` is its place in the batch, `message` says why.",
         [{"op": "create", "element": _node("ok", "Fine", 0, 0)},
          {"op": "create", "element": {"id": "bad", "kind": "node", "label": "No size", "x": 0, "y": 0}}]),
        ("invalid_op", "A patch may not change id or kind.", [{"op": "update", "id": "plan", "patch": {"kind": "note"}}]),
        ("invalid_op", "An op this gateway does not know.", [{"op": "duplicate", "id": "plan"}]),
        ("limit_exceeded", "More than 200 operations in one batch.", [{"op": "select", "ids": []}] * 201),
    ]
    out = []
    for number, (reason, comment, ops) in enumerate(cases):
        refused = _refusal_of(document, ops)
        if refused.reason != reason:
            raise SystemExit(f"canvas refusal fixture {number}: refused as {refused.reason}, expected {reason}")
        out.append({"_comment": comment, "reason": reason,
                    "request": _apply_request(ops, 1, f"7d0c3f52-0000-4000-8000-0000000000b{number}"),
                    "response": _error(refused), "expect": {"revision": 1, "events": []}})
    unknown = canvas.CanvasRefused("unknown_surface")
    out.append({"_comment": "Any surface_id that is not a canvas of this session: missing, another session's, "
                            "a surface of another renderer, or a removed one. All answer alike.",
                "reason": "unknown_surface",
                "request": {**_apply_request([{"op": "delete", "id": "plan"}], 1, "7d0c3f52-0000-4000-8000-0000000000c0"),
                            "params": {"session_id": SESSION, "surface_id": "s_000000000000", "base_revision": 1,
                                       "request_id": "7d0c3f52-0000-4000-8000-0000000000c0",
                                       "ops": [{"op": "delete", "id": "plan"}]}},
                "response": _error(unknown), "expect": {"events": []}})
    return {"_comment": "One ui.canvas.apply refusal per reason (stale_revision is in canvas/conflict.json). "
                        "Every case is applied to `document` at revision 1 and leaves it unchanged. Switch on "
                        "error.data.reason; the code only groups them.",
            "session_id": SESSION, "surface_id": SURFACE_ID, "revision": 1, "document": document, "cases": out}


def _limits() -> dict:
    return {"_comment": "The canvas limits. `limit` in a limit_exceeded refusal is one of these names; `max` is "
                        "its value. Label and data limits are refused as invalid_op.",
            "limits": limits.CANVAS_LIMITS,
            "other": {"label characters": limits.CANVAS_MAX_LABEL_CHARS, "data bytes": limits.CANVAS_MAX_DATA_BYTES,
                      "changed ids in a stale_revision refusal": limits.CANVAS_MAX_CHANGED_IDS,
                      "element id": limits.ELEMENT_ID_RE.pattern, "image id": limits.IMAGE_ID_RE.pattern},
            "refusals": {name: canvas.limit_exceeded(name).data for name in limits.CANVAS_LIMITS}}


def _images() -> dict:
    from ui_surfaces.canvas_images import ImageStore, sniff
    import hashlib
    encoded = base64.b64encode(PNG_1X1).decode("ascii")
    image_id = "img_" + hashlib.sha256(PNG_1X1).hexdigest()[:16]
    stored = {"image_id": image_id, "content_type": sniff(PNG_1X1), "bytes": len(PNG_1X1)}
    svg = b'<svg xmlns="http://www.w3.org/2000/svg" width="1" height="1"/>'
    del ImageStore
    return {
        "_comment": "Image storage over JSON-RPC. put takes base64 and returns the id to place in an image "
                    "element; the type is read from the bytes (png, jpeg or webp), never from a name or a "
                    "declared type, and an id is `img_` plus 16 hex digits of the content's SHA-256, so the "
                    "same bytes give the same id. get returns the bytes with that type. Both are scoped to "
                    "the session and the canvas together.",
        "session_id": SESSION, "surface_id": SURFACE_ID,
        "put": {"request": {"jsonrpc": "2.0", "id": 61, "method": "ui.canvas.image.put", "params": {
                    "session_id": SESSION, "surface_id": SURFACE_ID, "data_base64": encoded}},
                "response": {"jsonrpc": "2.0", "id": 61, "result": stored}},
        "get": {"request": {"jsonrpc": "2.0", "id": 62, "method": "ui.canvas.image.get", "params": {
                    "session_id": SESSION, "surface_id": SURFACE_ID, "image_id": image_id}},
                "response": {"jsonrpc": "2.0", "id": 62, "result": {**stored, "data_base64": encoded}}},
        "place": {"op": "create", "element": {"id": "shot", "kind": "image", "label": "Dashboard", "x": 0, "y": 0,
                                              "w": 240, "h": 160, "image_id": image_id, "alt": "A screenshot"}},
        "refused": [
            {"_comment": "An SVG, whatever the client calls it.",
             "data_base64": base64.b64encode(svg).decode("ascii"),
             "error": _error(canvas.limit_exceeded("image types"), 61)["error"]},
            {"_comment": "More than 5242880 bytes once decoded (payload not shown).",
             "error": _error(canvas.limit_exceeded("image bytes"), 61)["error"]},
            {"_comment": "A twenty-first image on one canvas.",
             "error": _error(canvas.limit_exceeded("images per canvas"), 61)["error"]},
            {"_comment": "get for an id this canvas does not store.",
             "error": _error(canvas.CanvasRefused("unknown_image"), 62)["error"]},
            {"_comment": "put or get naming a canvas of another session.",
             "error": _error(canvas.CanvasRefused("unknown_surface"), 62)["error"]}]}


def _facts() -> dict:
    document = canvas.check_document(copy.deepcopy(ALL_KINDS))
    envelope = _envelope(document, 6, FACTS, fallback="The release plan: backend, a dashboard screenshot and four "
                                                      "live cards.")
    done = {**FACTS["thread_a"], "status": "done", "detail": "All green", "read_at": "2026-11-28T09:20:41Z"}
    return {
        "_comment": "Facts for live cards. `facts` maps a card's element id to a reading of what its ref points "
                    "at. They come only from the gateway: in ui.surface.get (payload.facts), in "
                    "ui.surface.snapshot, in the ui.canvas.watch result, and as partial ui.canvas.facts events "
                    "while the canvas is watched. They are never stored, never part of the document, and "
                    "never change the revision. file_a is stale with its last good reading; gone_a was never "
                    "read. A card with no entry is drawn as stale.",
        "session_id": SESSION, "surface_id": SURFACE_ID,
        "status_values": ["running", "waiting", "done", "failed", "open", "closed", "unknown"],
        "status_by_ref_kind": {
            "thread": {"running": "a live thread", "waiting": "it asked a question and waits for the answer",
                       "done": "it finished with status completed",
                       "failed": "it finished failed, interrupted, error or timeout"},
            "bead": {"open": "open", "running": "in_progress or hooked", "waiting": "blocked or deferred",
                     "closed": "closed", "unknown": "any other Beads status (not stale)"},
            "session": {"running": "a live session of it is mid-turn", "open": "not ended", "closed": "ended"},
            "artifact": {"open": "the file or folder exists inside the allowed roots"}},
        "get_result": {"surface": envelope},
        "watch": {"request": {"jsonrpc": "2.0", "id": 71, "method": "ui.canvas.watch",
                              "params": {"session_id": SESSION, "surface_id": SURFACE_ID}},
                  "response": {"jsonrpc": "2.0", "id": 71, "result": {
                      "surface_id": SURFACE_ID, "revision": 6, "facts": FACTS, "refresh_seconds": 15.0}}},
        "events": [_event("ui.canvas.facts", {"surface_id": SURFACE_ID, "facts": {"thread_a": done}})],
        "expect": {"revision": 6, "facts": {**FACTS, "thread_a": done}}}


def _engine_data() -> dict:
    """``set_engine_data``: a page saves, replaces and removes its engine's private block."""
    document = canvas.apply_ops(canvas.empty_document(), [
        {"op": "create", "element": _node("plan", "Plan", 0, 0)},
        {"op": "create", "element": _node("build", "Build", 220, 0)}]).document
    start, revision, steps, events = copy.deepcopy(document), 1, [], []
    first = {"engine": "page-engine", "version": "2.4",
             "data": {"order": ["build", "plan"], "viewport": {"x": -12.5, "y": 0, "zoom": 0.75}, "snap": None}}
    batches = [
        ("The page saves its layout hints. The block is stored and returned as it came: key order, numbers "
         "and nulls included.", [{"op": "set_engine_data", "engine_data": first}]),
        ("It replaces the block whole (there is no partial update), in a batch with an ordinary edit.",
         [{"op": "update", "id": "plan", "patch": {"x": 40}},
          {"op": "set_engine_data", "engine_data": {**first, "data": {"order": ["plan", "build"]}}}]),
        ("`null` removes the block from the document.", [{"op": "set_engine_data", "engine_data": None}]),
    ]
    for index, (comment, ops) in enumerate(batches):
        applied = canvas.apply_ops(document, ops)
        patch = _patch(revision, applied.ops, document, applied.document, was="Plan", title="Plan")
        steps.append({"_comment": comment, "request": _apply_request(ops, revision, f"req-engine-{index + 1}"),
                      "response": {"jsonrpc": "2.0", "id": 51, "result": {"revision": revision + 1}},
                      "event": _event("ui.surface.patch", patch), "document_after": applied.document})
        events.append(_event("ui.surface.patch", patch))
        document, revision = applied.document, revision + 1
    bad = [{"op": "set_engine_data", "engine_data": ["not", "an", "object"]}]
    return {
        "_comment": "The one operation that writes `engine_data`: {\"op\": \"set_engine_data\", \"engine_data\": "
                    "{...} | null}. It is a document operation like the others: it needs the current "
                    "base_revision, raises the revision, is sent to every client as a ui.surface.patch whose "
                    "`ops` carry it unchanged, and counts toward the document byte limit. The gateway checks "
                    "only that the value is a JSON object (or null) and never reads it. A client that does not "
                    "recognise `engine_data.engine` keeps the block and does not send this operation.",
        "session_id": SESSION, "surface_id": SURFACE_ID,
        "start": {"revision": 1, "document": start, "fallback_text": canvas.summary("Plan", start)},
        "steps": steps, "events": events,
        "refused": {"request": _apply_request(bad, revision, "req-engine-bad"),
                    "response": _error(_refusal_of(document, bad))},
        "expect": {"revision": revision, "document": document}}


def _actions(document: dict) -> dict:
    """``ui.surface.action`` on a canvas: the two actions every canvas offers on one of its elements."""
    surface = _surface(document, 6)

    def request(action: str, context: dict, request_id: str) -> dict:
        return {"jsonrpc": "2.0", "id": 61, "method": "ui.surface.action", "params": {
            "session_id": SESSION, "surface_id": SURFACE_ID, "revision": 6, "action": action,
            "request_id": request_id, "context": context}}

    def accepted(comment: str, action: str, context: dict, request_id: str) -> dict:
        element = actions.canvas_element(surface, context)
        lines = actions.canvas_action_lines(action, element, FACTS.get(element["id"]))
        return {"_comment": comment, "request": request(action, context, request_id),
                "response": {"jsonrpc": "2.0", "id": 61, "result": {
                    "kind": "follow_up", "revision": 6, "turn_id": "5d3c1f0a9b8e4c7d8a6f2e1b0c9d8e7f",
                    "queued": False}},
                "hidden_turn": {"display_kind": "hidden",
                                "text": actions.follow_up_text(surface, action, context, lines)}}

    missing = actions.ActionRefused("unknown_element", id="nope")
    return {
        "_comment": "A canvas envelope's `actions` is always [\"ask_about\", \"start_thread\"]. Each is taken on "
                    "one element: context is {\"element_id\": \"<id>\", \"label\": \"<string>\"} (`label` may be "
                    "left out; no other key is accepted). Like every follow-up the action becomes a hidden user "
                    "turn and runs nothing. After the four lines every surface action has, the gateway adds the "
                    "element as it stores it (the label in the block is the stored one, as a JSON string, not "
                    "the client's), for a card its `ref` and the facts read at that moment, and one `request` "
                    "line. The checks of ui.surface.action run first, in their order; then a malformed "
                    "context answers 4000 and an id the document does not hold answers unknown_element.",
        "session_id": SESSION, "envelope_actions": list(surface.actions),
        "document": document, "facts": FACTS,
        "ask_about": accepted(
            "Ask the agent about a node.", "ask_about", {"element_id": "api", "label": "API"},
            "5a1d7c30-0000-4000-8000-0000000000b1"),
        "start_thread": accepted(
            "Ask the agent to start background work for a live card. In coordinator mode the agent hands it to "
            "a background thread (delegate_task); the gateway itself starts nothing.", "start_thread",
            {"element_id": "thread_a", "label": "Fix the model picker"}, "5a1d7c30-0000-4000-8000-0000000000b2"),
        "refused_unknown_element": {
            "request": request("ask_about", {"element_id": "nope", "label": "Gone"},
                               "5a1d7c30-0000-4000-8000-0000000000b3"),
            "response": {"jsonrpc": "2.0", "id": 61, "error": {
                "code": missing.code, "message": missing.message, "data": missing.data}}},
        "refused_malformed_context": {
            "request": request("ask_about", {"element": "api"}, "5a1d7c30-0000-4000-8000-0000000000b4"),
            "response": {"jsonrpc": "2.0", "id": 61, "error": {
                "code": 4000, "message": 'context must be {"element_id": "<id>", "label": "<string>"}'}}}}


def _create() -> dict:
    """``ui.canvas.create``: the app makes an empty canvas."""
    from ui_surfaces import canvas_service
    surface = Surface(
        surface_id="s_e7a90b3c11d4", conversation_id="20261128_080000_a1b2c3", name="canvas_1",
        renderer=canvas.RENDERER, renderer_version=canvas.VERSION, catalog_id=None, revision=1, title="Trip plan",
        fallback_text=canvas_service.EMPTY_FALLBACK, status="ready", actions=CANVAS_ACTIONS,
        payload={"document": canvas.empty_document()}, created_at=UPDATED, updated_at=UPDATED, message_id=1912)
    envelope = {**surface.envelope(), "payload": {"document": canvas.empty_document(), "facts": {}}}
    request = {"jsonrpc": "2.0", "id": 81, "method": "ui.canvas.create", "params": {
        "session_id": SESSION, "title": "Trip plan", "request_id": "9e2b4a10-0000-4000-8000-0000000000c1"}}
    full = canvas.limit_exceeded("surfaces per conversation")
    return {
        "_comment": "The app creates an empty canvas: revision 1, named canvas_<n> (or `name` when that is a "
                    "valid name the conversation does not have yet), fallback text \"Empty canvas.\". The result "
                    "is the whole envelope, and every client of the session gets it as a ui.surface.snapshot. "
                    "`message_id` is there at once: the gateway writes the canvas's transcript row itself "
                    "(`history_row`, as GET /api/sessions/{id}/messages?include_compacted=true returns it). "
                    "That row is shown by display reads only: it is never part of what the model is sent, and "
                    "a read without include_compacted does not return it. The same request_id again returns "
                    "the canvas as it is now and creates nothing.",
        "session_id": SESSION, "request": request,
        "response": {"jsonrpc": "2.0", "id": 81, "result": {"surface": envelope}},
        "events": [_event("ui.surface.snapshot", {"surface": envelope})],
        "history_row": {"id": 1912, "role": canvas_service.ANCHOR_ROLE, "content": canvas_service.EMPTY_FALLBACK,
                        "display_kind": "ui_surface", "display_metadata": surface.row_metadata()},
        "repeat": {"request": request, "response": {"jsonrpc": "2.0", "id": 81, "result": {"surface": envelope}},
                   "events": []},
        "with_name": {"request": {**request, "params": {**request["params"], "name": "trip",
                                                        "request_id": "9e2b4a10-0000-4000-8000-0000000000c2"}},
                      "expect": {"name": "trip"}},
        "refused_at_the_limit": {"request": request, "response": _error(full, rid=81)},
        "refused_malformed": {"request": {**request, "params": {**request["params"], "title": ""}},
                              "response": {"jsonrpc": "2.0", "id": 81, "error": {
                                  "code": 4000, "message": "title is missing or has the wrong type"}}}}


def _selection(document: dict) -> dict:
    """``prompt.submit`` with ``surface_context``: what the user had selected when they sent a message."""
    surface = _surface(document, 6)

    def submit(context: object, text: str = "What connects these two?") -> dict:
        return {"jsonrpc": "2.0", "id": 71, "method": "prompt.submit", "params": {
            "session_id": SESSION, "text": text, "surface_context": context}}

    def case(comment: str, context: dict) -> dict:
        return {"_comment": comment, "request": submit(context),
                "model_input_prefix": selection.note(surface, selection.parse(context))}

    def refused(comment: str, context: object) -> dict:
        try:
            selection.parse(context)
        except ValueError as wrong:
            shown = context
            if isinstance(context, dict) and any(len(label) > 200 for label in context.get("labels") or []):
                shown = {**context, "labels": ["API", "<201 x 'x'>"]}
            extra = {"label_template": {"repeat": "x", "times": 201}} if shown is not context else {}
            return {"_comment": comment, "request": submit(shown), **extra, "response": {
                "jsonrpc": "2.0", "id": 71, "error": {"code": 4000, "message": f"surface_context {wrong}"}}}
        raise SystemExit("a fixture surface_context was expected to be refused")

    ok = {"surface_id": SURFACE_ID, "revision": 6, "element_ids": ["api", "db"], "labels": ["API", "Database"]}
    return {
        "_comment": "The optional `surface_context` of the legacy prompt.submit. For a canvas of the session the "
                    "model's input for that message is `model_input_prefix`, a blank line, then the text; the "
                    "stored and displayed message is the text alone. For a surface that is not a canvas of the "
                    "session the context is dropped and the message is sent as if it had none (`dropped`). A "
                    "malformed or oversize context answers 4000 and the message is not submitted (`refused`). "
                    "The canvas here is at revision 6.",
        "session_id": SESSION, "limits": {"element_ids": selection.MAX_SELECTED, "label_chars": selection.MAX_LABEL_CHARS},
        "accepted": [
            case("Two elements with the labels the app showed.", ok),
            case("Ids only.", {key: ok[key] for key in ("surface_id", "revision", "element_ids")}),
            case("The app was showing an older revision.", {**ok, "revision": 4}),
            case("Nothing selected: the message is about the canvas as a whole.",
                 {"surface_id": SURFACE_ID, "revision": 6, "element_ids": []})],
        "dropped": {"request": submit({**ok, "surface_id": "s_ffffffffffff"}),
                    "response": {"jsonrpc": "2.0", "id": 71, "result": {"status": "streaming"}},
                    "model_input_prefix": None},
        "refused": [
            refused("More than 20 element ids.", {**ok, "element_ids": [f"e{n}" for n in range(21)], "labels": None}),
            refused("A label over 200 characters (shortened here: `labels[1]` stands for 201 characters; build it "
                    "from `label_template`).", {**ok, "labels": ["API", "x" * 201]}),
            refused("Labels that do not pair with the ids.", {**ok, "labels": ["API"]}),
            refused("An unknown key.", {**ok, "selected": True}),
            refused("Not an object.", "api")]}


def build() -> dict[str, object]:
    document = canvas.check_document(copy.deepcopy(ALL_KINDS))
    envelope = _envelope(document, 6, FACTS, fallback="The release plan: backend, a dashboard screenshot and four "
                                                      "live cards.")
    return {
        "canvas/document_all_kinds.json": {
            "_comment": "A canvas surface with every element kind (node in each shape, note, image with a note "
                        "attached to it, group, one card per ref kind, directed and undirected edges), an "
                        "element kind this gateway does not know (`stroke`, with fields it does not know) and "
                        "an engine_data block of an engine it does not know. A client draws the unknown kind "
                        "as a placeholder and sends every element, field, `data` and the foreign engine_data "
                        "back untouched. payload.facts is added on the way out and is not stored. Child "
                        "coordinates are absolute.",
            "session_id": SESSION, "envelope": envelope, "get_result": {"surface": envelope},
            "expect": {"unknown_kinds": ["stroke"], "element_ids": [e["id"] for e in document["elements"]],
                       "cards": {e["id"]: e["ref"] for e in document["elements"] if e["kind"] == "card"},
                       "document_bytes": canvas.document_bytes(document),
                       "summary": canvas.summary("Release plan", document)}},
        "canvas/ops_sequence.json": _sequence(),
        "canvas/conflict.json": _conflict(),
        "canvas/refusals.json": _refusals(),
        "canvas/limits.json": _limits(),
        "canvas/images.json": _images(),
        "canvas/facts.json": _facts(),
        "canvas/engine_data.json": _engine_data(),
        "canvas/actions.json": _actions(document),
        "canvas/selection.json": _selection(document),
        "canvas/create.json": _create(),
    }
