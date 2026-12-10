"""A Vega-Lite view for the trusted page: the gateway's check (openspec hermes-catalog-v1-1, C3-D9, task 7.5).

A complex statistical view is a Vega-Lite specification in a Hermes wrapper, ``{provenance, unit, as_of, spec}``,
drawn by the app's bundled ``vega``, ``vega-lite`` and ``vega-interpreter`` in the trusted page. The page runs no
``eval`` and has no network, so what the spec may say is held to what such a page can draw on its own:

- Data is inline: ``data.values``, a named entry of the top-level ``datasets``, or a generator (``sequence``,
  ``sphere``, ``graticule``). A ``url`` anywhere (``data.url``, a lookup's ``from.data.url``, an image's ``url``
  channel) is refused, and so is any other string that starts like an address (``https:``, ``//``, ``data:``,
  ``javascript:``) or holds ``url(``, outside the inline rows.
- Nothing reaches outside the view: no ``href`` (a click that navigates), no ``image`` mark, no ``bind`` to a page
  element, no event stream on the window, the document or a CSS selector, no ``usermeta`` and no Vega
  ``signals``. Expressions may not name the page's globals (``window``, ``document``, ``eval`` and the like).
- Only known Vega-Lite view properties and marks are accepted; anything else is refused by name.

The design names the Vega-Lite JSON Schema as the check. The schema is not vendored here, so this is a closed
allowlist instead, stricter than the schema: a spec it accepts uses only properties the schema has, and the page's
own Vega-Lite compile is the last check of everything else. ``ui_render`` runs it on every ``vega_lite`` write
(C3-D9a, task 7.6): the surface's renderer is ``vega_lite``, trust tier T1 (docs/ui-surfaces.md sections 10 and 13).
"""

from __future__ import annotations

import re
from typing import Any, Iterable

from .envelope import payload_bytes
from .limits import MAX_PAYLOAD_BYTES

# The envelope renderer, and its version: the Vega-Lite major the app's trusted page bundles.
RENDERER = "vega_lite"
VERSION = "5"
PROVENANCE = ("measured", "estimated", "illustrative")
MAX_UNIT_CHARS, MAX_AS_OF_CHARS = 24, 40
# Inline rows across every data source, nesting depth, and views (the top one, layers, facets, concats).
MAX_ROWS, MAX_DEPTH, MAX_VIEWS = 5000, 32, 32
SCHEMA_RE = re.compile(r"https://vega\.github\.io/schema/vega-lite/v[56](?:\.\d+){0,2}\.json")
_WRAPPER = ("provenance", "unit", "as_of", "spec")
VIEW_KEYS = frozenset({
    "$schema", "title", "description", "name", "data", "datasets", "mark", "encoding", "transform", "params",
    "width", "height", "autosize", "padding", "background", "config", "layer", "facet", "spec", "repeat", "concat",
    "hconcat", "vconcat", "resolve", "columns", "spacing", "align", "bounds", "center", "projection", "view"})
_DRAWS = ("mark", "layer", "concat", "hconcat", "vconcat", "facet", "repeat")
_SUBVIEWS = ("layer", "concat", "hconcat", "vconcat")
MARKS = frozenset({"arc", "area", "bar", "boxplot", "circle", "errorband", "errorbar", "geoshape", "line", "point",
                   "rect", "rule", "square", "text", "tick", "trail"})
_DATA_SOURCES = ("values", "name", "sequence", "sphere", "graticule")
_VEGA_ONLY = ("signals", "marks", "scales", "axes", "legends")
# Where a key reaches outside the view, the reason it is refused.
_OUTSIDE = {"usermeta": "it carries settings for the page that embeds the view",
            "signals": "it is Vega, not Vega-Lite; use params",
            "href": "a click on it would leave the view"}
_UNSAFE_KEYS = ("__proto__", "constructor", "prototype")
# Event stream sources inside the view: the view, the scope, a mark type, or a named mark (@name).
_EVENT_SOURCES = frozenset({"view", "scope", "rect", "symbol", "path", "arc", "area", "line", "rule", "text",
                            "group", "shape", "trail"})
_EVENT_SOURCE_RE = re.compile(r"([^\s,\[\]>{}:]+)\s*:")
_EXPRESSION_KEYS = frozenset({"expr", "calculate", "filter", "test", "labelExpr", "signal", "update"})
_PAGE_GLOBALS = re.compile(r"\b(window|document|globalThis|self|top|parent|frames|location|navigator|eval|Function|"
                           r"constructor|__proto__|prototype|import|fetch|XMLHttpRequest|WebSocket|Worker)\b")
