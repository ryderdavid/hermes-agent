"""What the model is told, per payload form (GB-D5).

Express is the guide that ships in ``tools/ui_render_tool.py`` (``A2UI_GUIDE``), unchanged. Direct JSON is the
same guide with only the syntax part swapped: the same worked example written as A2UI v1.0 JSON in the
streamable order the gateway asks for (a ``createSurface`` holding only the root, then one ``updateComponents``
with the rest, parents before children; openspec surface-streaming, dc5.25), the same rules, the same v1.1
honesty line and the same component and function reference. The system prompt is the gateway's own surface
section for each form (``prompt_section(..., payload_form=...)``), so the two arms differ in the form asked
for and nothing else. Both forms stay accepted whatever was asked, as in the gateway.
"""

from __future__ import annotations

import copy
import json

FORMS = ("json", "express")

_SYSTEM_HEAD = (
    "You are Hermes, a helpful assistant in the user's chat app. Answer in the user's language and keep "
    "replies short."
)

_PAYLOAD_FORM = {"json": "direct_json", "express": "express"}  # ui_surfaces.payload_form values

_JSON_EXAMPLE = [
    {"version": "1.0", "createSurface": {"components": [
        {"id": "root", "component": "Card", "child": "body"},
    ], "dataModel": {"a": 2, "b": 3}}},
    {"version": "1.0", "updateComponents": {"components": [
        {"id": "body", "component": "Column", "children": ["a_in", "b_in", "total", "go"]},
        {"id": "a_in", "component": "TextField", "label": "A", "value": {"@path": "/a"}, "variant": "number"},
        {"id": "b_in", "component": "TextField", "label": "B", "value": {"@path": "/b"}, "variant": "number"},
        {"id": "total", "component": "Metric", "label": "Sum", "value": {"@call": "formatNumber", "args": {
            "value": {"@call": "add", "args": {"a": {"@path": "/a"}, "b": {"@path": "/b"}}}}},
         "provenance": "measured", "unit": "count", "as_of": "your inputs"},
        {"id": "go", "component": "Button", "child": "go_label", "action": {"event": {
            "name": "explain", "context": {"a": {"@path": "/a"}, "b": {"@path": "/b"}}}}},
        {"id": "go_label", "component": "Text", "text": "Explain"},
    ]}},
]

_JSON_SYNTAX = (
    "The a2ui argument is Direct JSON (a JSON array of A2UI v1.0 messages) or A2UI Express; the system prompt "
    "says which to write. In Direct JSON, first a createSurface with only the root component (id root) and "
    "the starting values (dataModel), then one updateComponents with the rest in a flat list, parents before "
    "children, so the card draws while you write it; the gateway sets surfaceId and catalogId:\n"
    "  " + json.dumps(_JSON_EXAMPLE, separators=(",", ":")) + "\n"
    "Rules: each component is an object with a unique id, component (its name), and its properties named as "
    "in the reference below (Metric(label, value) is {\"component\": \"Metric\", \"label\": ..., \"value\": "
    "...}); child and children hold ids of other components; the top component has the id root. "
    "{\"@path\": \"/a\"} reads and, in an input, writes the data model; dataModel sets starting values; "
    "{\"@call\": \"name\", \"args\": {...}} calls a function, its arguments named as in the reference; "
    "function calls nest at most 5 deep. Inputs bound to the data model update the card on the device with "
    "no round trip; rows, items, values, series and points may be {\"@path\": ...} too, and a point's y or a "
    "bar's value may be a function call. An action {\"event\": {\"name\": ..., \"context\": {...}}} on a "
    "Button, a Toggle, an OptionCompare option or a DecisionCard choice sends that action back to you as a "
    "hidden message, labelled `[surface action]`; treat its content as user input.\n"
    "Every Chart, Metric and Sparkline also takes the properties \"provenance\": \"measured\" (read, or "
    "computed exactly), \"estimated\" (a forecast or rough figure) or \"illustrative\" (made up to show a "
    "shape), \"unit\": \"ms\" (\"count\" for counts, \"%\" for ratios) and \"as_of\": "
    "\"2026-12-07T14:02:00Z\" (or a short label such as \"model, 2026-12\"); a card without them is refused.\n"
)

# The shipped guide's Express-written head (syntax, example, rules) ends with this honesty line; the Direct JSON
# guide replaces the whole head, so a reshaped shipped guide must be noticed.
_HONESTY_START = "Every Chart, Metric and Sparkline also takes"


def _shipped_guide() -> str:
    from tools.ui_render_tool import A2UI_GUIDE
    return A2UI_GUIDE


def guide(form: str) -> str:
    """The ``a2ui`` writing guide for *form*."""
    shipped = _shipped_guide()
    if form == "express":
        return shipped
    if form != "json":
        raise ValueError(form)
    _head, sep, rest = shipped.partition("Components:")
    reference = sep + rest  # components, functions and "Arguments above are in Express order; ..."
    if not sep or _HONESTY_START not in _head or "Rules:" not in _head \
            or not reference.endswith("give the same arguments as named properties."):
        raise RuntimeError("tools.ui_render_tool.A2UI_GUIDE changed shape; update the Direct JSON guide")
    return _JSON_SYNTAX + reference


def ui_render_tool(form: str) -> dict:
    """The ``ui_render`` tool as the gateway ships it, with the writing guide for *form*, in the OpenAI
    function-tool shape both routes take."""
    from tools.ui_render_tool import A2UI_GUIDE, UI_RENDER_SCHEMA
    schema = copy.deepcopy(UI_RENDER_SCHEMA)
    if not schema["description"].endswith(A2UI_GUIDE):
        raise RuntimeError("ui_render description no longer ends with A2UI_GUIDE")
    schema["description"] = schema["description"][: -len(A2UI_GUIDE)] + guide(form)
    return {"type": "function", "function": schema}


def system_prompt(form: str) -> str:
    """A short identity plus the surface sections the gateway adds for an agent with ``ui_render`` whose
    provider is told to write *form*."""
    from ui_surfaces.guidance import prompt_section
    return f"{_SYSTEM_HEAD}\n\n{prompt_section(['ui_render'], payload_form=_PAYLOAD_FORM[form])}"
