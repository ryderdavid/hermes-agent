"""Model and thinking-level selection from the session options ``agy acp`` advertises.

agy 1.5.21 advertises ACP ``configOptions`` (``id``, ``name``, ``category``, ``currentValue``,
``options[{value, name}]``) set through ``session/set_config_option``; the recorded handshake
(tests/fixtures/antigravity_acp/handshake_1_5_21.json) pins it. It also sends the older ``models``
block. Hermes uses it to recognize combined model/effort identifiers, but writes only advertised
``configOptions``. Known model aliases resolve only to advertised IDs.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any, Callable, Optional

from agent.transports.antigravity_acp import AntigravityACPError, AntigravityWorkerError

MODEL_CATEGORY = "model"
EFFORT_CATEGORY = "thought_level"
MODE_CATEGORY = "mode"
#: agy's mode that asks before edits and commands; a chat runs only in it (gemini-chat-routes GR6).
DEFAULT_MODE = "default"
_STAGE = {MODEL_CATEGORY: "model_selection", EFFORT_CATEGORY: "effort_selection"}
_LABEL = {MODEL_CATEGORY: "model", EFFORT_CATEGORY: "thinking level"}
_MODEL_ALIASES = {
    "gemini neon": "gemini-4-neon",
    "gemini carbon": "gemini-4-carbon",
    "gemini hydrogen": "gemini-4-hydrogen",
}


@dataclass(frozen=True)
class Requested:
    """A requested option value and where it came from (``explicit`` | ``route_default``); None = not requested."""

    value: Optional[str]
    source: str = "explicit"


def find_option(config_options: list[dict], category: str) -> Optional[dict]:
    """The single advertised select option of ``category`` (None when absent)."""
    hits = [o for o in config_options or [] if isinstance(o, dict) and o.get("category") == category]
    return hits[0] if len(hits) == 1 else None


def _norm(text: Any) -> str:
    return re.sub(r"\s+", " ", str(text or "")).strip().casefold()


def describe_values(option: Optional[dict]) -> str:
    if not option:
        return "none advertised"
    return ", ".join(f"{v.get('value')} ({v.get('name')})" for v in option.get("options") or []
                     if isinstance(v, dict)) or "none advertised"


def _matching_values(option: dict, requested: str, category: str) -> list[dict]:
    values = [v for v in option.get("options") or [] if isinstance(v, dict) and v.get("value") is not None]
    exact = [v for v in values if str(v["value"]) == requested]
    normalized = _norm(requested)
    hits = exact or [v for v in values if _norm(v.get("name")) == normalized]
    if not hits and category == MODEL_CATEGORY and (alias := _MODEL_ALIASES.get(normalized)):
        hits = [v for v in values if v["value"] == alias]
    return hits


def match_value(option: dict, requested: str, category: str) -> str:
    """Resolve an exact ID, normalized display name, or known model alias. Never guess."""
    hits = _matching_values(option, requested, category)
    if len(hits) == 1:
        return str(hits[0]["value"])
    why = "matches several advertised values" if hits else "is not advertised"
    raise AntigravityWorkerError(_STAGE[category], (
        f"Antigravity {_LABEL[category]} {requested!r} {why}. Advertised: {describe_values(option)}. "
        f"Use one of these exactly; no other {_LABEL[category]} was tried."))


def _current(config_options: list[dict], category: str) -> Optional[str]:
    option = find_option(config_options, category)
    value = option.get("currentValue") if option else None
    return None if value is None else str(value)


def _set_and_confirm(request: Callable[[str, dict], dict], session_id: str, config_options: list[dict],
                     category: str, requested: str) -> list[dict]:
    option = find_option(config_options, category)
    if option is None:
        raise AntigravityWorkerError(_STAGE[category], (
            f"Antigravity advertises no {_LABEL[category]} option, so {requested!r} cannot be selected. "
            f"No flag or other mechanism was tried."))
    value = match_value(option, requested, category)
    try:
        result = request("session/set_config_option",
                         {"sessionId": session_id, "configId": option["id"], "value": value})
    except AntigravityACPError as exc:
        raise AntigravityWorkerError(_STAGE[category], (
            f"Antigravity rejected {_LABEL[category]} {value!r} (requested {requested!r}): {exc}. "
            f"Reported current value: {_current(config_options, category)!r}.")) from exc
    updated = result.get("configOptions") if isinstance(result, dict) else None
    updated = updated if isinstance(updated, list) else config_options
    reported = _current(updated, category)
    if reported != value:
        raise AntigravityWorkerError(_STAGE[category], (
            f"Antigravity did not acknowledge {_LABEL[category]} {value!r}: requested {requested!r}, "
            f"server reports {reported!r}. The worker was stopped before any prompt."))
    return updated


def _combined_selection(options: list[dict], legacy_models: list[dict], requested: str) -> Optional[tuple[str, str]]:
    model = find_option(options, MODEL_CATEGORY)
    effort = find_option(options, EFFORT_CATEGORY)
    if not model or not effort:
        return None
    legacy_ids = {row['modelId'] for row in legacy_models
                  if isinstance(row, dict) and isinstance(row.get('modelId'), str)
                  and (row['modelId'] == requested or _norm(row.get('name')) == _norm(requested))}
    candidates = {(m['value'], e['value']) for m in model.get('options', []) for e in effort.get('options', [])
                  if isinstance(m, dict) and isinstance(m.get('value'), str)
                  and isinstance(e, dict) and isinstance(e.get('value'), str)
                  and f"{m['value']}-{e['value']}" in legacy_ids}
    if len(candidates) > 1:
        raise AntigravityWorkerError('model_selection', f'Antigravity model {requested!r} matches several advertised model/effort pairs.')
    return next(iter(candidates), None)


def select_options(request: Callable[[str, dict], dict], session_id: str, config_options: list[dict],
                   model: Requested, effort: Requested, *,
                   legacy_models: Optional[list[dict]] = None) -> tuple[dict, dict, list[dict]]:
    """Apply the requested model then thinking level (the level list is re-read after a model change)
    and return ``(model provenance, effort provenance, final config options)``. Nothing is sent for an
    option that was not requested; its reported current value is recorded as Antigravity's default."""
    options = list(config_options or [])
    if model.value:
        selected_model = model.value
        model_option = find_option(options, MODEL_CATEGORY)
        if model_option is not None and not _matching_values(model_option, model.value, MODEL_CATEGORY):
            pair = _combined_selection(options, legacy_models or [], model.value)
            if pair is not None:
                selected_model, combined_effort = pair
                if effort.value and effort.source == model.source:
                    effort_option = find_option(options, EFFORT_CATEGORY)
                    assert effort_option is not None
                    if match_value(effort_option, effort.value, EFFORT_CATEGORY) != combined_effort:
                        raise AntigravityWorkerError("effort_selection",
                                                     "Conflicting Antigravity thinking levels in model and effort fields.")
                if not effort.value or (model.source == "explicit" and effort.source != "explicit"):
                    effort = Requested(combined_effort, model.source)
        options = _set_and_confirm(request, session_id, options, MODEL_CATEGORY, selected_model)
        model_prov = {"requested": model.value, "value": _current(options, MODEL_CATEGORY),
                      "source": model.source, "confirmed": True}
    else:
        model_prov = {"requested": None, "value": _current(options, MODEL_CATEGORY),
                      "source": "antigravity_default", "confirmed": False}
    if effort.value:
        options = _set_and_confirm(request, session_id, options, EFFORT_CATEGORY, effort.value)
        effort_prov = {"requested": effort.value, "value": _current(options, EFFORT_CATEGORY),
                       "source": effort.source, "state": "acknowledged"}
    elif find_option(options, EFFORT_CATEGORY) is None:
        effort_prov = {"requested": None, "value": None, "source": "antigravity_default", "state": "unavailable"}
    else:
        effort_prov = {"requested": None, "value": _current(options, EFFORT_CATEGORY),
                       "source": "antigravity_default", "state": "antigravity_default"}
    return model_prov, effort_prov, options