_ADDRESS_SCHEMES = re.compile(r"^\s*(?:https?|ftp|file|data|blob|javascript|ws|wss):|^\s*//|url\s*\(", re.IGNORECASE)
# In an expression an address may sit anywhere, inside a quoted string.
_ADDRESS_IN_EXPRESSION = re.compile(r"\b(?:https?|ftp|file|data|blob|javascript|wss?):|//[a-z0-9.-]+\.[a-z]|url\s*\(",
                                    re.IGNORECASE)
_MAX_ERRORS, _MAX_ERROR_CHARS = 5, 400


class VegaLiteError(Exception):
    """A refused spec. ``code`` is the first rule that failed: ``missing_provenance``, ``remote_data`` (it would
    load something), ``outside_view`` (it reaches outside the view), ``invalid_spec`` or ``too_large``."""

    def __init__(self, found: list[tuple[str, str]]) -> None:
        self.code = found[0][0]
        self.messages = [_clip(text) for _code, text in found[:_MAX_ERRORS]]
        super().__init__(f"{self.code}: {self.messages[0]}")


def _clip(text: str) -> str:
    text = " ".join(text.split())
    return text if len(text) <= _MAX_ERROR_CHARS else text[:_MAX_ERROR_CHARS - 1].rstrip() + "…"


def _honesty(payload: dict) -> Iterable[tuple[str, str]]:
    missing = [name for name in ("provenance", "unit", "as_of") if payload.get(name) in (None, "")]
    if missing:
        named = missing[0] if len(missing) == 1 else f"{', '.join(missing[:-1])} or {missing[-1]}"
        yield ("missing_provenance", f"The Vega-Lite view has no {named}. It says where its numbers come "
               "from (provenance: measured, estimated or illustrative), their unit and when they were read (as_of), "
               "as a Chart does.")
    if payload.get("provenance") not in (None, "", *PROVENANCE):
        yield ("invalid_spec", f"provenance is {str(payload['provenance'])[:40]!r}; it is measured, estimated or "
               "illustrative.")
    for name, most in (("unit", MAX_UNIT_CHARS), ("as_of", MAX_AS_OF_CHARS)):
        value = payload.get(name)
        if value not in (None, "") and (not isinstance(value, str) or len(value) > most):
            yield ("invalid_spec", f"{name} is text of at most {most} characters.")


