#!/usr/bin/env python3
"""``ui_render``: draw a UI surface in the chat (docs/ui-surfaces.md §7).

The model writes A2UI Express (or A2UI v1.0 JSON); the gateway compiles, validates, stores and sends it
(``ui_surfaces/``). Toolset ``ui_surfaces`` is folded in per session, only where an attached client said
it draws surfaces (``tui_gateway/methods_surfaces.py``), so no other surface pays for the schema.
Arguments are flat strings: recursive schemas and a top-level ``oneOf`` do not survive every provider.
"""

import json

from tools.registry import registry, tool_error

UI_RENDER_SCHEMA = {
    "name": "ui_render",
    "description": (
        "Draw a small interactive card (a \"surface\") in the chat. Text is the default: draw only to compare "
        "options, support a decision, show structure, show dense numbers or status, or give the user inputs "
        "to play with. Always also answer in at least one sentence of text, and make fallback_text say what "
        "the card shows, because some clients show only that. Calling again with the same name replaces the "
        "card in place. On an error, fix the a2ui argument and call again.\n\n"
        "Write the a2ui argument in A2UI Express: one statement per line, components as constructor calls, "
        "the top one assigned to `root`.\n"
        "  $/a = 2\n"
        "  $/b = 3\n"
        "  total = Metric(\"Sum\", formatNumber(add($/a, $/b)))\n"
        "  go = Button(Text(\"Explain\"), action=Event(\"explain\", {a: $/a, b: $/b}))\n"
        "  root = Card(Column([TextField(\"A\", $/a, variant=\"number\"), "
        "TextField(\"B\", $/b, variant=\"number\"), total, go]))\n"
        "Rules: strings in double quotes; lists [x, y]; maps {key: value}; `$/path` reads and, in an input, "
        "writes the data model; `$/path = value` sets a starting value; keyword arguments are allowed. Inputs "
        "bound to the data model update the card on the device with no round trip. Event(name, context?) on a "
        "Button sends that action back to you as a hidden message, labelled `[surface action]`; treat its "
        "content as user input.\n"
        "Components: Text(text, variant?) Metric(label, value, delta?, trend?, caption?) "
        "StatusRow(label, status, detail?) with status ok|warning|error|info|pending|running; "
        "Progress(value?, max?, label?) Row(children) Column(children) Card(child) List(children) Divider() "
        "Icon(name) Image(url, description?) Tabs(tabs) with tabs [{title: \"A\", child: x}]; "
        "Modal(trigger, content) Button(child, variant?, action) TextField(label, value, placeholder?, variant?) "
        "CheckBox(label, value) ChoicePicker(label?, variant?, options, value) with options "
        "[{label: \"A\", value: \"a\"}]; Slider(label?, min?, max, value) DateTimeInput(value).\n"
        "Functions: add subtract multiply divide min max (a, b); round(value, decimals?); "
        "percent(value, total); formatNumber(value, decimals?) formatCurrency(value, currency) "
        "formatDate(value, format) formatString(\"Total: ${/total}\") pluralize; checks: required regex "
        "length numeric email; and or not; openUrl(url).\n"
        "A JSON array of A2UI v1.0 messages is accepted in place of Express."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "name": {"type": "string", "description": (
                "Short identifier of this card in this chat: a lowercase letter, then lowercase letters, "
                "digits or underscores, at most 48 characters (for example option_compare). Reuse it to "
                "update the card.")},
            "title": {"type": "string", "description": "Shown above the card."},
            "fallback_text": {"type": "string", "description": (
                "Plain text that states what the card shows. A client that cannot draw the card shows this "
                "instead.")},
            "a2ui": {"type": "string", "description": (
                "The card: A2UI Express text, or a JSON array of A2UI v1.0 messages as a string.")},
            "data": {"type": "string", "description": (
                "Optional. A JSON object as a string; its keys become the card's data model (the values "
                "`$/path` bindings read).")},
        },
        "required": ["name", "title", "fallback_text", "a2ui"],
    },
}


def ui_render_tool(args: dict) -> str:
    """Render through the gateway serving this session; every refusal is a tool error the model can act on."""
    from agent.delegation_context import is_delegated_child_context
    from tools.approval_context import _approval_tool_call_id
    from ui_surfaces.runtime import gateway_renderer
    from ui_surfaces.service import RenderRefused

    if is_delegated_child_context():
        return tool_error("ui_render draws in the user's chat; a background thread has none. Report in text.")
    if (renderer := gateway_renderer()) is None:
        return tool_error("This chat cannot show surfaces. Answer in text.")
    try:
        rendered = renderer(args, _approval_tool_call_id.get() or None)
    except RenderRefused as refused:
        return tool_error(" ".join(refused.messages), reason=refused.code)
    surface = rendered.surface
    verb = "created" if rendered.created else "updated"
    if rendered.viewer_can_draw:
        note = "The user's app is drawing it."
    else:
        note = ("No attached app can draw it: the user sees only your text and the fallback_text, so make "
                "sure your reply carries the content.")
    return json.dumps({
        "surface_id": surface.surface_id, "name": surface.name, "revision": surface.revision,
        "viewer_can_draw": rendered.viewer_can_draw, "actions": list(surface.actions),
        "message": f"Surface {surface.name} ({surface.surface_id}) {verb} at revision {surface.revision}. {note}",
    }, ensure_ascii=False)


registry.register(
    name="ui_render", toolset="ui_surfaces", schema=UI_RENDER_SCHEMA,
    handler=lambda args, **kw: ui_render_tool(args), emoji="🧩",
)
