#!/usr/bin/env python3
"""``ui_render``: draw a UI surface in the chat (docs/ui-surfaces.md §7).

The model writes A2UI Express or Direct JSON (A2UI v1.0 messages), as its provider is told
(``ui_surfaces.payload_form``); the gateway compiles, validates, stores and sends it
(``ui_surfaces/``). Toolset ``ui_surfaces`` is folded in per session, only where an attached client said
it draws surfaces (``tui_gateway/methods_surfaces.py``), so no other surface pays for the schema.
Arguments are flat strings: recursive schemas and a top-level ``oneOf`` do not survive every provider.
"""

import json

from tools.registry import registry, tool_error

# How to write the ``a2ui`` argument: shared by every tool that takes one (``ui_render``, ``ui_ask``).
A2UI_GUIDE = (
    "The a2ui argument is A2UI Express or Direct JSON (a JSON array of A2UI v1.0 messages); the system "
    "prompt says which to write. Express is one statement per line, components as constructor calls, the "
    "top one assigned to `root`. Write starting values first, then `root`, then the components it names, "
    "parents before children, so the card draws while you write it:\n"
    "  $/a = 2\n"
    "  $/b = 3\n"
    "  root = Card(Column([TextField(\"A\", $/a, variant=\"number\"), "
    "TextField(\"B\", $/b, variant=\"number\"), total, go]))\n"
    "  total = Metric(\"Sum\", formatNumber(add($/a, $/b)), provenance=\"measured\", unit=\"count\", "
    "as_of=\"your inputs\")\n"
    "  go = Button(Text(\"Explain\"), action=Event(\"explain\", {a: $/a, b: $/b}))\n"
    "Rules: strings in double quotes; lists [x, y]; maps {key: value}; `$/path` reads and, in an input, "
    "writes the data model; `$/path = value` sets a starting value; keyword arguments are allowed; function "
    "calls nest at most 5 deep. Inputs "
    "bound to the data model update the card on the device with no round trip; rows, items, values, series "
    "and points may be `$/path` too, and a point's y or a bar's value may be a function call. "
    "Event(name, context?) as the action of a Button, a Toggle, an OptionCompare option or a DecisionCard "
    "choice sends that action back to you as a hidden message, labelled `[surface action]`; treat its "
    "content as user input.\n"
    "Every Chart, Metric and Sparkline also takes, by keyword, provenance=\"measured\" (read, or computed "
    "exactly), \"estimated\" (a forecast or rough figure) or \"illustrative\" (made up to show a shape), "
    "unit=\"ms\" (\"count\" for counts, \"%\" for ratios) and as_of=\"2026-12-07T14:02:00Z\" (or a short label "
    "such as \"model, 2026-12\"); a card without them is refused.\n"
    "Components: Text(text, variant?) with variant caption|body; "
    "Metric(label, value, delta?, trend?, caption?, provenance, unit, as_of) with trend up|down|flat "
    "and no other property: a state such as OK or degraded is a StatusRow or a Badge, never a Metric "
    "property; StatusRow(label, status, detail?) with status ok|warning|error|info|pending|running; "
    "Progress(value?, max?, label?) Badge(label, tone?) with tone (here and everywhere) neutral|ok|warn|bad|info; "
    "Table(columns, rows, caption?) with columns [{key: \"n\", label: \"Name\", align?, format?}] (align start|end, "
    "format text|number) and rows "
    "[{n: \"a\"}], at most 8 by 200; BarList(items, max?) with items [{label, value, display?}]; "
    "Sparkline(values, label?, latest?, provenance, unit, as_of) with latest as text such as \"230 ms\", "
    "never a number; Chart(kind, series, summary, xLabel?, yLabel?, provenance, unit, as_of) with kind "
    "line|bar|scatter|pie, series [{name: \"A\", points: [{x: 1, y: 2}]}] and a required summary sentence "
    "for screen readers; a line or scatter chart's x values are all numbers or all text; a series may add "
    "provenance and level: 0.9, and a point interval: {lo: 1, hi: 3} (not on illustrative data); "
    "Diagram(nodes, edges, summary, direction?, groups?, relayout?, frames?) with nodes "
    "[{id: \"a\", label: \"A\", tone?, shape?}] (shape box|pill|diamond), edges "
    "[{from: \"a\", to: \"b\", label?}], direction "
    "down|right, no coordinates, relayout=true only when the user asks to tidy it up; "
    "Sequence(actors, messages, summary, frames?) for messages in time order, with 2 to 8 actors "
    "[{id: \"app\", label: \"App\"}] and up to 40 messages [{from: \"app\", to: \"gw\", label: \"prompt\", "
    "kind?, id?}], kind sync|async|reply|self (self: from and to the same); frames on a Diagram or Sequence "
    "are up to 12 walkthrough steps [{highlight: [\"a\"], note: \"Why this step\"}] naming node, actor or "
    "message ids; "
    "OptionCompare(options) with 2 to 4 options [{id, title, summary?, points: [{label, value, tone?}], "
    "recommended?, action?}]; DecisionCard(question, choices, context?, recommendation?) with 2 to 5 "
    "choices [{id: \"a\", label: \"A\", detail?, tone?, action: Event(\"decide\", {choice: \"a\"})}] and "
    "recommendation the id of one choice; "
    "CodeBlock(code, language?, wrap?) FileRef(path, label?, kind?) with kind file|image|artifact; "
    "Toggle(label, value, detail?, icon?, action?) "
    "Row(children) Column(children) Card(child) List(children) Divider(); by keyword Row and Column take "
    "justify start|center|end|spaceBetween|spaceAround|spaceEvenly|stretch, Row, Column and List align "
    "start|center|end|stretch, List direction and Divider axis vertical|horizontal; "
    "Icon(name) (and Toggle icon) with name accountCircle|add|arrowBack|arrowForward|attachFile|calendarToday|"
    "call|camera|check|close|delete|download|edit|event|error|fastForward|favorite|favoriteOff|folder|help|home|"
    "info|locationOn|lock|lockOpen|mail|menu|moreVert|moreHoriz|notificationsOff|notifications|pause|payment|"
    "person|phone|photo|play|print|refresh|rewind|search|send|settings|share|shoppingCart|skipNext|skipPrevious|"
    "star|starHalf|starOff|stop|upload|visibility|visibilityOff|volumeDown|volumeMute|volumeOff|volumeUp|warning; "
    "Image(url, description?, fit?, variant?) with fit contain|cover|fill|none|scaleDown and variant "
    "icon|avatar|smallFeature|mediumFeature|largeFeature|header; Tabs(tabs) with tabs [{title: \"A\", child: x}]; "
    "Modal(trigger, content) Button(child, variant?, action) with variant default|primary|borderless; "
    "TextField(label, value, placeholder?, variant?) with variant shortText|longText|number|obscured (longText "
    "for several lines); CheckBox(label, value) ChoicePicker(label?, variant?, options, value) with variant "
    "mutuallyExclusive|multipleSelection, options [{label: \"A\", value: \"a\"}] and, by keyword, displayStyle "
    "checkbox|chips; Slider(label?, min?, max, value) DateTimeInput(value). Inputs and Button take, by keyword, "
    "checks=[{condition: required($/a), message: \"Required\"}]: every check needs both condition and message.\n"
    "Functions: add subtract multiply divide min max (a, b); round(value, decimals?); "
    "percent(value, total); formatNumber(value, decimals?) formatCurrency(value, currency) "
    "formatDate(value, format) formatString(\"Total: ${/total}\") pluralize; for a check's condition: "
    "required regex length numeric email; and or not; openUrl(url).\n"
    "Arguments above are in Express order; in Direct JSON give the same arguments as named properties."
)

