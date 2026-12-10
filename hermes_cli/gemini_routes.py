"""Settings for both Gemini routes, shared by the ``gemini.*`` RPC methods and ``/api/gemini/...`` (GR19).

* :func:`routes_payload` — both routes' state for the app's Gemini page.
* :func:`validate_changes` — a ``gemini.routes.set`` body as dotted config updates. A key value is
  refused wherever it appears; only an ``op://`` reference is stored.
* :func:`run_key_test` — read the key through 1Password Connect and make one free call (list models).
* :func:`usage_payload` — this month's ledger totals by day and by session.

No payload built here ever carries the key.
"""

from __future__ import annotations

import logging
import re
from typing import Any, Optional

import httpx

logger = logging.getLogger(__name__)

# Field names that could carry the key itself: refused outright, never stored.
_KEY_FIELDS = frozenset({"api_key", "apikey", "key", "key_value", "secret", "token", "value", "password", "credential"})
_KEY_SHAPES = (re.compile(r"^AIza[0-9A-Za-z_-]{20,}$"), re.compile(r"^AQ\.[0-9A-Za-z_.-]{20,}$"))
KEY_REFUSED = "The Gemini API key itself is never accepted; enter its 1Password reference (op://vault/item/field)."
_ANTIGRAVITY_IDLE_DEFAULT = 1800

_GEMINI_FIELDS = {"enabled", "key_ref", "default_model", "monthly_usd", "at_limit", "fallback_model", "allow"}
_ANTIGRAVITY_FIELDS = {"default_model", "idle_timeout_seconds"}


class RouteSettingsError(ValueError):
    """A ``gemini.routes.set`` body that cannot be applied; nothing was written."""


def _contains_key_field(value: Any) -> bool:
    if isinstance(value, dict):
        return any(str(k).strip().lower() in _KEY_FIELDS or _contains_key_field(v) for k, v in value.items())
    if isinstance(value, list):
        return any(_contains_key_field(v) for v in value)
    if isinstance(value, str):
        return any(shape.match(value.strip()) for shape in _KEY_SHAPES)
    return False


def _model_id(value: Any, field: str) -> str:
    text = str(value or "").strip()
    if not text or len(text) > 200 or any(c.isspace() for c in text):
        raise RouteSettingsError(f"{field} must be a model id")
    return text


def validate_changes(params: dict[str, Any]) -> dict[str, Any]:
    """Dotted config updates for a ``gemini.routes.set`` body, or :class:`RouteSettingsError`."""
    from agent import gemini_route
    from agent.onepassword_connect import is_reference
    body = {k: v for k, v in (params or {}).items() if k not in ("profile", "session_id")}
    if _contains_key_field(body):
        raise RouteSettingsError(KEY_REFUSED)
    unknown = set(body) - {"gemini_api", "antigravity"}
    if unknown:
        raise RouteSettingsError(f"unknown fields: {', '.join(sorted(unknown))}")
    updates: dict[str, Any] = {}
    api = body.get("gemini_api") or {}
    if not isinstance(api, dict) or set(api) - _GEMINI_FIELDS:
        raise RouteSettingsError(f"gemini_api accepts {', '.join(sorted(_GEMINI_FIELDS))}")
    current = gemini_route.settings()
    if "key_ref" in api:
        ref = str(api["key_ref"] or "").strip()
        if ref and not is_reference(ref):
            raise RouteSettingsError(KEY_REFUSED)
        updates["providers.gemini.key_ref"] = ref
    if "enabled" in api:
        if not isinstance(api["enabled"], bool):
            raise RouteSettingsError("enabled must be true or false")
        ref = updates.get("providers.gemini.key_ref", current["key_ref"])
        if api["enabled"] and not ref:
            raise RouteSettingsError(gemini_route.MSG_NO_REF)
        updates["providers.gemini.enabled"] = api["enabled"]
    if "default_model" in api:
        model = _model_id(api["default_model"], "gemini_api.default_model")
        if model not in gemini_route.MODELS:
            raise RouteSettingsError(f"gemini_api.default_model must be one of {', '.join(gemini_route.MODELS)}")
        updates["providers.gemini.default_model"] = model
    if "monthly_usd" in api:
        try:
            budget = float(api["monthly_usd"])
        except (TypeError, ValueError):
            raise RouteSettingsError("gemini_api.monthly_usd must be a number") from None
        if not 0 <= budget <= 100_000:
            raise RouteSettingsError("gemini_api.monthly_usd must be between 0 and 100000")
        updates["providers.gemini.budget.monthly_usd"] = budget
    if "at_limit" in api:
        choice = str(api["at_limit"] or "").strip().lower()
        if choice not in gemini_route.AT_LIMIT_CHOICES:
            raise RouteSettingsError("gemini_api.at_limit must be stop or fallback")
        updates["providers.gemini.budget.at_limit"] = choice
    if "fallback_model" in api:
        fb = api["fallback_model"]
        if not isinstance(fb, dict) or set(fb) - {"provider", "model"}:
            raise RouteSettingsError("gemini_api.fallback_model is {provider, model}")
        provider = _model_id(fb.get("provider"), "gemini_api.fallback_model.provider")
        if gemini_route.is_gemini_provider(provider):
            raise RouteSettingsError("The fallback must be another route than the Gemini API")
        updates["providers.gemini.budget.fallback_model"] = {
            "provider": provider, "model": _model_id(fb.get("model"), "gemini_api.fallback_model.model")}
    if "allow" in api:  # GR13a: where route B may run
        allow = api["allow"]
        if not isinstance(allow, dict) or set(allow) - set(gemini_route.USES):
            raise RouteSettingsError(f"gemini_api.allow accepts {', '.join(gemini_route.USES)}")
        for use, value in allow.items():
            if not isinstance(value, bool):
                raise RouteSettingsError(f"gemini_api.allow.{use} must be true or false")
            updates[f"providers.gemini.allow.{use}"] = value
    agy = body.get("antigravity") or {}
    if not isinstance(agy, dict) or set(agy) - _ANTIGRAVITY_FIELDS:
        raise RouteSettingsError(f"antigravity accepts {', '.join(sorted(_ANTIGRAVITY_FIELDS))}")
    if "default_model" in agy:
        updates["providers.antigravity.default_model"] = _model_id(agy["default_model"], "antigravity.default_model")
    if "idle_timeout_seconds" in agy:
        try:
            idle = int(agy["idle_timeout_seconds"])
        except (TypeError, ValueError):
            raise RouteSettingsError("antigravity.idle_timeout_seconds must be a whole number") from None
        if not 60 <= idle <= 86_400:
            raise RouteSettingsError("antigravity.idle_timeout_seconds must be between 60 and 86400")
        updates["providers.antigravity.idle_timeout_seconds"] = idle
    if not updates:
        raise RouteSettingsError("nothing to change")
    return updates