class _Walk:
    """One pass over a spec, collecting ``(code, sentence)`` problems."""

    def __init__(self, spec: dict) -> None:
        self.found: list[tuple[str, str]] = []
        self.rows = self.views = 0
        datasets = spec.get("datasets")
        self.datasets = set(datasets) if isinstance(datasets, dict) else set()

    def add(self, code: str, text: str) -> None:
        if (code, text) not in self.found:
            self.found.append((code, text))

    def view(self, view: Any, path: str, depth: int) -> None:
        if not isinstance(view, dict):
            self.add("invalid_spec", f"{path} is a view: a JSON object.")
            return
        self.views += 1
        if unknown := sorted(set(view) - VIEW_KEYS - set(_OUTSIDE) - set(_UNSAFE_KEYS)):
            vega = [key for key in unknown if key in _VEGA_ONLY]
            self.add("invalid_spec", f"{path} has {', '.join(unknown[:6])}, which a Vega-Lite view here does not take"
                     + ("; that is a Vega spec, and only Vega-Lite is drawn" if vega else "") + ".")
        if "$schema" in view and not (isinstance(view["$schema"], str) and SCHEMA_RE.fullmatch(view["$schema"])):
            self.add("invalid_spec", "$schema, when given, names Vega-Lite 5 or 6 "
                     "(https://vega.github.io/schema/vega-lite/v5.json); it is never loaded.")
        if "mark" in view:
            mark = view["mark"].get("type") if isinstance(view["mark"], dict) else view["mark"]
            if mark == "image":
                self.add("outside_view", f"{path}.mark is image, which loads a picture from an address; images are not "
                         "drawn in a Vega-Lite view here.")
            elif mark not in MARKS:
                self.add("invalid_spec", f"{path}.mark {str(mark)[:30]!r} is not a Vega-Lite mark: use one of "
                         f"{', '.join(sorted(MARKS))}.")
        for key in _SUBVIEWS:
            if key in view:
                items = view[key]
                if not isinstance(items, list):
                    self.add("invalid_spec", f"{path}.{key} is a list of views.")
                    continue
                for index, item in enumerate(items):
                    self.view(item, f"{path}.{key}[{index}]", depth + 1)
        if "spec" in view:
            self.view(view["spec"], f"{path}.spec", depth + 1)
        if "data" in view:
            self.data(view["data"], f"{path}.data")
        if "datasets" in view:
            if path != "spec" or not isinstance(view["datasets"], dict):
                self.add("invalid_spec", f"{path}.datasets is an object of inline rows, on the top view only.")
            else:
                for name, rows in view["datasets"].items():
                    self.rows_of(rows, f"datasets.{name}")
        for key, value in view.items():
            if key not in ("layer", "concat", "hconcat", "vconcat", "spec", "data", "datasets", "$schema"):
                self.key(key, value, f"{path}.{key}", depth + 1)

    def data(self, data: Any, path: str) -> None:
        if data is None:  # an explicit null: the view inherits no data
            return
        if not isinstance(data, dict):
            self.add("invalid_spec", f"{path} is an object.")
            return
        if "url" in data:
            self.add("remote_data", f"{path}.url: a Vega-Lite view here loads nothing from an address. Put the rows "
                     "in data.values (or in datasets).")
            return
        sources = [key for key in _DATA_SOURCES if key in data]
        if not sources:
            self.add("invalid_spec", f"{path} has no inline data: give values, the name of an entry in datasets, or a "
                     "generator (sequence, sphere, graticule).")
        elif sources == ["name"] and data["name"] not in self.datasets:
            self.add("invalid_spec", f"{path}.name {str(data['name'])[:40]!r} is not an entry of the top-level "
                     "datasets: this page supplies no named data of its own.")
        if "values" in data:
            self.rows_of(data["values"], f"{path}.values")
        for key, value in data.items():
            if key != "values":
                self.walk(value, f"{path}.{key}", 1)

    def rows_of(self, rows: Any, path: str) -> None:
        if isinstance(rows, list):
            self.rows += len(rows)
        elif not isinstance(rows, (dict, str)):
            self.add("invalid_spec", f"{path} holds the rows inline: a list, an object, or text in the given format.")
        self.keys_only(rows, path)

    def keys_only(self, node: Any, path: str) -> None:
        """Inline rows are data: their strings are never loaded or run, so only their keys are checked."""
        if isinstance(node, dict):
            for key, value in node.items():
                if key in _UNSAFE_KEYS:
                    self.add("invalid_spec", f"{path} has a key {key!r}, which is not accepted anywhere.")
                self.keys_only(value, path)
        elif isinstance(node, list):
            for value in node:
                self.keys_only(value, path)

    def walk(self, node: Any, path: str, depth: int) -> None:
        if depth > MAX_DEPTH:
            self.add("invalid_spec", f"The spec is nested deeper than {MAX_DEPTH} levels.")
            return
        if isinstance(node, list):
            for index, value in enumerate(node):
                self.walk(value, f"{path}[{index}]", depth + 1)
        elif isinstance(node, dict):
            for key, value in node.items():
                self.key(key, value, f"{path}.{key}", depth)
        elif isinstance(node, str) and _ADDRESS_SCHEMES.search(node):
            self.add("remote_data", f"{path} is {node.strip()[:40]!r}: an address, which this view never loads. Only "
                     "the inline rows may hold text like that.")

    def key(self, key: str, value: Any, path: str, depth: int) -> None:
        if key in _UNSAFE_KEYS:
            self.add("invalid_spec", f"{path}: the key {key!r} is not accepted anywhere.")
        elif key == "url":
            self.add("remote_data", f"{path}: a Vega-Lite view here loads nothing from an address. Inline the data, "
                     "and draw no images.")
        elif key in _OUTSIDE:
            self.add("outside_view", f"{path} is not accepted: {_OUTSIDE[key]}.")
        elif key == "data":
            self.data(value, path)
        elif key == "bind":
            self.bind(value, path)
        elif key in ("on", "clear"):
            self.events(value, path)
        elif key in _EXPRESSION_KEYS and isinstance(value, str):
            self.expression(value, path)
        else:
            self.walk(value, path, depth + 1)

    def bind(self, value: Any, path: str) -> None:
        if value in ("legend", "scales"):
            return
        if isinstance(value, dict) and set(value) == {"legend"}:
            self.events(value["legend"], f"{path}.legend")
            return
        if isinstance(value, dict) and "input" in value and "element" not in value:
            self.walk(value, path, 1)
            return
        self.add("outside_view", f"{path} binds to something outside the view: bind is \"legend\", \"scales\", "
                 "{legend: <events>}, or an input widget ({input: ...}) with no element.")

    def events(self, value: Any, path: str) -> None:
        if isinstance(value, bool):
            return
        if isinstance(value, dict):
            source = value.get("source", "view")
            if source not in ("view", "scope"):
                self.add("outside_view", f"{path} listens on {str(source)[:30]!r}: events come from the view only.")
            for index, item in enumerate(value["between"] if isinstance(value.get("between"), list) else ()):
                self.events(item, f"{path}.between[{index}]")
            for key in ("filter", "markname", "marktype", "type"):
                if key in value:
                    self.walk(value[key], f"{path}.{key}", 1)
            if isinstance(value.get("filter"), str):
                self.expression(value["filter"], f"{path}.filter")
            return
        if isinstance(value, list):
            for index, item in enumerate(value):
                self.events(item, f"{path}[{index}]")
            return
        if not isinstance(value, str):
            self.add("invalid_spec", f"{path} is an event stream: text such as \"click\" or an object.")
            return
        for event_filter in re.findall(r"\[([^\]]*)\]", value):  # a filter is an expression
            self.expression(event_filter, path)
        for source in _EVENT_SOURCE_RE.findall(value):
            if source.startswith("@") or source in _EVENT_SOURCES:
                continue
            self.add("outside_view", f"{path} listens on {source[:30]!r} ({value[:60]!r}): events come from the view, a "
                     "mark type or a named mark (@name), never the window, the document or a page element.")

    def expression(self, value: str, path: str) -> None:
        if found := _PAGE_GLOBALS.search(value):
            self.add("outside_view", f"{path} names {found.group(1)!r}: an expression works on the view's own data and "
                     "signals, never the page.")
        if _ADDRESS_IN_EXPRESSION.search(value):
            self.add("remote_data", f"{path} holds an address; an expression here loads nothing.")


