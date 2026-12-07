"""A2UI v1.0 input for a surface: compile, check, normalise.

Input is what the model wrote: A2UI Express text, or a JSON array of A2UI v1.0 messages. Output is the
complete message list that rebuilds the surface from nothing, with the A2UI ``surfaceId`` and
``catalogId`` set by the gateway, checked the way a renderer holding the catalog would check it
(``a2ui-agent-sdk``: Express compiler, catalog loader and payload validator), plus the action names
the surface defines. Errors are short and written for the model that has to correct its call.

The SDK is imported inside the functions: a gateway that never draws a surface never loads it.
"""

from __future__ import annotations

import functools
import json
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable, Sequence

from . import catalog_checks
from .envelope import payload_bytes
from .limits import MAX_PAYLOAD_BYTES, NAME_RE

RENDERER = "a2ui"
VERSION = "1.0"
# The Hermes catalog is version 1.1 (openspec hermes-catalog-v1-1, C3-D1): additive over version 1, which is
# kept frozen beside it for viewers that advertise version 1 only.
HERMES_CATALOG_ID = "https://github.com/ryderdavid/hermes-agent/a2ui/catalogs/hermes/v1.1/catalog.json"
HERMES_V1_CATALOG_ID = "https://github.com/ryderdavid/hermes-agent/a2ui/catalogs/hermes/v1/catalog.json"
BASIC_CATALOG_ID = "https://a2ui.org/specification/v1_0/catalogs/basic/catalog.json"
HERMES_CATALOG_PATH = Path(__file__).parent / "catalogs" / "hermes_v1.json"
HERMES_V1_CATALOG_PATH = Path(__file__).parent / "catalogs" / "hermes_v1_0.json"
# What version 1.1 added to the components of version 1: (component, path to a list of objects or "") ->
# properties. A write for a version-1-only viewer drops them, so that viewer gets a version 1 payload.
_V1_1_ONLY = {("Chart", ""): ("provenance", "unit", "as_of"), ("Chart", "series"): ("provenance", "level"),
              ("Chart", "series.points"): ("interval",), ("Metric", ""): ("provenance", "unit", "as_of"),
              ("Sparkline", ""): ("provenance", "unit", "as_of"), ("Diagram", ""): ("relayout", "frames")}
# Components version 1.1 added. A version-1-only viewer cannot draw them, so a write that uses one is refused
# for that viewer (the model is told what to draw instead) and a streamed part that holds one is never sent.
_V1_1_COMPONENTS = {"Sequence": "a Diagram or a Table of the steps in order"}
# The Diagram lists, by catalog (C3-D8): version 1.1 takes up to 200 nodes, which the app opens in the canvas over
# 40; version 1 takes 40. (component, path to the list) -> the most. Over it, a write is refused with one plain
# sentence before the schema's own message, and a streamed part for a version-1-only viewer is never sent.
_LIST_LIMITS = {("Diagram", "nodes"): 200, ("Diagram", "edges"): 400, ("Diagram", "groups.members"): 200}
_V1_LIMITS = {("Diagram", "nodes"): 40, ("Diagram", "edges"): 80, ("Diagram", "groups.members"): 40}

_ALLOWED_MESSAGES = ("createSurface", "updateComponents", "updateDataModel")
_OTHER_MESSAGES = ("deleteSurface", "callRendererFunction", "agentFunctionResponse")
_WRAPPERS = (re.compile(r"^\s*<a2ui(?:-json)?>\s*(.*?)\s*</a2ui(?:-json)?>\s*$", re.DOTALL),
             re.compile(r"^\s*```[a-zA-Z0-9_-]*\s*\n(.*?)\n?```\s*$", re.DOTALL))
_MAX_ERRORS, _MAX_ERROR_CHARS = 5, 400
_MISSING_HONESTY = re.compile(r"Component '(Chart|Metric|Sparkline)' missing required property '(provenance|unit|as_of)'")


class A2uiError(Exception):
    """A refused payload. ``code`` names the rule that failed (it is what gets logged); ``messages`` are
    for the model and may quote its own input."""

    def __init__(self, code: str, messages: str | Iterable[str]) -> None:
        texts = [messages] if isinstance(messages, str) else list(messages)
        self.code = code
        self.messages = [_clip(text) for text in texts[:_MAX_ERRORS]] or ["The A2UI input was refused."]
        super().__init__(f"{code}: {self.messages[0]}")


@dataclass(frozen=True)
class Compiled:
    messages: list[dict]
    actions: tuple[str, ...]
    catalog_id: str
    size: int

    @property
    def payload(self) -> dict:
        return {"messages": self.messages}


def _clip(text: str) -> str:
    text = " ".join(str(text).split())
    return text if len(text) <= _MAX_ERROR_CHARS else text[:_MAX_ERROR_CHARS - 1].rstrip() + "…"