def after_changes(updates: dict[str, Any]) -> None:
    """Forget the held key and its test verdict when the reference changed."""
    if "providers.gemini.key_ref" not in updates:
        return
    from agent import gemini_route
    from agent.gemini_ledger import set_json_state
    gemini_route.clear_keys(gemini_route._home_id())
    gemini_route.set_key_state("unknown")
    try:
        set_json_state("listed_models", None)
    except Exception:
        logger.debug("gemini routes: listed models not cleared", exc_info=True)


def apply_changes_to_config(updates: dict[str, Any]) -> None:
    """Write dotted updates through ``load_config``/``save_config`` (the dashboard path; the RPC
    path writes through the TUI gateway's own raw write-back)."""
    from hermes_cli.config import load_config, save_config
    config = load_config()
    for dotted, value in updates.items():
        node = config
        *parents, leaf = dotted.split(".")
        for part in parents:
            if not isinstance(node.get(part), dict):
                node[part] = {}
            node = node[part]
        node[leaf] = value
    save_config(config)
    after_changes(updates)


def _antigravity_section(cfg: dict) -> dict[str, Any]:
    from tools.external_worker_runtime import antigravity_settings, probe_antigravity
    providers = cfg.get("providers") if isinstance(cfg.get("providers"), dict) else {}
    block = providers.get("antigravity") if isinstance(providers.get("antigravity"), dict) else {}
    try:
        availability = probe_antigravity(antigravity_settings(cfg.get("delegation")))
        found, version, error = bool(availability.path), availability.version, availability.error
    except Exception as exc:
        found, version, error = False, None, str(exc)
    try:
        idle = int(block.get("idle_timeout_seconds") or _ANTIGRAVITY_IDLE_DEFAULT)
    except (TypeError, ValueError):
        idle = _ANTIGRAVITY_IDLE_DEFAULT
    signed_in, models, reason, live = _antigravity_state(cfg)
    return {"labels": ["subscription", "experimental"], "found": found, "version": version,
            "error": error or (reason if signed_in is False else None),
            "signed_in": signed_in, "models": models, "live_chat_sessions": live,
            "default_model": str(block.get("default_model") or ""), "idle_timeout_seconds": idle}


