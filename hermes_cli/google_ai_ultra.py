"""Google AI Ultra plan route (provider ``google-ai-ultra``) for the gateway and the dashboard.

Shared by the ``gemini.ultra.*`` RPC methods, ``gemini.routes.get`` and ``/api/gemini/ultra/...``:

* :func:`route_section` - the ``google_ai_ultra`` block of the routes payload.
* :func:`signin_start` / :func:`signin_complete` - the provider's PKCE loopback sign-in, driven
  from a phone: ``start`` returns the authorize URL without opening a browser, ``complete`` takes
  the callback URL the phone's browser was redirected to (the same code path as a pasted callback
  URL in the terminal; ``state`` is verified there).
* :func:`signout` - local sign-out, or revoke at Google first.
* :func:`with_inventory_row` - the provider's row in ``model.options``.

Core reaches the provider plugin only through its registered ``ProviderProfile`` (the standard
``account_status`` / ``start_pkce_login`` / ``disconnect_account`` hooks plus the duck-typed
``subscription_route_state()``); it never imports the plugin. ``google_ai_ultra.enabled`` (config,
default false) is the owner's switch: while false every function here answers without touching the
plugin's credentials, the Nous Portal or Google.

No payload, log line or error text built here carries a token, an authorization code, DPoP key
material or the OAuth client secret. The authorize URL (which names the public client id) is
returned to the caller and never logged.
"""

from __future__ import annotations

import logging
import re
import threading
import time
from typing import Any, Callable, Optional
from urllib.parse import parse_qs, urlsplit

logger = logging.getLogger(__name__)

PROVIDER = "google-ai-ultra"
CONFIG_ROOT = "google_ai_ultra"
LABEL = "Google AI Ultra plan"
ROUTE_LABELS = ("subscription",)
PILOT_ENDS = "2027-01-09"  # Google's 30-day pilot, announced 2026-12-09
REASON_OFF = "off"
REASON_NOT_INSTALLED = "not_installed"
SIGNIN_TIMEOUT_SECONDS = 600.0
MSG_OFF = ("Google AI Ultra plan sign-in is turned off on this Hermes install. The owner turns it on with "
           "`hermes config set google_ai_ultra.enabled true`.")
MSG_NOT_INSTALLED = "The Google AI Ultra plan provider is not installed on this Hermes install."
MSG_NOT_SIGNED_IN = "Not signed in. Sign in with Google (AI Ultra) to use your Google AI Ultra plan."
MSG_NO_SESSION = "No Google sign-in is waiting. Start again."
MSG_EXPIRED = "The Google sign-in timed out. Start again."

# Anything shaped like a Google token, refresh token, client secret, or a query value that carries a
# code. Belt and braces: the provider's own errors are already written without them.
_SECRET_SHAPES = re.compile(
    r"\b(?:ya29\.[A-Za-z0-9._-]+|1//[A-Za-z0-9._-]+|GOCSPX-[A-Za-z0-9._-]+|4/[A-Za-z0-9._-]{20,})"
    r"|\b(code|state|code_verifier|client_secret|refresh_token|access_token|id_token)=[^&\s\"']+")

_clock: Callable[[], float] = time.monotonic


class UltraRouteError(Exception):
    """A sign-in or sign-out step that could not run. ``code`` is machine-readable; the message is
    safe to show (no token, code or key)."""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


def scrub(text: Any) -> str:
    return _SECRET_SHAPES.sub(lambda m: f"{m.group(1)}=[REDACTED]" if m.group(1) else "[REDACTED]", str(text or ""))


def enabled(cfg: Optional[dict] = None) -> bool:
    """The owner's switch, ``google_ai_ultra.enabled``. Only a literal ``true`` turns it on."""
    if cfg is None:
        from hermes_cli.config import load_config_readonly
        cfg = load_config_readonly() or {}
    block = cfg.get(CONFIG_ROOT) if isinstance(cfg, dict) else None
    return isinstance(block, dict) and block.get("enabled") is True


def is_ultra_provider(name: Any) -> bool:
    return str(name or "").strip().lower() == PROVIDER


def _profile() -> Any:
    """The registered provider profile when it offers this route, else None."""
    try:
        from providers import get_provider_profile
        profile = get_provider_profile(PROVIDER)
    except Exception:
        logger.debug("Google AI Ultra plan: provider registry unavailable", exc_info=True)
        return None
    return profile if callable(getattr(profile, "subscription_route_state", None)) else None