@functools.cache
def _catalog(catalog_id: str):
    if catalog_id in (HERMES_CATALOG_ID, HERMES_V1_CATALOG_ID):
        from a2ui.processor.catalog_providers import FileSystemCatalogProvider
        path = HERMES_CATALOG_PATH if catalog_id == HERMES_CATALOG_ID else HERMES_V1_CATALOG_PATH
        return FileSystemCatalogProvider(str(path), catalog_id=catalog_id).load()
    if catalog_id == BASIC_CATALOG_ID:
        from a2ui.core.basic_catalog.v1_0 import BasicCatalog
        return BasicCatalog()
    raise KeyError(catalog_id)


def known_catalog_ids() -> tuple[str, ...]:
    """Catalogs this gateway can check a payload against, preferred first."""
    return (HERMES_CATALOG_ID, HERMES_V1_CATALOG_ID, BASIC_CATALOG_ID)


def requires_provenance(catalog_id: str) -> bool:
    """Whether a write against *catalog_id* must say where its numbers come from (Hermes 1.1 and later)."""
    return catalog_id == HERMES_CATALOG_ID


def choose_catalog(advertised: Sequence[str] | None) -> str | None:
    """The catalog a surface is written against: the first this gateway knows among those the viewers
    advertised. ``None`` advertised means no viewer can draw A2UI at all, and the Hermes catalog is used
    so the stored surface is valid for a later viewer. An empty result means the viewers share no catalog
    with this gateway."""
    if advertised is None:
        return HERMES_CATALOG_ID
    return next((catalog for catalog in known_catalog_ids() if catalog in advertised), None)


def component_names(catalog_id: str) -> list[str]:
    return sorted(_catalog(catalog_id).components)


def function_names(catalog_id: str) -> list[str]:
    return sorted(_catalog(catalog_id).functions)


def _unwrap(source: str) -> str:
    for pattern in _WRAPPERS:
        if (match := pattern.match(source)) is not None:
            source = match.group(1)
    return source.strip()


def _parse_json(text: str) -> list:
    try:
        parsed = json.loads(text)
    except json.JSONDecodeError as exc:
        raise A2uiError("malformed_json", f"The a2ui argument starts like JSON but is not valid JSON: {exc.msg} "
                        f"at line {exc.lineno}, column {exc.colno}.") from None
    if isinstance(parsed, dict):
        parsed = [parsed]
    if not isinstance(parsed, list) or not parsed or not all(isinstance(item, dict) for item in parsed):
        raise A2uiError("malformed_json", "As JSON, the a2ui argument must be a non-empty array of A2UI v1.0 "
                        "message objects.")
    return parsed


def _compile_express(text: str, surface_id: str, catalog_id: str) -> list:
    from a2ui.core import A2uiError as SdkError
    from a2ui.inference_formats.express import ExpressParser
    from a2ui.parser.messages import to_message_dicts
    catalog = _express_catalog(catalog_id)
    try:
        compiled = to_message_dicts(ExpressParser([catalog], surface_id=surface_id).compile(text))
    except SdkError as exc:
        from a2ui.core import A2uiParseError
        message = str(getattr(exc, "message", "") or exc).split(" - Help:")[0].split(" expecting {")[0]
        if found := _MISSING_HONESTY.search(message):
            # The SDK stops at the first missing field; name every one, as a JSON payload's refusal does.
            raise A2uiError("missing_provenance", _all_missing_honesty(text, surface_id, catalog_id)
                            or catalog_checks.honesty_sentence(found[1], [found[2]])) from None
        if message.startswith("Unknown component"):
            raise A2uiError("unknown_component", [
                f"A2UI Express: {message.split(' not defined in catalog')[0]}: the app's catalog does not have it.",
                f"Available components: {', '.join(sorted(catalog.components))}."]) from None
        code = "malformed_express" if isinstance(exc, A2uiParseError) else "invalid_express"
        raise A2uiError(code, f"A2UI Express: {message}") from None
    if not compiled or "createSurface" not in compiled[0]:
        raise A2uiError("malformed_express", "A2UI Express: nothing is assigned to `root`. Assign the top "
                        "component to the variable `root`.")
    return compiled


def _all_missing_honesty(text: str, surface_id: str, catalog_id: str) -> list[str]:
    """Every honesty field the Express *text* leaves out, per component, read by compiling it with none of
    them required; empty when it does not compile that way either."""
    from a2ui.core import A2uiError as SdkError
    from a2ui.inference_formats.express import ExpressParser
    from a2ui.parser.messages import to_message_dicts
    try:
        compiled = to_message_dicts(ExpressParser([_lenient_catalog(catalog_id)], surface_id=surface_id).compile(text))
    except SdkError:
        return []
    return catalog_checks.missing_provenance(_components(compiled))


