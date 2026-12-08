"""Antigravity as a chat model (route A of openspec gemini-chat-routes): its names, its runtime, its chat
settings, the model list read from ``agy`` and the model picker row.

Route A runs a chat's whole turn in the owner's signed-in ``agy acp`` (agent/antigravity_runtime.py), paid by
the Antigravity subscription. It is never confused with the metered Gemini API (provider ``gemini``): its own
provider name, its own runtime with no credential (GR1, GR12), and labels Subscription and Experimental
wherever it is named. The model list comes from a no-prompt probe (``initialize``, ``session/new``,
``session/close``; no inference), cached per ``agy`` path and version and refreshed by the picker's refresh
(GR10). Nothing here sends a prompt.
"""

from __future__ import annotations

import contextlib
import json
import logging
import threading
import time
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, Mapping, Optional

logger = logging.getLogger(__name__)

PROVIDER = "antigravity"
NAMES = frozenset({"antigravity", "antigravity-acp", "agy"})
BASE_URL = "acp://agy"
LABEL = "Antigravity"
#: Billing labels the picker shows for this route (the app's model sheet and the Gemini settings page).
ROUTE_LABELS = ("subscription", "experimental")

NOT_INSTALLED = "Install Antigravity CLI on the Mac"
NOT_SIGNED_IN = "Antigravity is not signed in. Run `agy` once on the Mac to sign in."
API_KEY_SIGN_IN = "Antigravity is signed in with an API key; this route runs only on the subscription"
NOT_PROBED = "Refresh the model list to load Antigravity's models."

DEFAULT_IDLE_TIMEOUT_SECONDS = 1800.0
DEFAULT_MAX_CHAT_SESSIONS = 3

#: The models the recorded agy 1.5.21 handshake advertised (tests/fixtures/antigravity_acp/handshake_1_5_21.json).
#: Used only to resolve a typed model id before the first probe; the picker lists what agy advertises.
RECORDED_MODELS = ("gemini-4-neon", "gemini-4-carbon", "gemini-4-hydrogen", "gemini-pro-orchestrator-neon",
                   "gemini-pro-orchestrator", "gemini-pro-orchestrator-argon", "claude-opus-5-5",
                   "claude-sonnet-5-5")


def is_antigravity_provider(name: Any) -> bool:
    return str(name or "").strip().lower() in NAMES


def antigravity_runtime(requested_provider: str = PROVIDER) -> dict[str, Any]:
    """The resolved runtime for a chat on route A. ``api_key`` is the no-credential placeholder: agy signs in
    itself and Hermes never passes it a key."""
    return {"provider": PROVIDER, "api_mode": "antigravity_acp", "base_url": BASE_URL,
            "api_key": "no-key-required", "source": "agy", "requested_provider": requested_provider}


# -- settings ---------------------------------------------------------------------------------------

@dataclass(frozen=True)
class ChatRouteSettings:
    """``providers.antigravity`` over the delegation launch settings (command, sandbox, add_dirs, timeouts)."""

    launch: Any  # tools.external_worker_runtime.AntigravitySettings, idle timeout set to the chat's
    max_chat_sessions: int = DEFAULT_MAX_CHAT_SESSIONS
    default_model: Optional[str] = None
    default_effort: Optional[str] = None

    @property
    def idle_timeout_seconds(self) -> float:
        return float(self.launch.idle_timeout_seconds)


def _load_config() -> dict:
    try:
        from hermes_cli.config import load_config_readonly
        cfg = load_config_readonly()
        return cfg if isinstance(cfg, dict) else {}
    except Exception:
        return {}


def _positive(raw: Any) -> Optional[float]:
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return None
    return value if value > 0 else None


def chat_settings(config: Optional[Mapping[str, Any]] = None) -> ChatRouteSettings:
    """The chat route's settings. The launch is the delegation one (threads and chats start ``agy`` the same
    way), with the chat's own idle timeout (default 1800 s); the chat cap is counted apart from ``max_workers``."""
    from tools.external_worker_runtime import antigravity_settings
    cfg = dict(config) if isinstance(config, Mapping) else _load_config()
    launch = antigravity_settings(cfg.get("delegation") if isinstance(cfg.get("delegation"), Mapping) else {})
    providers = cfg.get("providers") if isinstance(cfg.get("providers"), Mapping) else {}
    own = providers.get(PROVIDER) if isinstance(providers.get(PROVIDER), Mapping) else {}
    idle = _positive(own.get("idle_timeout_seconds")) or DEFAULT_IDLE_TIMEOUT_SECONDS
    try:
        cap = max(1, int(own.get("max_chat_sessions") or DEFAULT_MAX_CHAT_SESSIONS))
    except (TypeError, ValueError):
        cap = DEFAULT_MAX_CHAT_SESSIONS
    text = lambda key: (str(own.get(key)).strip() or None) if own.get(key) else None
    return ChatRouteSettings(replace(launch, idle_timeout_seconds=idle), cap, text("default_model"),
                             text("default_effort"))