def ensure_default_mode(request: Callable[[str, dict], dict], session_id: str,
                        config_options: list[dict]) -> tuple[Optional[str], list[dict]]:
    """Set agy's ``mode`` option to ``default`` (asks before edits and commands) and confirm it (GR6). Returns
    ``(reported mode or None when no mode option is advertised, final config options)``. Never selects
    ``accept-edits`` or ``auto``; a session that reports another mode afterwards is refused."""
    options = list(config_options or [])
    option = find_option(options, MODE_CATEGORY)
    if option is None:
        return None, options
    try:
        result = request("session/set_config_option",
                         {"sessionId": session_id, "configId": option["id"], "value": DEFAULT_MODE})
    except AntigravityACPError as exc:
        result = None
        refused = f" agy refused it: {exc}."
    else:
        refused = ""
    updated = result.get("configOptions") if isinstance(result, dict) else None
    options = updated if isinstance(updated, list) else options
    reported = _current(options, MODE_CATEGORY)
    if reported != DEFAULT_MODE:
        raise AntigravityWorkerError("mode_selection", (
            f"Antigravity reports mode {reported!r} instead of {DEFAULT_MODE!r} (ask before edits and commands), so "
            f"this chat did not start.{refused} Hermes runs Antigravity chats only in its default mode."))
    return reported, options