def _home_id() -> str:
    from hermes_constants import get_hermes_home
    return str(get_hermes_home())


# ── routes payload ────────────────────────────────────────────────────────────────────────────────

def route_section(cfg: Optional[dict] = None) -> dict[str, Any]:
    """The ``google_ai_ultra`` block of ``gemini.routes.get``. Exactly the contract's fields."""
    section: dict[str, Any] = {
        "labels": list(ROUTE_LABELS), "installed": False, "signed_in": False, "email": None, "expires_at": None,
        "default_model": "", "models": [], "paused_until": None, "pause_reason": None,
        "pilot_ends": PILOT_ENDS, "unavailable_reason": None,
    }
    profile = _profile()
    if profile is None:
        section["unavailable_reason"] = REASON_NOT_INSTALLED
        return section
    section["installed"] = True
    try:
        state = dict(profile.subscription_route_state() or {})
    except Exception:
        logger.warning("Google AI Ultra plan: route state unavailable", exc_info=True)
        state = {}
    section["default_model"] = str(state.get("default_model") or "")
    section["models"] = [
        {"id": str(m["id"]), "label": str(m.get("label") or m["id"]),
         "thinking_levels": [str(level) for level in m.get("thinking_levels") or []],
         "default_level": str(m.get("default_level") or "")}
        for m in state.get("models") or [] if isinstance(m, dict) and m.get("id")]
    if not enabled(cfg):
        section["unavailable_reason"] = REASON_OFF  # off: no stored credential is read
        return section
    status = _account_status(profile)
    section["signed_in"] = bool(status.get("logged_in"))
    section["email"] = (str(status.get("email") or status.get("account_email") or "") or None)
    if section["signed_in"]:
        # When the sign-in itself lapses (Google's consent window), not the hourly access token.
        section["expires_at"] = status.get("refresh_token_expires_at") or status.get("expires_at") or None
        section["paused_until"] = state.get("paused_until") or None
        section["pause_reason"] = (state.get("pause_reason") or None) if section["paused_until"] else None
    return section


def _account_status(profile: Any) -> dict[str, Any]:
    hook = getattr(profile, "account_status", None)
    if not callable(hook):
        return {}
    try:
        status = hook()
    except Exception:
        logger.warning("Google AI Ultra plan: account status unavailable", exc_info=True)
        return {}
    return dict(status) if isinstance(status, dict) else {}


# ── sign-in ───────────────────────────────────────────────────────────────────────────────────────

class _SignIn:
    """One waiting sign-in for one Hermes home: the provider's PKCE session and how to save its result."""

    def __init__(self, session: Any, on_complete: Any, state: str, deadline: float):
        self.session, self.on_complete, self.state, self.deadline = session, on_complete, state, deadline
        self.cancelled = False
        self.settled = threading.Event()   # set once the tokens were saved or the attempt ended
        self.saved = False
        self.error: Optional[UltraRouteError] = None
        self._save_lock = threading.Lock()

    def lapsed(self) -> bool:
        return self.cancelled or _clock() >= self.deadline

    def cancel(self) -> None:
        self.cancelled = True
        try:
            self.session.close()
        except Exception:
            logger.debug("Google AI Ultra plan: sign-in listener close failed", exc_info=True)
        self.settled.set()

    def save(self, tokens: Any) -> None:
        """Hand the exchanged tokens to the provider's own save, once. They never leave this call."""
        with self._save_lock:
            if self.saved:
                return
            if callable(self.on_complete):
                self.on_complete(tokens)
            self.saved = True
        self.settled.set()


_signins: dict[str, _SignIn] = {}
_signins_lock = threading.Lock()


_INNER_CODES = {
    "oauth_state_mismatch": "state_mismatch", "oauth_access_denied": "cancelled", "google_ai_ultra_off": REASON_OFF,
    "region_unavailable": "region_unavailable", "missing_client_secret": "missing_client_secret",
    "desktop_config_unavailable": "desktop_config_unavailable",
}


def _safe_error(exc: BaseException, code: str = "signin_failed") -> UltraRouteError:
    code = _INNER_CODES.get(str(getattr(exc, "code", "") or ""), code)
    return UltraRouteError(code, scrub(exc) or "Google sign-in failed.")