UI_RENDER_SCHEMA = {
    "name": "ui_render",
    "description": (
        "Draw a small interactive card (a \"surface\") in the chat. Text is the default: draw only to compare "
        "options, support a decision, show structure, show dense numbers or status, or give the user inputs "
        "to play with. Always also answer in at least one sentence of text, and make fallback_text say what "
        "the card shows, because some clients show only that. Calling again with the same name replaces the "
        "card in place. On an error, fix the a2ui argument and call again.\n\n" + A2UI_GUIDE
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
            "vega_lite": {"type": "string", "description": (
                "Only where the system prompt offers Vega-Lite views, instead of a2ui: a JSON object as a string, "
                "{provenance, unit, as_of, spec}, spec a Vega-Lite specification with its data inline.")},
            "base_revision": {"type": "integer", "description": "Required for a worker updating an existing card."},
            "visual_file": {"type": "string", "description": "Worker only: deliver one local visual file instead of A2UI. "
                            "Use an interactive preview first; send stills only if it fails."},
        },
        "required": ["name", "title", "fallback_text"],
    },
}


def ui_render_tool(args: dict, *, task_id: str | None = None) -> str:
    """Render through the gateway serving this session; every refusal is a tool error the model can act on."""
    from agent.delegation_context import is_delegated_child_context
    from tools.approval_context import _approval_tool_call_id
    from ui_surfaces.runtime import gateway_renderer
    from ui_surfaces.service import RenderRefused

    if (renderer := gateway_renderer()) is None:
        return tool_error("This chat cannot show surfaces. Answer in text.")
    try:
        if is_delegated_child_context():
            from tools.design_artifact_store import ExportRejected
            from tools.worker_visuals import file_card, stage_visual, worker_destination
            destination = worker_destination(task_id)
            if destination is None or not destination[0].card or args.get("name") != destination[0].card:
                return tool_error("A background thread may only publish to its assigned card in the originating chat.")
            published_path = None
            if "visual_file" in args:
                try:
                    path = stage_visual(args["visual_file"], destination[1][2])
                except ExportRejected as refused:
                    return tool_error(refused.message, reason=refused.code)
                published_path = str(path)
                args = {**args, "a2ui": file_card(args["name"], str(args.get("title") or "Visual"), published_path)["a2ui"]}
            rendered = renderer(args, None, worker_target=destination[1], worker_file=published_path)
        else:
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
    handler=lambda args, **kw: ui_render_tool(args, task_id=kw.get("task_id")), emoji="🧩",
)
