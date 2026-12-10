"""The structural ``size_hint`` of an A2UI surface (docs/ui-surfaces.md §2, "Size hint").

A client reserves a surface's height before it draws it. Pixels from the gateway would be wrong at the
client's width and text scale, so the hint says only what the complete component message says exactly:
the blocks the surface stacks from top to bottom, how many lines or rows each holds, and the box aspect
(width / height) of a chart or diagram. The client turns that into a height with its own type scale.

The hint is derived from the stored payload on every read; nothing extra is stored. ``None`` means no
hint: a surface with no measurable block, one that names a component this module does not know, or a
list whose length the data model does not give. A client then shows the surface as before.
"""

from __future__ import annotations

from typing import Any, Callable, Iterable

from .catalog_checks import _resolve
from .limits import MAX_SIZE_HINT_BLOCKS

VERSION = 1
KINDS = ("text", "rows", "chart", "diagram", "table", "control", "media")
# Kinds whose neighbours of the same kind add up into one block.
_ADDITIVE = {"text": "lines", "rows": "count", "control": "count"}
# Nominal box aspects. The app draws a chart 200dp high and a pie 160dp, a sparkline's line 48dp: the
# ratios keep those proportions at the 1.6 of a cartesian chart.
CHART_ASPECT, PIE_ASPECT, SPARKLINE_ASPECT = 1.6, 2.0, 6.4
# A diagram's nominal node box and gaps (dp), only for its aspect; the app lays the nodes out itself.
_NODE_W, _NODE_H, _NODE_GAP, _LAYER_GAP = 120, 48, 16, 40
# What a renderer draws at most (catalog_checks.BOUND_LIST_LIMITS and the catalog's maxItems).
_MAX_TABLE_ROWS, _MAX_BARS = 200, 30
_CONTROLS = frozenset({"Button", "TextField", "CheckBox", "ChoicePicker", "Slider", "DateTimeInput", "Toggle",
                       "AudioPlayer"})
_SILENT = frozenset({"Divider", "Icon"})  # take no line of their own worth reserving
_MAX_DEPTH = 64
# A payload is at most 256 KiB, so a data list cannot be much longer; past this the hint is not worth it.
_MAX_TEMPLATE_ITEMS = 5000


class _Unmeasurable(Exception):
    """The surface cannot be hinted exactly; no hint is sent."""


def _messages_state(payload: Any) -> tuple[dict[str, dict], Any]:
    """Components by id and the data model, as the full message list leaves them."""
    components: dict[str, dict] = {}
    model: Any = {}
    for message in (payload.get("messages") if isinstance(payload, dict) else None) or ():
        if not isinstance(message, dict):
            continue
        body = message.get("createSurface") or message.get("updateComponents")
        if isinstance(body, dict):
            if "createSurface" in message and isinstance(body.get("dataModel"), dict):
                model = body["dataModel"]
            for component in body.get("components") or ():
                if isinstance(component, dict) and isinstance(component.get("id"), str):
                    components[component["id"]] = component
        update = message.get("updateDataModel")
        if isinstance(update, dict):
            model = _set_path(model, update.get("path"), update.get("value"))
    return components, model


def _set_path(model: Any, path: Any, value: Any) -> Any:
    parts = [p.replace("~1", "/").replace("~0", "~") for p in str(path or "").split("/") if p]
    if not parts:
        return value
    root = dict(model) if isinstance(model, dict) else {}
    node = root
    for part in parts[:-1]:
        child = node.get(part)
        node[part] = dict(child) if isinstance(child, dict) else {}
        node = node[part]
    node[parts[-1]] = value
    return root


def _length(model: Any, value: Any, limit: int | None = None) -> int:
    """Items in a literal list, or in the list a binding reads, up to the *limit* a renderer draws;
    unmeasurable otherwise."""
    items = value if isinstance(value, list) else _resolve(model, value)
    if not isinstance(items, list) or (limit is None and len(items) > _MAX_TEMPLATE_ITEMS):
        raise _Unmeasurable
    return len(items) if limit is None else min(len(items), limit)