# -- model list (GR10) --------------------------------------------------------------------------------

@dataclass(frozen=True)
class ModelList:
    """What one probe read from ``agy``'s advertised options."""

    models: tuple[tuple[str, str], ...]  # (id, name) as agy names them
    efforts: tuple[str, ...]
    current_model: Optional[str]
    current_effort: Optional[str]
    agent_version: Optional[str]

    @property
    def ids(self) -> list[str]:
        return [model_id for model_id, _ in self.models]

    def to_json(self) -> dict:
        return {"models": [list(m) for m in self.models], "efforts": list(self.efforts),
                "current_model": self.current_model, "current_effort": self.current_effort,
                "agent_version": self.agent_version}

    @classmethod
    def from_json(cls, data: Mapping[str, Any]) -> ModelList:
        return cls(tuple((str(m[0]), str(m[1])) for m in data.get("models") or [] if isinstance(m, list) and m),
                   tuple(str(e) for e in data.get("efforts") or []), data.get("current_model"),
                   data.get("current_effort"), data.get("agent_version"))


def model_list_from_options(config_options: list[dict], agent_version: Optional[str]) -> ModelList:
    from agent.transports.antigravity_acp_options import EFFORT_CATEGORY, MODEL_CATEGORY, find_option
    model, effort = find_option(config_options, MODEL_CATEGORY), find_option(config_options, EFFORT_CATEGORY)
    values = lambda option: [v for v in (option or {}).get("options") or []
                             if isinstance(v, dict) and v.get("value") is not None]
    return ModelList(tuple((str(v["value"]), str(v.get("name") or v["value"])) for v in values(model)),
                     tuple(str(v["value"]) for v in values(effort)),
                     str(model["currentValue"]) if model and model.get("currentValue") else None,
                     str(effort["currentValue"]) if effort and effort.get("currentValue") else None, agent_version)


def probe_models(launch: Any, executable: str, agent_version: Optional[str]) -> ModelList:
    """One no-prompt probe: spawn ``agy acp``, ``initialize``, ``session/new`` (no MCP servers), read the
    options, ``session/close``. Raises :class:`AntigravityWorkerError` (stage ``auth`` when not signed in or
    signed in with an API key). Never sends ``session/prompt`` or ``authenticate``."""
    import tempfile

    from agent.transports.antigravity_acp_session import AntigravitySession
    from hermes_constants import get_hermes_home
    with tempfile.TemporaryDirectory(prefix="agy-probe-") as cwd:
        session = AntigravitySession(launch, executable, agent_version, cwd=cwd, owner_home=str(get_hermes_home()),
                                     require_subscription=True)
        try:
            session.start()
            return model_list_from_options(session.config_options, session.agent_version)
        finally:
            session.close("probe")


_cache: dict[tuple[str, str], ModelList] = {}
_failures: dict[tuple[str, str], str] = {}  # the last probe's refusal (not signed in, API key) per agy
_cache_lock = threading.Lock()


def _cache_file() -> Path:
    from hermes_constants import get_hermes_home
    return Path(get_hermes_home()) / "cache" / "antigravity" / "models.json"


def _cache_key(path: str, version: Optional[str]) -> tuple[str, str]:
    return (str(path), str(version or ""))


def _read_disk() -> dict:
    with contextlib.suppress(OSError, ValueError):
        data = json.loads(_cache_file().read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    return {}


def _store(key: tuple[str, str], models: Optional[ModelList], failure: Optional[str]) -> None:
    with _cache_lock:
        if models is not None:
            _cache[key] = models
            _failures.pop(key, None)
        if failure is not None:
            _failures[key] = failure
    if models is None:
        return
    with contextlib.suppress(OSError):  # the cache is a convenience: no write failure reaches the picker
        data = _read_disk()
        data["\0".join(key)] = {**models.to_json(), "probed_at": time.time()}
        path = _cache_file()
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(data), encoding="utf-8")


def cached_models(key: tuple[str, str]) -> Optional[ModelList]:
    with _cache_lock:
        if key in _cache:
            return _cache[key]
    entry = _read_disk().get("\0".join(key))
    if isinstance(entry, dict):
        models = ModelList.from_json(entry)
        with _cache_lock:
            _cache.setdefault(key, models)
        return models
    return None


