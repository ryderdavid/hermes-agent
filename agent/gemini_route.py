"""Route B: the metered Gemini API (provider ``gemini``) as an opt-in, budgeted route.

* Opt-in gate (GR13): ``providers.gemini.enabled`` is false by default. While it is off, or no
  1Password reference is set, or Google refused the key twice, no chat, thread or auxiliary
  task may use the provider; a ``GEMINI_API_KEY`` / ``GOOGLE_API_KEY`` in the environment
  changes nothing.
* Key (GR14): config holds only ``providers.gemini.key_ref`` (``op://…``). The key is read
  through 1Password Connect (:mod:`agent.onepassword_connect`) and kept in this process's
  memory only, per profile home. Everything else (runtime dicts, client kwargs, logs) carries
  :data:`ROUTE_KEY_PLACEHOLDER`; the metered client swaps the real key in at send time.
* Budget (GR15): ``providers.gemini.budget`` (monthly USD, at-limit Stop or Fall back). The
  month's spend is the ledger total (:mod:`agent.gemini_ledger`); the check runs before every
  call and before every turn on the route.

Settings live in ``providers.gemini``; defaults are here, not in DEFAULT_CONFIG, because a
``providers.<name>`` block also reads as a user provider entry elsewhere.
"""

from __future__ import annotations

import logging
import threading
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Any, Optional

logger = logging.getLogger(__name__)

PROVIDER = "gemini"
PROVIDER_NAMES = frozenset({"gemini", "google", "google-gemini", "google-ai-studio"})
# What runtime dicts and client kwargs carry instead of the key (never sent to Google).
ROUTE_KEY_PLACEHOLDER = "hermes-gemini-route-1password"
# The owner's "Gemini API - HomeAgentic" item in the HomeAgentic vault (Connect item id). A
# reference, not a secret: the field name ``credential`` is the API Credential item's default.
DEFAULT_KEY_REF = "op://HomeAgentic/7apjfc757oroqoifpcjznlneau/credential"
MODELS = ("gemini-4-hydrogen", "gemini-4-neon", "gemini-4-carbon")
DEFAULT_MODEL = "gemini-4-neon"
DEFAULT_MONTHLY_USD = 40.0
AT_LIMIT_CHOICES = ("stop", "fallback")
WARN_FRACTION = 0.8

MSG_OFF = "Turn on the Gemini API in Settings"
MSG_NO_REF = "Link the Gemini API key's 1Password reference in Settings"
MSG_REFUSED = "The Gemini API key from 1Password was refused"
MSG_UNREACHABLE = "Cannot reach 1Password Connect"
MSG_NOT_LISTED = "The Gemini API does not list this model"
BUDGET_NOTE = "From your stated Google developer credit; not checked"

# GR13a: where route B may run. ``chat``: a chat set to a Gemini API model; ``delegation``: a delegated
# thread or worker; ``background``: auxiliary side calls (titles, summaries, compression, vision, …).
USES = ("chat", "delegation", "background")
ALLOW_DEFAULTS = {"chat": True, "delegation": False, "background": False}
_USE_NAMES = {"chat": "chats", "delegation": "delegated tasks", "background": "background tasks"}


def not_allowed_message(use: str) -> str:
    """The refusal for a use the owner has not allowed; it names where the switch is."""
    return f"The Gemini API is not allowed for {_USE_NAMES[use]} (Settings → Model → Gemini)"


class GeminiRouteUnavailable(ValueError):
    """Route B may not be used now; the message is the user-facing reason. A ValueError, so the
    resolution-time fallback walk (which advances only on AuthError) never moves the chat."""


def is_gemini_provider(name: Any) -> bool:
    return str(name or "").strip().lower() in PROVIDER_NAMES


def _as_bool(value: Any, default: bool = False) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        word = value.strip().lower()
        if word in ("true", "yes", "on", "1"):
            return True
        if word in ("false", "no", "off", "0", ""):
            return False
    return default if value is None else bool(value)


def _as_float(value: Any, default: float) -> float:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return default
    return number if number >= 0 else default


