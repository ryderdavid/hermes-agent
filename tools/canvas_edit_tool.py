#!/usr/bin/env python3
"""``canvas_edit``: create or edit a canvas the user and the agent both draw on (docs/ui-surfaces.md,
part "Canvas").

The model sends structured operations against stable element ids; the gateway applies them to the stored
document through the same path the app's own edits take (``ui_surfaces/canvas_service.py``). Toolset
``ui_canvas`` is folded in per session, only where an attached client said it draws renderer ``canvas``
(``tui_gateway/methods_surfaces.py``). Arguments are flat: ``ops`` is a JSON array as a string.
A canvas is a picture: no operation starts, stops or changes what a card refers to.
"""

import json

from tools.registry import registry, tool_error

CANVAS_EDIT_SCHEMA = {
    "name": "canvas_edit",
    "description": (
        "Create or edit a canvas: a diagram the user also edits by hand. It holds boxes, notes, images, "
        "groups, live cards and arrows. Use it for structure worth keeping and reworking (a plan, a map of "
        "work, an architecture); answer in text otherwise. A new `surface` name creates the canvas (give title "
        "and fallback_text, no base_revision). To change one, pass base_revision: the revision you last "
        "saw. If the user edited since, the call is refused and names the changed elements and the current "
        "revision: look at them and send the batch again with that revision. ops \"[]\" reads the canvas "
        "without changing it and lists every canvas of the chat: the user can create one in their app, "
        "which starts empty. A batch is all or nothing.\n\n"
        "ops is a JSON array:\n"
        '  {"op":"create","element":{"id":"api","kind":"node","label":"API","x":0,"y":0,"w":160,"h":60}}\n'
        '  {"op":"update","id":"api","patch":{"label":"API v2","x":40}}   (null removes an optional field)\n'
        '  {"op":"delete","id":"api"}   (also removes its arrows)\n'
        '  {"op":"connect","id":"e1","source":"api","target":"db","label":"reads"}\n'
        '  {"op":"select","ids":["api"]} and {"op":"set_viewport","x":0,"y":0,"zoom":1} point the user at '
        "something; they change nothing.\n"
        "Element ids: a lowercase letter, then lowercase letters, digits or underscores; you choose them and "
        "they never change. Every element except an edge has x, y, w, h (top-left origin; leave about 40 "
        "between elements) and may have parent (the id of a group). Kinds: node (tone neutral|ok|warn|bad|"
        "info, shape box|pill|diamond); note (tone); group; image (add \"image_path\": \"<local file>\" "
        "beside \"element\" in the create op and the image is stored for you; png, jpeg or webp); card with "
        'ref {"kind":"thread"|"bead"|"session"|"artifact","id":"..."}: a live card whose status the app '
        "reads from the real thread, issue, conversation or file (id: the subagent id, the issue id, the "
        "session id, or a file path). Editing or deleting a card never starts, stops or changes what it "
        "points at. Keep labels short. Leave alone any element or field you do not recognise."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "surface": {"type": "string", "description": (
                "Short identifier of the canvas in this chat: a lowercase letter, then lowercase letters, "
                "digits or underscores, at most 48 characters (for example release_plan).")},
            "ops": {"type": "string", "description": "The operations: a JSON array as a string."},
            "base_revision": {"type": "integer", "description": (
                "The canvas revision your operations are based on. Leave out when creating.")},
            "title": {"type": "string", "description": "Shown above the canvas. Required when creating."},
            "fallback_text": {"type": "string", "description": (
                "Plain text that says what the canvas shows, for a client that cannot draw it. Required "
                "when creating; when left out on an edit a short summary is written for you.")},
        },
        "required": ["surface", "ops"],
    },
}


def _arguments(args: dict) -> dict:
    """The call with ``ops`` parsed and ``base_revision`` as an integer (or absent)."""
    from ui_surfaces.canvas_service import EditRefused
    raw = args.get("ops")
    try:
        ops = json.loads(raw) if isinstance(raw, str) else raw
    except json.JSONDecodeError as exc:
        raise EditRefused("malformed_json", f"ops is not valid JSON: {exc.msg} at line {exc.lineno}, column "
                                            f"{exc.colno}.") from None
    if not isinstance(ops, list):
        raise EditRefused("malformed_json", "ops must be a JSON array of operations, as a string.")
    base = args.get("base_revision")
    if isinstance(base, str) and base.strip().lstrip("-").isdigit():
        base = int(base.strip())
    elif base == "" or isinstance(base, bool):
        base = None
    if base is not None and not isinstance(base, int):
        raise EditRefused("invalid_base_revision", "base_revision must be an integer.")
    return {**args, "ops": ops, "base_revision": base}