def _failure_text(exc: Exception) -> str:
    from agent.transports.antigravity_acp import AntigravityWorkerError
    if isinstance(exc, AntigravityWorkerError) and exc.stage == "auth":
        return API_KEY_SIGN_IN if API_KEY_SIGN_IN in str(exc) else NOT_SIGNED_IN
    return f"Antigravity could not list its models: {exc}"


def record_failure(executable: str, version: Optional[str], exc: Exception) -> None:
    """A chat start-up refusal (not signed in, API key) also marks the picker row until the next refresh."""
    _store(_cache_key(executable, version), None, _failure_text(exc))


def _probe_into_cache(launch: Any, path: str, version: Optional[str]) -> None:
    key = _cache_key(path, version)
    try:
        _store(key, probe_models(launch, path, version), None)
    except Exception as exc:
        logger.info("Antigravity model probe failed: %s", exc)
        _store(key, None, _failure_text(exc))


def record_session_models(executable: str, version: Optional[str], config_options: list[dict]) -> None:
    """A chat session's handshake advertised the same options a probe reads: keep them as the picker's list."""
    models = model_list_from_options(config_options, version)
    if models.ids:
        _store(_cache_key(executable, version), models, None)


@dataclass(frozen=True)
class RouteStatus:
    available: bool
    reason: Optional[str] = None
    models: Optional[ModelList] = None
    path: Optional[str] = None
    version: Optional[str] = None


def _probe_allowed(launch: Any) -> bool:
    """The test harness never starts the owner's installed agy: under it a probe runs only for a command a test
    named (the fake agy shim)."""
    import os
    return not os.environ.get("HERMES_TEST_ISOLATION") or str(launch.command) != "agy"


def route_status(config: Optional[Mapping[str, Any]] = None, *, refresh: bool = False) -> RouteStatus:
    """Whether route A can run now, and its models. ``refresh`` (the picker's refresh) probes agy at once; a
    normal read uses the last list (a probe's, or a chat session's handshake) and starts nothing."""
    from tools.external_worker_runtime import probe_antigravity
    settings = chat_settings(config)
    availability = probe_antigravity(settings.launch)
    if not availability.ok:  # missing, unusable or older than the tested 1.5.21 (GR11); or turned off
        disabled = settings.launch.enabled == "false"
        return RouteStatus(False, availability.error if disabled else NOT_INSTALLED, path=availability.path,
                           version=availability.version)
    path, version = str(availability.path), availability.version
    key = _cache_key(path, version)
    if refresh and _probe_allowed(settings.launch):
        _probe_into_cache(settings.launch, path, version)
    with _cache_lock:
        failure = _failures.get(key)
    models = cached_models(key)
    if failure:
        return RouteStatus(False, failure, models, path, version)
    if models is None:
        return RouteStatus(False, NOT_PROBED, None, path, version)
    return RouteStatus(True, None, models, path, version)


def advertised_model_ids(config: Optional[Mapping[str, Any]] = None) -> list[str]:
    """Model ids route A offers, for resolving a typed id: the probed list when one is cached, else the
    recorded defaults. Never probes."""
    from tools.external_worker_runtime import probe_antigravity
    try:
        availability = probe_antigravity(chat_settings(config).launch)
        models = cached_models(_cache_key(str(availability.path), availability.version)) if availability.ok else None
    except Exception:
        models = None
    return models.ids if models is not None and models.ids else list(RECORDED_MODELS)


def clear_cache() -> None:
    """Tests: forget every probed list and refusal (the disk copy lives in the profile's cache folder)."""
    with _cache_lock:
        _cache.clear()
        _failures.clear()


# -- picker row (GR1, GR10, GR18) --------------------------------------------------------------------