def _load_config() -> dict:
    from hermes_cli.config import load_config
    try:
        return load_config() or {}
    except Exception:
        logger.debug("gemini route: config unreadable; treating the route as off", exc_info=True)
        return {}


def settings(cfg: Optional[dict] = None) -> dict[str, Any]:
    """``providers.gemini`` with defaults filled. Never contains a key, only ``key_ref``."""
    cfg = _load_config() if cfg is None else cfg
    providers = cfg.get("providers") if isinstance(cfg, dict) else None
    block = providers.get(PROVIDER) if isinstance(providers, dict) else None
    block = block if isinstance(block, dict) else {}
    budget = block.get("budget") if isinstance(block.get("budget"), dict) else {}
    fallback = budget.get("fallback_model") if isinstance(budget.get("fallback_model"), dict) else {}
    at_limit = str(budget.get("at_limit") or "stop").strip().lower()
    key_ref = block.get("key_ref", DEFAULT_KEY_REF)
    allow = block.get("allow") if isinstance(block.get("allow"), dict) else {}
    return {
        "enabled": _as_bool(block.get("enabled"), False),
        "key_ref": str(key_ref or "").strip(),
        "default_model": str(block.get("default_model") or DEFAULT_MODEL).strip(),
        "monthly_usd": _as_float(budget.get("monthly_usd"), DEFAULT_MONTHLY_USD),
        "at_limit": at_limit if at_limit in AT_LIMIT_CHOICES else "stop",
        # Design default (open question answered by the orchestrator): Antigravity's Neon.
        "fallback_provider": str(fallback.get("provider") or "antigravity").strip(),
        "fallback_model": str(fallback.get("model") or "gemini-4-neon").strip(),
        "allow": {use: _as_bool(allow.get(use), ALLOW_DEFAULTS[use]) for use in USES},
    }


# ── key state (works / refused / unreachable / unknown), persisted without the key ───────────

_state_cache: dict[str, str] = {}
_state_lock = threading.Lock()


def _home_id() -> str:
    from hermes_constants import get_hermes_home
    return str(get_hermes_home())


def key_state() -> str:
    home = _home_id()
    with _state_lock:
        if home in _state_cache:
            return _state_cache[home]
    try:
        from agent.gemini_ledger import get_state
        value = get_state("key_state") or "unknown"
    except Exception:
        logger.debug("gemini route: key state unreadable", exc_info=True)
        value = "unknown"
    with _state_lock:
        _state_cache[home] = value
    return value


def set_key_state(value: str) -> None:
    home = _home_id()
    with _state_lock:
        if _state_cache.get(home) == value:
            return
        _state_cache[home] = value
    try:
        from agent.gemini_ledger import set_state
        set_state("key_state", value)
    except Exception:
        logger.warning("gemini route: could not record the key state", exc_info=True)


# ── the gate ──────────────────────────────────────────────────────────────────────────────────

_USE: ContextVar[str] = ContextVar("gemini_route_use", default="chat")


@contextmanager
def route_use(use: str):
    """Resolve runtimes inside this block as ``use`` (delegation launch, auxiliary resolution)."""
    token = _USE.set(use)
    try:
        yield
    finally:
        _USE.reset(token)


def current_use() -> str:
    return _USE.get()


def use_allowed(use: str, cfg: Optional[dict] = None) -> bool:
    return bool(settings(cfg)["allow"].get(use, False))


def unavailable_reason(cfg: Optional[dict] = None, use: Optional[str] = None) -> Optional[str]:
    """Why route B cannot be used now (for ``use``, when given), or None when it can."""
    s = settings(cfg)
    if not s["enabled"]:
        return MSG_OFF
    if not s["key_ref"]:
        return MSG_NO_REF
    if key_state() == "refused":
        return MSG_REFUSED
    if use is not None and not s["allow"].get(use, False):
        return not_allowed_message(use)
    return None


def require_available(cfg: Optional[dict] = None, use: Optional[str] = None) -> dict[str, Any]:
    reason = unavailable_reason(cfg, use)
    if reason:
        raise GeminiRouteUnavailable(reason)
    return settings(cfg)


# ── the key: 1Password Connect, memory only ──────────────────────────────────────────────────