def problems(payload: Any, *, max_bytes: int = MAX_PAYLOAD_BYTES) -> list[tuple[str, str]]:
    """Every ``(code, sentence)`` problem with a Hermes-wrapped Vega-Lite *payload*; empty when it is accepted."""
    if not isinstance(payload, dict):
        return [("invalid_spec", "A Vega-Lite view is an object {provenance, unit, as_of, spec}.")]
    found = list(_honesty(payload))
    if extra := sorted(set(payload) - set(_WRAPPER)):
        found.append(("invalid_spec", f"The Vega-Lite wrapper takes provenance, unit, as_of and spec only; it has "
                      f"{', '.join(str(key)[:30] for key in extra[:5])}."))
    spec = payload.get("spec")
    if not isinstance(spec, dict):
        return found + [("invalid_spec", "spec is the Vega-Lite specification: a JSON object.")]
    if (size := payload_bytes(payload)) > max_bytes:
        return found + [("too_large", f"The Vega-Lite view is {size} bytes; the limit is {max_bytes}. Aggregate the "
                         "rows first (a transform cannot shrink what is sent).")]
    walk = _Walk(spec)
    walk.view(spec, "spec", 1)
    if not any(key in spec for key in _DRAWS):
        walk.add("invalid_spec", "spec draws nothing: give it a mark, layer, facet, repeat or concat.")
    if walk.rows > MAX_ROWS:
        walk.add("too_large", f"The view holds {walk.rows} inline rows; the most is {MAX_ROWS}. Aggregate them first.")
    if walk.views > MAX_VIEWS:
        walk.add("invalid_spec", f"The spec has {walk.views} views; the most is {MAX_VIEWS}.")
    # Outside-the-view and remote-data problems first: they are the ones that must never pass.
    order = {"remote_data": 0, "outside_view": 1, "missing_provenance": 2, "too_large": 3, "invalid_spec": 4}
    return sorted(found + walk.found, key=lambda item: order[item[0]])


def check(payload: Any, *, max_bytes: int = MAX_PAYLOAD_BYTES) -> dict:
    """*payload* when it is accepted, or :class:`VegaLiteError` with sentences for the model that wrote it."""
    if found := problems(payload, max_bytes=max_bytes):
        raise VegaLiteError(found)
    return payload


def size_hint(payload: Any) -> dict | None:
    """The ``size_hint`` of a stored Vega-Lite surface: one chart block whose aspect is the top view's own
    ``width`` / ``height``, when it gives both as numbers and draws one view (a mark or layers). ``None``
    otherwise: a facet, a repeat or a concat sizes itself in the page, and a guess would be wrong."""
    spec = payload.get("spec") if isinstance(payload, dict) else None
    if not isinstance(spec, dict) or not any(key in spec for key in ("mark", "layer")) or any(
            key in spec for key in ("facet", "repeat", "concat", "hconcat", "vconcat")):
        return None
    width, height = spec.get("width"), spec.get("height")
    if not all(isinstance(v, (int, float)) and not isinstance(v, bool) and v > 0 for v in (width, height)):
        return None
    return {"v": 1, "blocks": [{"kind": "chart", "aspect": round(min(max(width / height, 0.25), 8.0), 2)}]}