def _refusal(refused, envelope_reader) -> str:
    """A refusal the model can act on: what was wrong, and for a conflict what changed and where to retry."""
    data = dict(refused.data)
    reason = data.pop("reason")
    if reason == "stale_revision":
        changed, current = data.get("changed") or [], data.get("revision")
        message = (f"The canvas is at revision {current}, not the base_revision you sent: it changed since. "
                   f"Changed elements: {', '.join(changed) if changed else 'none listed'}. Their current "
                   f"state is in changed_elements. Nothing was applied. Decide whether your operations still "
                   f"fit, then call canvas_edit again with base_revision {current}.")
        elements = {e["id"]: e for e in envelope_reader()}
        data["changed_elements"] = [elements[key] for key in changed if key in elements]
        data["deleted"] = [key for key in changed if key not in elements]
    elif reason == "invalid_op":
        message = f"Operation {data.get('index', 0)} is not valid: {data.pop('message', refused.message)}. Nothing was applied."
    elif reason in ("unknown_element", "duplicate_element"):
        what = "No element has" if reason == "unknown_element" else "An element already has"
        message = f"{what} the id {data.get('id')!r} (operation {data.get('index', 0)}). Nothing was applied."
    else:
        message = f"{refused.message[:1].upper()}{refused.message[1:]}. Nothing was applied."
    return tool_error(message, reason=reason, **data)


def canvas_edit_tool(args: dict, *, task_id: str | None = None) -> str:
    """Edit through the gateway serving this session; every refusal is a tool error the model can act on."""
    from agent.delegation_context import is_delegated_child_context
    from tools.approval_context import _approval_tool_call_id
    from ui_surfaces import canvas
    from ui_surfaces.canvas_service import EditRefused
    from ui_surfaces.runtime import canvas_editor

    options = {}
    tool_call_id = _approval_tool_call_id.get() or None
    if is_delegated_child_context():
        from tools.worker_visuals import worker_destination
        destination = worker_destination(task_id)
        if destination is None or not destination[0].canvas or args.get("surface") != destination[0].canvas:
            return tool_error("A background thread may only publish to its assigned canvas in the originating chat.")
        options = {"worker_target": destination[1]}
        tool_call_id = None
    if (editor := canvas_editor()) is None:
        return tool_error("This chat cannot show a canvas. Answer in text.")
    try:
        call = _arguments(args)
        edit, envelope, viewer_can_draw = editor(call, tool_call_id, **options)
    except EditRefused as refused:
        return tool_error(refused.message, reason=refused.code)
    except canvas.CanvasRefused as refused:
        def current_elements() -> list:
            try:  # a read (no operations) of the same canvas
                _edit, now, _draws = editor({"surface": call.get("surface"), "ops": []}, None, **options)
            except (EditRefused, canvas.CanvasRefused):
                return []
            return now["payload"]["document"]["elements"]
        return _refusal(refused, current_elements)
    surface, document = edit.surface, envelope["payload"]["document"]
    out = {"surface_id": surface.surface_id, "name": surface.name, "revision": surface.revision,
           "viewer_can_draw": viewer_can_draw, "elements": len(document["elements"])}
    if edit.created or edit.ops:
        verb = "created" if edit.created else f"edited ({len(edit.ops)} operations applied)"
        note = "The user's app is drawing it." if viewer_can_draw else (
            "No attached app can draw it: the user sees only your text and the fallback text, so make sure "
            "your reply carries the content.")
        out["message"] = f"Canvas {surface.name} ({surface.surface_id}) {verb}; it is at revision {surface.revision}. {note}"
    else:
        out.update(document=document, facts=envelope["payload"].get("facts", {}), canvases=edit.canvases,
                   message=f"Canvas {surface.name} is at revision {surface.revision}; nothing was changed."
                   + (" The hints were sent." if edit.hints else ""))
    return json.dumps(out, ensure_ascii=False)


registry.register(
    name="canvas_edit", toolset="ui_canvas", schema=CANVAS_EDIT_SCHEMA,
    handler=lambda args, **kw: canvas_edit_tool(args, task_id=kw.get("task_id")), emoji="🗺️",
)