_keys: dict[tuple[str, str], str] = {}
_keys_lock = threading.Lock()
_redacted: set[int] = set()


def connect_credentials() -> tuple[str, str]:
    """Connect host and token. ``OP_CONNECT_HOST``/``OP_CONNECT_TOKEN`` from the profile's secret scope
    win; without a token, ``secrets.onepassword.connect_token_file`` (owner-only, else
    :class:`ConnectError`) and ``connect_host`` are used, so the token need not live in ``.env``."""
    from agent.secret_scope import get_secret
    host = str(get_secret("OP_CONNECT_HOST", "") or "")
    token = str(get_secret("OP_CONNECT_TOKEN", "") or "")
    if token:
        return host, token
    from agent.secret_sources.onepassword import connect_host, connect_token_file
    cfg = _load_config().get("secrets")
    op_cfg = cfg.get("onepassword") if isinstance(cfg, dict) else None
    token_file = connect_token_file(op_cfg)
    if not token_file:
        return host, token
    from agent.onepassword_connect import read_token_file
    return host or connect_host(op_cfg), read_token_file(token_file)


def _connect_client():
    from agent.onepassword_connect import ConnectClient
    host, token = connect_credentials()
    return ConnectClient(host, token)


def _register_redaction(key: str) -> None:
    """Add the key to the log/output redactor unless an existing pattern already masks it.
    Registered once per key (a duplicate registration logs the pattern at debug level)."""
    import re
    from agent.redact import redact_sensitive_text, register_redaction_patterns
    marker = hash(key)
    if marker in _redacted:
        return
    _redacted.add(marker)
    if redact_sensitive_text(key, force=True) != key:
        return
    register_redaction_patterns([re.escape(key)], source="gemini-route")


def get_key(*, force: bool = False, key_ref: Optional[str] = None) -> str:
    """The Gemini API key for this profile, read through Connect on first use (or ``force``).
    Raises :class:`GeminiRouteUnavailable` with a plain reason; the key is never in the message."""
    from agent.onepassword_connect import ConnectError
    ref = key_ref if key_ref is not None else settings()["key_ref"]
    if not ref:
        raise GeminiRouteUnavailable(MSG_NO_REF)
    slot = (_home_id(), ref)
    if not force:
        with _keys_lock:
            if slot in _keys:
                return _keys[slot]
    try:
        key = _connect_client().read(ref)
    except ConnectError as exc:
        if exc.kind == "unreachable":
            set_key_state("unreachable")
            raise GeminiRouteUnavailable(MSG_UNREACHABLE) from None
        raise GeminiRouteUnavailable(f"{MSG_UNREACHABLE}: {exc}") from None
    _register_redaction(key)
    with _keys_lock:
        _keys[slot] = key
    return key


def clear_keys(home: Optional[str] = None) -> None:
    """Forget held keys (one profile home, or all). Called on gateway stop and key_ref changes."""
    with _keys_lock:
        for slot in [s for s in _keys if home is None or s[0] == home]:
            del _keys[slot]


import atexit as _atexit  # registered once, at import
_atexit.register(clear_keys)


# ── budget ────────────────────────────────────────────────────────────────────────────────────

def budget_state(cfg: Optional[dict] = None) -> dict[str, Any]:
    from agent.gemini_ledger import month_key, month_totals
    s = settings(cfg)
    month = month_key()
    totals = month_totals(month)
    monthly = s["monthly_usd"]
    spent = totals["spent_usd"]
    fraction = (spent / monthly) if monthly > 0 else 1.0
    return {
        "month": month, "monthly_usd": monthly, "spent_usd": round(spent, 6), "fraction": fraction,
        "warning": fraction >= WARN_FRACTION, "stopped": spent >= monthly,
        "calls": totals["calls"], "input_tokens": totals["input_tokens"], "cached_tokens": totals["cached_tokens"],
        "output_tokens": totals["output_tokens"], "thinking_tokens": totals["thinking_tokens"],
        "at_limit": s["at_limit"], "fallback_provider": s["fallback_provider"], "fallback_model": s["fallback_model"],
        "estimate": True, "note": BUDGET_NOTE,
    }