def _lines(value: Any) -> int:
    return value.count("\n") + 1 if isinstance(value, str) else 1


def _layers(component: dict) -> tuple[int, int]:
    """(layers, widest layer) of a Diagram, by the longest path from a source as the app lays it out."""
    ids = [node["id"] for node in component.get("nodes") or () if isinstance(node, dict) and "id" in node]
    successors: dict[str, list[str]] = {node: [] for node in ids}
    for edge in component.get("edges") or ():
        start, end = edge.get("from"), edge.get("to")
        if start in successors and end in successors and start != end:
            successors[start].append(end)
    layer: dict[str, int] = {}

    def visit(node: str, depth: int, on_path: set[str]) -> None:
        if node in on_path or layer.get(node, -1) >= depth:
            return
        layer[node] = depth
        if depth >= len(ids):
            return
        on_path.add(node)
        for following in successors[node]:
            visit(following, depth + 1, on_path)
        on_path.discard(node)

    targets = {node for following in successors.values() for node in following}
    for node in [n for n in ids if n not in targets] + ids:
        if node not in layer:
            visit(node, 0, set())
    counts: dict[int, int] = {}
    for depth in layer.values():
        counts[depth] = counts.get(depth, 0) + 1
    return (len(counts), max(counts.values())) if counts else (1, 1)


def _diagram_aspect(component: dict) -> float:
    layers, widest = _layers(component)
    if component.get("direction") == "right":  # layers run across, each layer stacks its nodes down
        width, height = layers * _NODE_W + (layers - 1) * _LAYER_GAP, widest * _NODE_H + (widest - 1) * _NODE_GAP
    else:
        width, height = widest * _NODE_W + (widest - 1) * _NODE_GAP, layers * _NODE_H + (layers - 1) * _LAYER_GAP
    return round(width / height, 2)


def _text(lines: int) -> list[dict]:
    return [{"kind": "text", "lines": lines}]


def _option_compare(c: dict, _model: Any) -> list[dict]:
    """A grid: one column per option, one row per point, and a choose button when an option has one."""
    options = [option for option in c.get("options") or () if isinstance(option, dict)]
    points = max((len(option.get("points") or ()) for option in options), default=0)
    choose = [{"kind": "control", "count": 1}] if any("action" in option for option in options) else []
    return [{"kind": "table", "count": points}, *choose]


def _sparkline(c: dict, _model: Any) -> list[dict]:
    return (_text(1) if c.get("label") or c.get("latest") else []) + [{"kind": "chart", "aspect": SPARKLINE_ASPECT}]


def _stepper(c: dict) -> list[dict]:
    """The walkthrough stepper (previous, next, the note) under a Diagram or Sequence with frames."""
    return [{"kind": "control", "count": 1}] if c.get("frames") else []


def _sequence(c: dict, _model: Any) -> list[dict]:
    """Actor headings, then one row per message, like a table's header and rows: its height does not depend
    on the width, since the app shows at most four columns inline and scrolls the rest."""
    return [{"kind": "table", "count": len(c.get("messages") or ())}, *_stepper(c)]


_ROW = [{"kind": "rows", "count": 1}]
_CONTROL = [{"kind": "control", "count": 1}]
_LEAVES: dict[str, Callable[[dict, Any], list[dict]]] = {
    "Text": lambda c, _m: _text(_lines(c.get("text"))),
    "Badge": lambda _c, _m: _text(1),
    "CodeBlock": lambda c, _m: _text(_lines(c.get("code"))),
    "Metric": lambda c, _m: _text(3 if c.get("caption") else 2),  # label and value, a caption under them
    "StatusRow": lambda _c, _m: _ROW, "Progress": lambda _c, _m: _ROW, "FileRef": lambda _c, _m: _ROW,
    "BarList": lambda c, m: [{"kind": "rows", "count": _length(m, c.get("items"), _MAX_BARS)}],
    "Table": lambda c, m: [{"kind": "table", "count": _length(m, c.get("rows"), _MAX_TABLE_ROWS)}],
    "OptionCompare": _option_compare,
    "DecisionCard": lambda c, _m: _text(2 if c.get("context") else 1)
    + [{"kind": "control", "count": len(c.get("choices") or ())}],
    "Chart": lambda c, _m: [{"kind": "chart", "aspect": PIE_ASPECT if c.get("kind") == "pie" else CHART_ASPECT}],
    "Sparkline": _sparkline,
    "Diagram": lambda c, _m: [{"kind": "diagram", "aspect": _diagram_aspect(c)}, *_stepper(c)],
    "Sequence": _sequence,
    "Image": lambda _c, _m: [{"kind": "media"}], "Video": lambda _c, _m: [{"kind": "media"}],
    **{name: (lambda _c, _m: _CONTROL) for name in _CONTROLS},
    **{name: (lambda _c, _m: []) for name in _SILENT},
}