def _antigravity_state(cfg: dict) -> tuple[Optional[bool], list[str], Optional[str], int]:
    """Route A's ``(signed_in, models, unavailable_reason, live chat sessions)`` from what the last probe or
    chat session learned (agent/antigravity_route.py); starts nothing. ``signed_in`` is None until known."""
    try:
        from agent import antigravity_route as route
        from agent.antigravity_worker import live_chat_count
        status = route.route_status(cfg)
        live = live_chat_count()
    except Exception:
        logger.debug("Antigravity route state unavailable", exc_info=True)
        return None, [], None, 0
    models = status.models.ids if status.models is not None else []
    if status.reason in (route.NOT_SIGNED_IN, route.API_KEY_SIGN_IN):
        signed_in: Optional[bool] = False
    else:
        signed_in = True if status.available else None
    return signed_in, models, status.reason, live


def _gemini_section(cfg: dict) -> dict[str, Any]:
    from agent import gemini_route
    s = gemini_route.settings(cfg)
    reason = gemini_route.unavailable_reason(cfg)
    section: dict[str, Any] = {
        "labels": ["metered"], "enabled": s["enabled"], "available": reason is None, "unavailable_reason": reason,
        "key_ref_set": bool(s["key_ref"]), "key_ref": s["key_ref"], "key_state": gemini_route.key_state(),
        "models": list(gemini_route.MODELS), "listed_models": gemini_route.listed_models(),
        "default_model": s["default_model"], "paid_per_call": True, "allow": dict(s["allow"]),
    }
    try:
        section["budget"] = gemini_route.budget_state(cfg)
    except Exception:
        logger.warning("gemini routes: budget unreadable", exc_info=True)
        section["budget"] = None
    return section


def routes_payload(cfg: Optional[dict] = None) -> dict[str, Any]:
    if cfg is None:
        from hermes_cli.config import load_config
        cfg = load_config() or {}
    from hermes_cli.google_ai_ultra import route_section
    return {"antigravity": _antigravity_section(cfg), "gemini_api": _gemini_section(cfg),
            "google_ai_ultra": route_section(cfg)}


def usage_payload() -> dict[str, Any]:
    from agent.gemini_ledger import month_usage
    return month_usage()


def _list_model_ids(key: str, *, base_url: str, http: Optional[httpx.Client]) -> list[str]:
    """Ids from the free ``models.list`` call (bounded to a few pages)."""
    ids: list[str] = []
    page_token = ""
    client = http or httpx.Client(timeout=httpx.Timeout(15.0, connect=5.0))
    try:
        for _ in range(5):
            params = {"pageSize": "1000", **({"pageToken": page_token} if page_token else {})}
            response = client.get(f"{base_url}/models", params=params, headers={"x-goog-api-key": key})
            if response.status_code != 200:
                raise _ListError(response.status_code, response.text[:500])
            body = response.json()
            ids += [str(m.get("name") or "").removeprefix("models/") for m in body.get("models") or [] if isinstance(m, dict)]
            page_token = str(body.get("nextPageToken") or "")
            if not page_token:
                break
    finally:
        if http is None:
            client.close()
    return ids


class _ListError(Exception):
    def __init__(self, status: int, body: str):
        super().__init__(f"HTTP {status}")
        self.status, self.body = status, body


def run_key_test(*, http: Optional[httpx.Client] = None) -> dict[str, Any]:
    """GR14's Test: read the key through Connect, make one free call, answer without the key."""
    from agent import gemini_route
    from agent.gemini_ledger import set_json_state
    s = gemini_route.settings()
    if not s["key_ref"]:
        return {"ok": False, "state": "unknown", "message": gemini_route.MSG_NO_REF}
    try:
        key = gemini_route.get_key(force=True, key_ref=s["key_ref"])
    except gemini_route.GeminiRouteUnavailable as exc:
        return {"ok": False, "state": "unreachable", "message": str(exc)}
    try:
        ids = _list_model_ids(key, base_url="https://generativelanguage.googleapis.com/v1beta", http=http)
    except _ListError as exc:
        refused = exc.status in (401, 403) or (exc.status == 400 and "api key" in exc.body.lower())
        if refused:
            gemini_route.set_key_state("refused")
            return {"ok": False, "state": "refused", "message": gemini_route.MSG_REFUSED}
        return {"ok": False, "state": "unknown", "message": f"The Gemini API answered {exc}"}
    except (httpx.HTTPError, ValueError) as exc:
        return {"ok": False, "state": "unknown", "message": f"Cannot reach the Gemini API ({type(exc).__name__})"}
    gemini_route.set_key_state("works")
    listed = [m for m in gemini_route.MODELS if m in ids]
    try:
        set_json_state("listed_models", listed)
    except Exception:
        logger.debug("gemini routes: listed models not recorded", exc_info=True)
    return {"ok": True, "state": "works", "message": "Key works",
            "models": {m: (m in listed) for m in gemini_route.MODELS}}