def stop_message(state: dict[str, Any]) -> str:
    return (f"This month's Gemini API budget is used (${state['spent_usd']:.2f} of ${state['monthly_usd']:.2f}). "
            "Raise it in Settings or pick another model.")


class GeminiBudgetReached(RuntimeError):
    """The month's estimated spend reached the budget; no call was sent."""


def before_call(cfg: Optional[dict] = None, use: Optional[str] = None) -> None:
    """Refuse a call before anything is sent: the route must be on, allowed for ``use``, and the
    budget not reached."""
    require_available(cfg, use)
    state = budget_state(cfg)
    if state["stopped"]:
        raise GeminiBudgetReached(stop_message(state))


# ── the turn gate (chats and threads on route B) ──────────────────────────────────────────────

def _agent_on_route(agent: Any) -> bool:
    return is_gemini_provider(getattr(agent, "provider", ""))


def agent_use(agent: Any) -> str:
    """What an agent's own calls count as: a background fork says so (``_gemini_route_use``); a
    delegated child is ``delegation``; anything else is a chat."""
    marked = getattr(agent, "_gemini_route_use", None)
    if isinstance(marked, str) and marked in USES:
        return marked
    depth = getattr(agent, "_delegate_depth", 0)
    return "delegation" if isinstance(depth, int) and depth > 0 else "chat"


def _maybe_warn(agent: Any, state: dict[str, Any]) -> None:
    """One 80% notice per month (remembered in the state table, so a restart does not repeat it)."""
    if not state["warning"] or state["stopped"]:
        return
    try:
        from agent.gemini_ledger import get_state, set_state
        if get_state("notice_month") == state["month"]:
            return
        set_state("notice_month", state["month"])
    except Exception:
        logger.debug("gemini route: notice month unreadable", exc_info=True)
        return
    agent._emit_warning(f"Gemini API budget: ${state['spent_usd']:.2f} of ${state['monthly_usd']:.2f} used "
                        "this month (estimate).")


def _fall_back(agent: Any, state: dict[str, Any]) -> Optional[str]:
    """Move this chat to the owner's fallback model. None on success, else why it could not."""
    provider, model = state["fallback_provider"], state["fallback_model"]
    if not provider or not model or is_gemini_provider(provider):
        return "No fallback model is set."
    try:
        from hermes_cli.runtime_provider import resolve_runtime_provider
        runtime = resolve_runtime_provider(requested=provider, target_model=model)
        agent.switch_model(model, runtime.get("provider") or provider, api_key=runtime.get("api_key") or "",
                           base_url=runtime.get("base_url") or "", api_mode=runtime.get("api_mode") or "")
    except Exception as exc:
        logger.info("gemini route: fallback to %s/%s failed: %s", provider, model, exc)
        return f"The fallback model {model} could not be used ({exc})."
    agent._emit_warning(f"Gemini API budget reached; this chat now uses {model}")
    return None


def turn_gate(agent: Any) -> Optional[str]:
    """Run before a turn. Returns the turn's final message when the turn must not call the model
    (the Stop choice, or a failed fallback); None to go ahead (possibly on the fallback model)."""
    if not _agent_on_route(agent):
        return None
    reason = unavailable_reason(use=agent_use(agent))
    if reason:
        return reason
    state = budget_state()
    if not state["stopped"]:
        _maybe_warn(agent, state)
        return None
    if state["at_limit"] == "fallback":
        failure = _fall_back(agent, state)
        if failure is None:
            return None
        return f"{stop_message(state)} {failure}"
    return stop_message(state)


# ── delegation (GR13a) ────────────────────────────────────────────────────────────────────────

def delegation_default(cfg: Optional[dict] = None) -> Optional[tuple[str, str]]:
    """``(provider, model)`` a thread of a Gemini API chat runs on when delegation may not use route B
    and the task names no model: the profile's configured main model, unless that is gemini too."""
    cfg = _load_config() if cfg is None else cfg
    model_cfg = cfg.get("model") if isinstance(cfg, dict) else None
    if not isinstance(model_cfg, dict):
        return None
    provider = str(model_cfg.get("provider") or "").strip()
    model = str(model_cfg.get("default") or model_cfg.get("name") or "").strip()
    if not provider or not model or provider == "auto" or is_gemini_provider(provider):
        return None
    return provider, model