def _state_and_port(auth_url: str) -> tuple[str, int]:
    query = parse_qs(urlsplit(auth_url).query)
    state = (query.get("state") or [""])[0]
    port = urlsplit((query.get("redirect_uri") or [""])[0]).port
    if not state or not port:
        raise UltraRouteError("signin_failed", "The sign-in could not be prepared (no loopback address).")
    return state, int(port)


def _require_on() -> Any:
    if not enabled():
        raise UltraRouteError(REASON_OFF, MSG_OFF)
    profile = _profile()
    if profile is None:
        raise UltraRouteError(REASON_NOT_INSTALLED, MSG_NOT_INSTALLED)
    return profile


def _wait_for_redirect(sign: _SignIn) -> None:
    """Serve the gateway host's loopback listener until the redirect lands here (a browser on the
    gateway host itself), the phone completes the sign-in, it is cancelled or it times out. The
    provider's session closes its own listener on every exit."""
    try:
        tokens = sign.session.wait_for_callback(cancelled=sign.lapsed)
        if tokens is not None and not sign.cancelled:
            sign.save(tokens)
    except Exception as exc:  # health: allow BLE001 -- sign-in boundary: any failure becomes a reason code and scrubbed text, never a traceback that could quote a token
        sign.error = _safe_error(exc)
        logger.info("Google AI Ultra plan sign-in ended: %s", sign.error.code)
    finally:
        if not sign.saved and _clock() >= sign.deadline and sign.error is None:
            sign.error = UltraRouteError("expired", MSG_EXPIRED)
        sign.settled.set()


def signin_start() -> dict[str, Any]:
    """Begin the provider's PKCE loopback sign-in on the gateway host. Never opens a browser. A
    second start cancels the first. Returns ``{auth_url, port, state}``."""
    profile = _require_on()
    start = getattr(profile, "start_pkce_login", None)
    if not callable(start):
        raise UltraRouteError(REASON_NOT_INSTALLED, MSG_NOT_INSTALLED)
    home = _home_id()
    _cancel(home)
    try:
        started = start()
    except Exception as exc:  # health: allow BLE001 -- sign-in boundary: any failure becomes a reason code and scrubbed text, never a traceback that could quote a token
        raise _safe_error(exc) from None
    session, on_complete = (started["session"], started.get("on_complete")) if isinstance(started, dict) else (started, None)
    try:
        auth_url = str(session.auth_url)
        state, port = _state_and_port(auth_url)
    except Exception:
        session.close()
        raise
    timeout = min(float(getattr(session, "expires_in", SIGNIN_TIMEOUT_SECONDS) or SIGNIN_TIMEOUT_SECONDS),
                  SIGNIN_TIMEOUT_SECONDS)
    sign = _SignIn(session, on_complete, state, _clock() + timeout)
    with _signins_lock:
        prior, _signins[home] = _signins.get(home), sign
    if prior is not None:
        prior.cancel()
    from agent.memory_provider import spawn_context_thread
    spawn_context_thread(_wait_for_redirect, name="google-ai-ultra-signin", args=(sign,)).start()
    return {"auth_url": auth_url, "port": port, "state": state}


def _cancel(home: str) -> None:
    with _signins_lock:
        sign = _signins.pop(home, None)
    if sign is not None:
        sign.cancel()


def signin_complete(callback_url: Any) -> None:
    """Finish the waiting sign-in with the callback URL the phone's browser was redirected to.
    The provider's session verifies ``state`` and exchanges the code; its own hook saves the result."""
    _require_on()
    text = str(callback_url or "").strip()
    if not text:
        raise UltraRouteError("invalid_callback_url", "callback_url is required")
    home = _home_id()
    with _signins_lock:
        sign = _signins.get(home)
    if sign is None:
        raise UltraRouteError("no_session", MSG_NO_SESSION)
    if sign.lapsed():
        timed_out = not sign.cancelled
        _forget(home, sign)
        sign.cancel()
        raise UltraRouteError("expired", MSG_EXPIRED) if timed_out else UltraRouteError("no_session", MSG_NO_SESSION)
    try:
        tokens = sign.session.submit_code(text)
    except Exception as exc:  # health: allow BLE001 -- sign-in boundary: any failure becomes a reason code and scrubbed text, never a traceback that could quote a token
        if str(getattr(exc, "code", "") or "") == "oauth_already_exchanged":
            _settle_other_path(home, sign)
            return
        failure = _safe_error(exc)
        if failure.code == "state_mismatch":
            # A callback from some other attempt: refuse it and keep nothing waiting.
            _forget(home, sign)
            sign.cancel()
        raise failure from None
    try:
        sign.save(tokens)
    except Exception as exc:  # health: allow BLE001 -- sign-in boundary: any failure becomes a reason code and scrubbed text, never a traceback that could quote a token
        raise _safe_error(exc) from None
    finally:
        _forget(home, sign)


