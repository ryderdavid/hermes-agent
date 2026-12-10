"""Checks on Hermes catalog components that the catalog's JSON Schema cannot express.

The schema bounds every literal (counts, lengths, enums). It cannot say that an edge, a Sequence message
or a walkthrough frame must name an id that exists, that ids are unique, or how long a list is when a
component reads it from the data model instead of carrying it. These run after schema validation, on
components that already have the right shape, and return sentences for the model that wrote the surface.

Two run before the schema, on components of any shape, because the schema's own message for them is hard
to act on: catalog 1.1's provenance fields (``missing_provenance``) and charts whose data cannot be drawn
by their kind (``unfit_charts``, openspec hermes-catalog-v1-1 C3-D2, C3-D4).
"""

from __future__ import annotations

from typing import Any, Callable, Iterable

# (component, property) -> the most items it draws, for a property that may be a path into the data model.
BOUND_LIST_LIMITS = {("Table", "rows"): 200, ("BarList", "items"): 30, ("Sparkline", "values"): 500,
                     ("Chart", "series"): 6}
CHART_POINTS, PIE_SLICES = 500, 12
QUANTITATIVE = ("Chart", "Metric", "Sparkline")
HONESTY_FIELDS = ("provenance", "unit", "as_of")


def _repeated(values: Iterable[Any]) -> list[str]:
    seen: set = set()
    return sorted({str(value) for value in values if value in seen or seen.add(value)})


def _diagram(c: dict) -> Iterable[str]:
    nodes = [node["id"] for node in c["nodes"]]
    groups = c.get("groups") or []
    if repeated := _repeated(nodes + [group["id"] for group in groups]):
        yield f"Diagram ids must be unique across nodes and groups; repeated: {', '.join(repeated)}."
    known = set(nodes)
    ends = [edge[end] for edge in c["edges"] for end in ("from", "to")]
    members = [member for group in groups for member in group["members"]]
    if missing := sorted({str(ref) for ref in ends + members if ref not in known}):
        yield f"Diagram edges and groups name nodes that do not exist: {', '.join(missing)}."
    if repeated := _repeated(members):
        yield f"A Diagram node belongs to at most one group; in several: {', '.join(repeated)}."
    yield from _frames("Diagram", c, known, "node ids")


def _frames(kind: str, c: dict, known: set, what: str) -> Iterable[str]:
    """A walkthrough frame highlights ids the component has (openspec hermes-catalog-v1-1, C3-D6)."""
    named = [ref for frame in c.get("frames") or () for ref in frame["highlight"]]
    if missing := sorted({str(ref) for ref in named if ref not in known}):
        yield f"{kind} frames highlight ids that do not exist: {', '.join(missing)}. A frame names {what}."


def _sequence(c: dict) -> Iterable[str]:
    actors = [actor["id"] for actor in c["actors"]]
    messages = [message["id"] for message in c["messages"] if "id" in message]
    if repeated := _repeated(actors + messages):
        yield f"Sequence ids must be unique across actors and messages; repeated: {', '.join(repeated)}."
    known = set(actors)
    ends = [message[end] for message in c["messages"] for end in ("from", "to")]
    if missing := sorted({str(ref) for ref in ends if ref not in known}):
        yield f"Sequence messages name actors that do not exist: {', '.join(missing)}."
    for index, message in enumerate(c["messages"], 1):
        own = message["from"] == message["to"]
        if own != (message.get("kind", "sync") == "self"):
            yield (f"Sequence message {index} ({_label(message['label'])}) is from {message['from']!r} to "
                   f"{message['to']!r} as kind {message.get('kind', 'sync')!r}: a message an actor sends to "
                   "itself is kind 'self', and a 'self' message has the same 'from' and 'to'.")
            break
    yield from _frames("Sequence", c, known | set(messages), "actor ids and message ids")


def _option_compare(c: dict) -> Iterable[str]:
    if repeated := _repeated(option["id"] for option in c["options"]):
        yield f"OptionCompare option ids must be unique; repeated: {', '.join(repeated)}."
    if sum(1 for option in c["options"] if option.get("recommended") is True) > 1:
        yield "OptionCompare marks at most one option as recommended."


def _decision_card(c: dict) -> Iterable[str]:
    ids = [choice["id"] for choice in c["choices"]]
    if repeated := _repeated(ids):
        yield f"DecisionCard choice ids must be unique; repeated: {', '.join(repeated)}."
    if (recommended := c.get("recommendation")) is not None and recommended not in ids:
        yield f"DecisionCard recommendation {recommended!r} is not the id of a choice."


def _table(c: dict) -> Iterable[str]:
    if repeated := _repeated(column["key"] for column in c["columns"]):
        yield f"Table column keys must be unique; repeated: {', '.join(repeated)}."


def _listed(names: list[str]) -> str:
    return names[0] if len(names) == 1 else f"{', '.join(names[:-1])} or {names[-1]}"


def _label(value: Any) -> str:
    return repr(value if isinstance(value, str) else str(value))[:62]


def honesty_sentence(kind: str, missing: list[str], component_id: Any = None) -> str:
    """The refusal for a quantitative component without its provenance fields."""
    named = f"{kind} {_label(component_id)}" if component_id is not None else kind
    return (f"{named} has no {_listed(missing)}. Every Chart, Metric and Sparkline says where its numbers come "
            "from (provenance: measured, estimated or illustrative), their unit (for example \"ms\", or \"count\" "
            "for counts) and when they were read (as_of: an ISO 8601 time, or a short label such as "
            "\"model, 2026-12\").")