def delegation_refusal(provider: Optional[str], model: Optional[str], parent_provider: Optional[str],
                       cfg: Optional[dict] = None, *, base_url: Optional[str] = None,
                       ) -> tuple[Optional[str], Optional[tuple[str, str]]]:
    """For a delegated task's route: ``(refusal, None)`` when it asks for route B and delegation may
    not use it; ``(None, (provider, model))`` when it would inherit its parent's Gemini API model and
    must run on the delegation default instead; ``(None, None)`` when nothing changes."""
    # A route with its own base_url is a direct endpoint (its own key, provider "custom"), not route B.
    named = is_gemini_provider(provider) and not base_url
    inherits = not provider and not base_url and is_gemini_provider(parent_provider)
    if not (named or inherits) or use_allowed("delegation", cfg):
        return None, None
    if named or model:  # asked for a Gemini API model (by provider, or by model on the parent's route)
        return not_allowed_message("delegation"), None
    default = delegation_default(cfg)
    if default is None:
        return (f"{not_allowed_message('delegation')}; set a delegation model (delegation.provider and "
                "delegation.model) for the threads of a Gemini API chat"), None
    return None, default


# ── runtime resolution and picker row ─────────────────────────────────────────────────────────

def credentials() -> dict[str, str]:
    """``resolve_api_key_provider_credentials`` for ``gemini``: the placeholder when the route is
    available, else an empty key (so auxiliary resolution skips the provider). Env keys never count."""
    return {"api_key": ROUTE_KEY_PLACEHOLDER if unavailable_reason() is None else "", "source": "1password-connect"}


def gate_runtime(runtime: dict[str, Any]) -> dict[str, Any]:
    """A resolved ``gemini`` runtime with the placeholder as its key, or :class:`GeminiRouteUnavailable`
    (route off, or not allowed for the use being resolved, :func:`current_use`)."""
    require_available(use=current_use())
    return {**runtime, "api_key": ROUTE_KEY_PLACEHOLDER, "source": "1password-connect"}


def listed_models() -> Optional[list[str]]:
    """The route's ids the API listed at the last key test, or None before any test."""
    try:
        from agent.gemini_ledger import get_json_state
        value = get_json_state("listed_models")
    except Exception:
        return None
    return [str(m) for m in value] if isinstance(value, list) else None


def picker_row(current_provider: str = "", cfg: Optional[dict] = None) -> dict[str, Any]:
    """The Gemini API row for the model picker: labelled Metered, unavailable with its reason while
    off, per-model reasons for ids the API does not list, and this month's budget line. ``cfg``: a
    config snapshot the caller already holds (one read per picker build)."""
    cfg = _load_config() if cfg is None else cfg
    reason = unavailable_reason(cfg, use="chat")  # the picker chooses a chat's model
    row: dict[str, Any] = {
        "slug": PROVIDER, "name": "Gemini API", "is_current": is_gemini_provider(current_provider),
        "is_user_defined": False, "models": list(MODELS), "total_models": len(MODELS), "source": "gemini-route",
        "authenticated": reason is None, "route_labels": ["metered"], "available": reason is None,
        "unavailable_reason": reason, "default_model": settings(cfg)["default_model"],
    }
    listed = listed_models() if reason is None else None  # no database read for a route that is off
    missing = [m for m in MODELS if listed is not None and m not in listed]
    if reason:
        row["unavailable_models"] = list(MODELS)
        row["unavailable_model_reasons"] = {m: reason for m in MODELS}
    elif missing:
        row["unavailable_models"] = missing
        row["unavailable_model_reasons"] = {m: MSG_NOT_LISTED for m in missing}
    if reason is None:
        try:
            state = budget_state(cfg)
            row["budget"] = {"spent_usd": state["spent_usd"], "monthly_usd": state["monthly_usd"],
                             "stopped": state["stopped"], "warning": state["warning"], "estimate": True}
        except Exception:
            logger.debug("gemini route: budget unreadable for the picker", exc_info=True)
    return row