@functools.cache
def _lenient_catalog(catalog_id: str):
    """Hermes 1.1 under *catalog_id* with nothing 1.1 added required (the argument order is unchanged)."""
    from a2ui.processor.catalog_providers import InMemoryCatalogProvider
    document = json.loads(HERMES_CATALOG_PATH.read_text(encoding="utf-8"))
    for (kind, path), names in _V1_1_ONLY.items():
        if not path:
            spec = document["components"][kind]
            spec["required"] = [name for name in spec.get("required", ()) if name not in names]
    return InMemoryCatalogProvider({**document, "$id": catalog_id, "catalogId": catalog_id}, catalog_id=catalog_id).load()


def _express_catalog(catalog_id: str):
    """The catalog Express is compiled with. For a version 1 viewer it is 1.1 (its superset, with the same
    argument order) with nothing 1.1 added required, so Express that names some of the additions compiles;
    they are dropped afterwards (``_downgrade_to_v1``)."""
    return _lenient_catalog(catalog_id) if catalog_id == HERMES_V1_CATALOG_ID else _catalog(catalog_id)


def _normalise(messages: list, surface_id: str, catalog_id: str, data: dict | None) -> list[dict]:
    """One ``createSurface`` first, then updates; the gateway's surface and catalog ids on every message."""
    out: list[dict] = []
    for index, message in enumerate(messages):
        kinds = [key for key in (*_ALLOWED_MESSAGES, *_OTHER_MESSAGES) if key in message]
        if len(kinds) != 1 or not isinstance(message[kinds[0]], dict):
            raise A2uiError("malformed_message", f"Message {index + 1} must hold exactly one of "
                            f"{', '.join(_ALLOWED_MESSAGES)} as an object.")
        kind = kinds[0]
        if kind not in _ALLOWED_MESSAGES:
            raise A2uiError("unsupported_message", f"Message {index + 1} is a {kind}; a surface is made of "
                            f"{', '.join(_ALLOWED_MESSAGES)} only.")
        if str(message.get("version", VERSION)).lstrip("v") != VERSION:
            raise A2uiError("unsupported_version", f"Message {index + 1} has version "
                            f"{_clip(str(message.get('version')))[:20]!r}; only A2UI {VERSION} is accepted.")
        if (kind == "createSurface") != (index == 0):
            raise A2uiError("malformed_message", "The first message, and only the first, must be createSurface: "
                            "a surface is sent whole every time.")
        body = {**message[kind], "surfaceId": surface_id}
        if kind == "createSurface":
            body["catalogId"] = catalog_id
            if data is not None:
                model = body.get("dataModel")
                body["dataModel"] = {**(model if isinstance(model, dict) else {}), **data}
        out.append({**{k: v for k, v in message.items() if k not in (kind, "version")}, "version": VERSION, kind: body})
    return out


def _components(messages: list[dict]) -> Iterable[dict]:
    for message in messages:
        body = message.get("createSurface") or message.get("updateComponents") or {}
        for component in body.get("components") or ():
            if isinstance(component, dict):
                yield component


def _downgrade_to_v1(messages: list[dict]) -> None:
    """Drop, in place, what Hermes 1.1 added from every component, for a viewer that draws version 1 only."""
    def strip(node: Any, path: list[str], names: tuple[str, ...]) -> None:
        if not isinstance(node, dict):
            return
        if not path:
            for name in names:
                node.pop(name, None)
        elif isinstance(items := node.get(path[0]), list):  # a list bound to the data model is left as it is
            for item in items:
                strip(item, path[1:], names)

    for component in _components(messages):
        for (kind, path), names in _V1_1_ONLY.items():
            if component.get("component") == kind:
                strip(component, path.split(".") if path else [], names)


def unknown_components(messages: list[dict], catalog_id: str) -> list[str]:
    """The component types *messages* use that the catalog *catalog_id* does not have, sorted."""
    known = set(component_names(catalog_id))
    return sorted({str(c.get("component")) for c in _components(messages)
                   if isinstance(c.get("component"), str) and c["component"] not in known})


def _longest(node: Any, path: list[str]) -> int:
    value = node.get(path[0]) if isinstance(node, dict) else None
    if not isinstance(value, list):
        return 0
    return len(value) if len(path) == 1 else max((_longest(item, path[1:]) for item in value), default=0)