def inventory_row(current_provider: str = "", current_model: str = "", *, refresh: bool = False,
                  config: Optional[Mapping[str, Any]] = None) -> dict[str, Any]:
    """The ``antigravity`` provider row of the model picker: its models and thinking levels as agy advertises
    them, the route labels, and, when it cannot run, ``available: False`` with ``unavailable_reason``."""
    try:
        status = route_status(config, refresh=refresh)
    except Exception as exc:  # the picker must never fail on this row
        logger.debug("Antigravity route status failed", exc_info=True)
        status = RouteStatus(False, f"Antigravity could not list its models: {exc}")
    models = status.models
    ids = models.ids if models is not None else []
    settings = chat_settings(config)
    efforts = list(models.efforts) if models is not None else []
    default_model = settings.default_model or (models.current_model if models is not None else None)
    return {
        "slug": PROVIDER, "name": LABEL, "is_current": is_antigravity_provider(current_provider),
        "is_user_defined": False, "models": ids, "total_models": len(ids), "source": "antigravity",
        "api_url": BASE_URL, "authenticated": status.available, "auth_type": "subscription",
        "route_labels": list(ROUTE_LABELS), "available": status.available,
        "unavailable_reason": None if status.available else status.reason,
        "model_names": {model_id: name for model_id, name in (models.models if models is not None else ())},
        "reasoning_efforts": efforts, "default_model": default_model, "agent_version": status.version,
        "capabilities": {model_id: {"fast": False, "reasoning": bool(efforts), "supported_efforts": efforts}
                         for model_id in ids},
        "featured_models": [], "warning": None,
    }


def with_inventory_row(rows: list[dict], current_provider: str = "", current_model: str = "", *,
                       refresh: bool = False) -> list[dict]:
    """``rows`` with the Antigravity row in place of any generic one (current first, else last)."""
    row = inventory_row(current_provider, current_model, refresh=refresh)
    rest = [r for r in rows if not is_antigravity_provider(r.get("slug"))]
    return [row, *rest] if row["is_current"] else [*rest, row]


# -- model id resolution (GR1) ------------------------------------------------------------------------

GEMINI_PROVIDER = "gemini"


def ambiguous_text(model: str) -> str:
    return (f"`{model}` is offered by both Antigravity (Subscription) and the Gemini API (Metered). Choose one: "
            f"/model {model} --provider antigravity, or /model {model} --provider gemini.")


def _metered_move_text(model: str) -> str:
    return (f"Antigravity does not offer `{model}`, and this chat will not move to the metered Gemini API by "
            f"itself. To use it there, name the route: /model {model} --provider gemini.")


def antigravity_offers(model: str) -> bool:
    wanted = str(model or "").strip().lower()
    return bool(wanted) and wanted in {m.lower() for m in advertised_model_ids()}


def gemini_offers(model: str) -> bool:
    """Whether the Gemini API route offers ``model``: route B's own models (agent/gemini_route.py, GR16) or the
    provider's static catalog. Never a network call."""
    wanted = str(model or "").strip().lower()
    try:
        from agent.gemini_route import MODELS
        if wanted in {m.lower() for m in MODELS}:
            return True
    except Exception:
        pass
    try:
        from hermes_cli.models import _model_in_provider_catalog
        return _model_in_provider_catalog(wanted, {GEMINI_PROVIDER})
    except Exception:
        return False


def _is_gemini(provider: Any) -> bool:
    try:
        from agent.gemini_route import is_gemini_provider
        return is_gemini_provider(provider)
    except Exception:
        return str(provider or "").strip().lower() == GEMINI_PROVIDER


def route_before_detection(model: str, current_provider: str) -> tuple[Optional[str], Optional[str]]:
    """``(provider, error)`` for a bare model id typed with no provider, before catalog guessing: an id agy
    advertises stays on Antigravity when the chat is on it; an id both routes offer stays on the chat's route
    when that is one of them, else is ambiguous (the gateway does not choose). ``(None, None)``: no opinion."""
    if not antigravity_offers(model):
        return None, None
    if is_antigravity_provider(current_provider):
        return PROVIDER, None
    if gemini_offers(model):
        return (GEMINI_PROVIDER, None) if _is_gemini(current_provider) else (None, ambiguous_text(model))
    return None, None


def route_after_detection(model: str, current_provider: str, detected: Optional[str]) -> tuple[Optional[str],
                                                                                              Optional[str]]:
    """A guess that landed on the Gemini API: an id agy advertises never resolves there (it is Antigravity's),
    and a chat on Antigravity never moves to the metered route on a bare id."""
    if not _is_gemini(detected) or _is_gemini(current_provider):
        return None, None
    if antigravity_offers(model):
        return PROVIDER, None
    if is_antigravity_provider(current_provider):
        return None, _metered_move_text(model)
    return None, None


def account_status() -> dict[str, Any]:
    """The desktop Accounts card's status, from what Hermes last learned (no subprocess, no network): signed in
    once a probe or a chat session read agy's models; not when the last attempt was refused."""
    with _cache_lock:
        refused = next(iter(_failures.values()), None)
        known = bool(_cache)
    known = known or bool(_read_disk())
    return {"logged_in": known and not refused, "configured": known, "source": "agy",
            "source_label": "Antigravity CLI sign-in", **({"error": refused} if refused else {})}