def _leaf(component: dict, model: Any) -> list[dict]:
    if (measure := _LEAVES.get(component.get("component"))) is None:
        raise _Unmeasurable
    return measure(component, model)


def _weight(blocks: list[dict]) -> float:
    """A rough height rank, only to pick the tallest of side-by-side children."""
    big = {"chart": 6.0, "diagram": 8.0, "media": 6.0}
    return sum(big.get(b["kind"], 0.0) + b.get("lines", 0) + b.get("count", 0) + (2 if b["kind"] == "table" else 0)
               for b in blocks)


class _Walker:
    def __init__(self, components: dict[str, dict], model: Any) -> None:
        self.components, self.model = components, model

    def children(self, children: Any, path: tuple[str, ...]) -> list[list[dict]]:
        """The blocks of each child, in order. A template is measured once and repeated per data item."""
        if isinstance(children, list):
            return [self.blocks(child, path) for child in children if isinstance(child, str)]
        if isinstance(children, dict) and isinstance(children.get("componentId"), str):
            count = _length(self.model, {"@path": children.get("path") or children.get("dataBinding")})
            return [self.blocks(children["componentId"], path)] * count
        raise _Unmeasurable

    def blocks(self, component_id: str, path: tuple[str, ...] = ()) -> list[dict]:
        component = self.components.get(component_id)
        if component is None or component_id in path or len(path) > _MAX_DEPTH:
            raise _Unmeasurable
        path = (*path, component_id)
        kind = component.get("component")
        if kind == "Card":
            return self.blocks(component.get("child"), path) if isinstance(component.get("child"), str) else []
        if kind == "Modal":  # the content opens on top; only the trigger takes room
            return self.blocks(component.get("trigger"), path) if isinstance(component.get("trigger"), str) else []
        if kind == "Tabs":  # the tab bar, then the first tab, which is the one shown
            tabs = [t for t in component.get("tabs") or () if isinstance(t, dict)]
            first = self.blocks(tabs[0]["child"], path) if tabs and isinstance(tabs[0].get("child"), str) else []
            return [{"kind": "control", "count": 1}, *first]
        horizontal = kind == "Row" or (kind == "List" and component.get("direction") == "horizontal")
        if kind in ("Row", "Column", "List"):
            parts = self.children(component.get("children"), path)
            if horizontal:  # side by side: the band is as tall as its tallest child
                return max(parts, key=_weight, default=[])
            return [block for part in parts for block in part]
        return _leaf(component, self.model)


def _merged(blocks: Iterable[dict]) -> list[dict]:
    out: list[dict] = []
    for block in blocks:
        key = _ADDITIVE.get(block["kind"])
        if key and out and out[-1]["kind"] == block["kind"]:
            out[-1] = {**out[-1], key: out[-1][key] + block[key]}
        elif not (key and block[key] <= 0):
            out.append(dict(block))
    return out


def size_hint(payload: Any) -> dict | None:
    """The hint for an A2UI payload (``{"messages": [...]}``), or ``None`` when none can be given."""
    components, model = _messages_state(payload)
    if "root" not in components:
        return None
    try:
        blocks = _merged(_Walker(components, model).blocks("root"))
    except (_Unmeasurable, RecursionError):
        return None
    if not blocks or len(blocks) > MAX_SIZE_HINT_BLOCKS:
        return None
    return {"v": VERSION, "blocks": blocks}