def over_limits(messages: list[dict], catalog_id: str = HERMES_CATALOG_ID) -> list[str]:
    """Sentences for each Diagram list in *messages* longer than the catalog *catalog_id* takes."""
    v1 = catalog_id == HERMES_V1_CATALOG_ID
    found = []
    for component in _components(messages):
        for (kind, path), most in (_V1_LIMITS if v1 else _LIST_LIMITS).items():
            if component.get("component") != kind or (count := _longest(component, path.split("."))) <= most:
                continue
            what = "members in one group" if path == "groups.members" else path
            if v1:
                found.append(f"This {kind} has {count} {what}; the app showing this chat draws Hermes catalog 1 only, "
                             f"where a {kind} takes at most {most} {what}. Draw the part that matters within that "
                             "and say in text what was left out.")
            else:
                found.append(f"This {kind} has {count} {what}; a {kind} takes at most {most} {what}. Draw the part "
                             "that matters and say in text what was left out.")
    return found


def beyond_v1_limits(messages: list[dict]) -> list[str]:
    """Why *messages* do not fit catalog version 1: a Diagram list longer than version 1 takes."""
    return over_limits(messages, HERMES_V1_CATALOG_ID)


def _check_component_types(messages: list[dict], catalog_id: str) -> None:
    unknown = unknown_components(messages, catalog_id)
    if newer := [name for name in unknown if catalog_id == HERMES_V1_CATALOG_ID and name in _V1_1_COMPONENTS]:
        raise A2uiError("unknown_component", [
            f"{name} is new in Hermes catalog 1.1, and the app showing this chat draws catalog 1 only. Draw "
            f"{_V1_1_COMPONENTS[name]} instead." for name in newer])
    if unknown:
        known = set(component_names(catalog_id))
        raise A2uiError("unknown_component", [
            f"Unknown component {name[:60]!r}: the app's catalog does not have it." for name in unknown[:3]
        ] + [f"Available components: {', '.join(sorted(known))}."])


def _action_names(node: Any, found: list[str]) -> None:
    if isinstance(node, dict):
        event = node.get("event")
        if isinstance(event, dict) and isinstance(event.get("name"), str) and event["name"] not in found:
            found.append(event["name"])
        for value in node.values():
            _action_names(value, found)
    elif isinstance(node, list):
        for value in node:
            _action_names(value, found)


def compile_surface(source: str, *, surface_id: str, catalog_id: str = HERMES_CATALOG_ID,
                    data: dict | None = None, max_payload_bytes: int = MAX_PAYLOAD_BYTES) -> Compiled:
    """Validated wire messages for *source*, or :class:`A2uiError`."""
    from a2ui.core import A2uiError as SdkError
    from a2ui.utils.renderer_state import validate_payload

    text = _unwrap(source or "")
    if not text:
        raise A2uiError("empty", "The a2ui argument is empty. Write A2UI Express, or a JSON array of A2UI v1.0 "
                        "messages.")
    catalog = _catalog(catalog_id)
    raw = _parse_json(text) if text[0] in "[{" else _compile_express(text, surface_id, catalog_id)
    if not raw:
        raise A2uiError("empty", "The a2ui argument defines no surface. Assign the top component to `root`.")
    messages = _normalise(raw, surface_id, catalog_id, data)
    if catalog_id == HERMES_V1_CATALOG_ID:
        _downgrade_to_v1(messages)
    _check_component_types(messages, catalog_id)
    if catalog_id != BASIC_CATALOG_ID and (over := over_limits(messages, catalog_id)):
        raise A2uiError("invalid_payload", over)
    # Plain sentences before the schema's own messages, for the rules a model most often breaks.
    if requires_provenance(catalog_id) and (missing := catalog_checks.missing_provenance(_components(messages))):
        raise A2uiError("missing_provenance", missing)
    model = messages[0]["createSurface"].get("dataModel")
    if unfit := catalog_checks.unfit_charts(_components(messages), model):
        raise A2uiError("invalid_payload", unfit)
    try:
        validate_payload([catalog], messages)
    except SdkError as exc:
        raise A2uiError("invalid_payload", f"A2UI validation: {exc}") from None
    if found := catalog_checks.problems(_components(messages), model):
        raise A2uiError("invalid_payload", found)
    size = payload_bytes({"messages": messages})
    if size > max_payload_bytes:
        raise A2uiError("too_large", f"The surface is {size} bytes; the limit is {max_payload_bytes}. Show less, "
                        "or split it into several surfaces.")
    actions: list[str] = []
    for component in _components(messages):
        _action_names(component, actions)
    # An action's name is written into the block the agent later reads: it is an identifier, never free text.
    if bad := [name for name in actions if not NAME_RE.fullmatch(name)]:
        raise A2uiError("invalid_action_name", [
            f"Event name {name[:60]!r} is not a short identifier: use a lowercase letter, then up to 47 "
            "lowercase letters, digits or underscores (for example pick_option)." for name in bad[:3]])
    return Compiled(messages=messages, actions=tuple(actions), catalog_id=catalog_id, size=size)
