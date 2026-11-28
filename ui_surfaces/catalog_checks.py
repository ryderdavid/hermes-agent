"""Checks on Hermes catalog components that the catalog's JSON Schema cannot express.

The schema bounds every literal (counts, lengths, enums). It cannot say that an edge must name a node
that exists, that ids are unique, or how long a list is when a component reads it from the data model
instead of carrying it. These run after schema validation, on components that already have the right
shape, and return sentences for the model that wrote the surface.
"""

from __future__ import annotations

from typing import Any, Callable, Iterable

# (component, property) -> the most items it draws, for a property that may be a path into the data model.
BOUND_LIST_LIMITS = {("Table", "rows"): 200, ("BarList", "items"): 30, ("Sparkline", "values"): 500,
                     ("Chart", "series"): 6}
CHART_POINTS, PIE_SLICES = 500, 12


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


_CHECKS: dict[str, Callable[[dict], Iterable[str]]] = {
    "Diagram": _diagram, "OptionCompare": _option_compare, "DecisionCard": _decision_card, "Table": _table}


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