def _settle_other_path(home: str, sign: _SignIn) -> None:
    """The redirect reached the gateway host's own listener first: report that path's outcome."""
    sign.settled.wait(timeout=60.0)
    _forget(home, sign)
    if sign.saved:
        return
    raise sign.error or UltraRouteError("signin_failed", "Google sign-in did not finish. Start again.")


def _forget(home: str, sign: _SignIn) -> None:
    with _signins_lock:
        if _signins.get(home) is sign:
            _signins.pop(home, None)


def signout(revoke: bool = False) -> None:
    """Remove this install's Google AI Ultra sign-in. ``revoke`` also revokes Hermes' access at
    Google first (needs the route on). Signing out when nobody is signed in is not an error."""
    profile = _profile()
    if profile is None:
        raise UltraRouteError(REASON_NOT_INSTALLED, MSG_NOT_INSTALLED)
    if revoke and not enabled():
        raise UltraRouteError(REASON_OFF, MSG_OFF)
    _cancel(_home_id())
    disconnect = getattr(profile, "disconnect_account", None)
    if not callable(disconnect):
        raise UltraRouteError(REASON_NOT_INSTALLED, MSG_NOT_INSTALLED)
    try:
        outcome = disconnect(mode="disconnect" if revoke else "sign_out")
    except Exception as exc:  # health: allow BLE001 -- sign-in boundary: any failure becomes a reason code and scrubbed text, never a traceback that could quote a token
        raise _safe_error(exc, "signout_failed") from None
    if isinstance(outcome, dict) and outcome.get("inherited_from_default"):
        raise UltraRouteError("inherited_from_default", f"{LABEL} sign-in is inherited from the default profile. "
                              "Switch to the default profile to sign out.")


# ── model picker ──────────────────────────────────────────────────────────────────────────────────

def inventory_row(current_provider: str = "", cfg: Optional[dict] = None) -> Optional[dict[str, Any]]:
    """The ``google-ai-ultra`` row of ``model.options``, or None while the route is off or absent
    (an owner who has not turned it on sees nothing new)."""
    section = route_section(cfg)
    if not section["installed"] or section["unavailable_reason"] == REASON_OFF:
        return None
    ids = [m["id"] for m in section["models"]]
    reason = None if section["signed_in"] else MSG_NOT_SIGNED_IN
    if section["signed_in"] and section["paused_until"]:
        reason = section["pause_reason"] or "Your monthly Google AI Ultra allowance is used up."
    row: dict[str, Any] = {
        "slug": PROVIDER, "name": LABEL, "is_current": is_ultra_provider(current_provider),
        "is_user_defined": False, "models": ids, "total_models": len(ids), "source": PROVIDER,
        "authenticated": section["signed_in"], "auth_type": "subscription", "route_labels": list(ROUTE_LABELS),
        "available": reason is None, "unavailable_reason": reason, "default_model": section["default_model"],
        "model_names": {m["id"]: m["label"] for m in section["models"]},
        "capabilities": {m["id"]: {"fast": False, "reasoning": True, "can_disable_reasoning": False,
                                   "supported_efforts": list(m["thinking_levels"]),
                                   "default_effort": m["default_level"]} for m in section["models"]},
        "featured_models": [], "warning": None, "pilot_ends": section["pilot_ends"],
    }
    if section["paused_until"]:
        row["limit"] = {"scope": "account", "resets_at": section["paused_until"]}
    return row


def with_inventory_row(rows: list[dict], current_provider: str = "", cfg: Optional[dict] = None) -> list[dict]:
    """``rows`` with this route's row in place of any generic one for the provider (current first,
    else last); unchanged apart from dropping that generic row while the route is off."""
    try:
        row = inventory_row(current_provider, cfg)
    except Exception:
        logger.warning("Google AI Ultra plan row unavailable", exc_info=True)
        row = None
    rest = [r for r in rows if not is_ultra_provider(r.get("slug"))]
    if row is None:
        return rest
    return [row, *rest] if row["is_current"] else [*rest, row]