def missing_provenance(components: Iterable[dict]) -> list[str]:
    """Catalog 1.1: every ``Chart``, ``Metric`` and ``Sparkline`` names ``provenance``, ``unit`` and ``as_of``."""
    found = []
    for c in components:
        kind = c.get("component")
        if kind in QUANTITATIVE and (missing := [name for name in HONESTY_FIELDS if c.get(name) in (None, "")]):
            found.append(honesty_sentence(kind, missing, c.get("id")))
    return found


def _x_kind(value: Any) -> str | None:
    if isinstance(value, bool):
        return None
    return "number" if isinstance(value, (int, float)) else "text" if isinstance(value, str) else None


def _chart_fit(c: dict, model: Any) -> Iterable[str]:
    kind = c.get("kind")
    series = c.get("series") if isinstance(c.get("series"), list) else _resolve(model, c.get("series"))
    x_kinds: set[str] = set()
    for index, entry in enumerate(series if isinstance(series, list) else ()):
        if not isinstance(entry, dict):
            continue
        name = _label(entry.get("name") if isinstance(entry.get("name"), str) else f"#{index + 1}")
        literal = isinstance(entry.get("points"), list)
        points = entry.get("points") if literal else _resolve(model, entry.get("points"))
        points = [point for point in points if isinstance(point, dict)] if isinstance(points, list) else []
        if kind == "pie" and literal and len(points) > PIE_SLICES:
            yield (f"A pie Chart takes at most {PIE_SLICES} slices; series {name} has {len(points)}. Use a bar "
                   "chart or a Table for more.")
        x_kinds.update(filter(None, (_x_kind(point.get("x")) for point in points)))
        intervals = [point["interval"] for point in points if isinstance(point.get("interval"), dict)]
        if intervals and (entry.get("provenance") or c.get("provenance")) == "illustrative":
            yield (f"Chart series {name} is illustrative, so its points take no interval: an illustration has no "
                   "measured spread. Remove the intervals, or mark the series estimated.")
        for interval in intervals:
            lo, hi = interval.get("lo"), interval.get("hi")
            if all(isinstance(v, (int, float)) and not isinstance(v, bool) for v in (lo, hi)) and lo > hi:
                yield (f"Chart series {name} has an interval with lo {lo} above hi {hi}; lo is the lower bound "
                       "and hi the upper.")
                break
    if kind in ("line", "scatter") and len(x_kinds) > 1:
        yield (f"A {kind} Chart puts every x on one numeric or category axis, so its x values are all numbers or "
               "all text; this one mixes them. Use numbers throughout, or a bar chart for categories.")


def unfit_charts(components: Iterable[dict], data_model: Any) -> list[str]:
    """Charts whose data cannot be drawn by their ``kind``, or whose intervals cannot hold."""
    return [problem for c in components if c.get("component") == "Chart" for problem in _chart_fit(c, data_model)]


_CHECKS: dict[str, Callable[[dict], Iterable[str]]] = {
    "Diagram": _diagram, "Sequence": _sequence, "OptionCompare": _option_compare, "DecisionCard": _decision_card,
    "Table": _table}


def _resolve(model: Any, value: Any) -> Any:
    """What an absolute ``{"@path": ...}`` reads in *model*; ``None`` when *value* is no such binding or
    the path leads nowhere (a relative path inside a template, a value set later)."""
    path = value.get("@path") if isinstance(value, dict) else None
    if not isinstance(path, str) or not path.startswith("/"):
        return None
    node = model
    for part in filter(None, path.split("/")):
        part = part.replace("~1", "/").replace("~0", "~")
        if isinstance(node, dict) and part in node:
            node = node[part]
        elif isinstance(node, list) and part.isdigit() and int(part) < len(node):
            node = node[int(part)]
        else:
            return None
    return node


def _bound_lists(c: dict, model: Any) -> Iterable[str]:
    kind = c["component"]
    for (component, prop), limit in BOUND_LIST_LIMITS.items():
        bound = _resolve(model, c.get(prop)) if component == kind else None
        if isinstance(bound, list) and len(bound) > limit:
            yield (f"{kind} {prop} reads {len(bound)} items from the data model at {c[prop]['@path']}; it "
                   f"draws at most {limit}.")
    if kind != "Chart":
        return
    series = c["series"] if isinstance(c["series"], list) else _resolve(model, c["series"])
    limit = PIE_SLICES if c.get("kind") == "pie" else CHART_POINTS
    for entry in series if isinstance(series, list) else ():
        points = entry.get("points") if isinstance(entry, dict) else None
        points = points if isinstance(points, list) else _resolve(model, points)
        if isinstance(points, list) and len(points) > limit:
            yield f"A {c.get('kind')} Chart series has {len(points)} points in the data model; the most is {limit}."


def problems(components: Iterable[dict], data_model: Any) -> list[str]:
    """Every problem found in schema-valid *components*, given the surface's first data model."""
    found: list[str] = []
    for component in components:
        kind = component.get("component")
        if kind in _CHECKS:
            found.extend(_CHECKS[kind](component))
        if isinstance(kind, str):
            found.extend(_bound_lists(component, data_model))
    return found
