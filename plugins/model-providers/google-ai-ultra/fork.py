"""Fork-local shim around the vendored upstream ``google`` plugin (see NOTICE).

Everything in this file is the fork's own; every other module in this directory is upstream's.
It does four things and nothing else:

* **Off by default.** ``google_ai_ultra.enabled`` (config, default false) gates every hook that
  can reach the Nous Portal or Google: sign-in, refresh, disconnect/revoke and the inference
  client. While it is false the provider is unlisted and those hooks refuse before any request.
* **No embedded client id.** Upstream hardcodes Nous Research's Desktop OAuth client id as a
  fallback constant; the vendored copy blanks it. :func:`prime_client_default` fills it in memory
  from upstream's own Portal ``desktop-config`` fetch, only while enabled. It is never written to
  disk, the repository or a log.
* **Pause state for the app.** A monthly-allowance 429 with timing from Google is recorded
  (``paused_until``/``pause_reason``) so ``gemini.routes.get`` can show it.
* **Route state for the gateway.** :meth:`ForkGoogleAccountProfile.subscription_route_state` is the
  one seam core reads (models, labels, thinking levels, pause); core never imports this package.
"""

from __future__ import annotations

import json
import logging
import threading
import time
from dataclasses import fields
from datetime import UTC, datetime
from typing import Any, Optional

from hermes_cli.auth_constants import AuthError

from . import account as _account
from . import account_auth as _auth
from .account import FALLBACK_MODELS, GoogleAccountProfile, google_ai_ultra as _upstream_profile
from .error_policy import MODEL_DISPLAY_NAMES, reset_cooldowns

logger = logging.getLogger(__name__)

PROVIDER = "google-ai-ultra"
# ``solstice`` / ``solstice-oauth`` stay with the fork's own pre-release ``solstice`` plugin.
ALIASES = ("google-account",)
OFF_MESSAGE = (
    "Google AI Ultra plan is turned off on this Hermes install. The owner turns it on with "
    "`hermes config set google_ai_ultra.enabled true` (see openspec/changes/google-ai-ultra)."
)
_PAUSE_FILE = "google_ai_ultra_pause.json"
_prime_lock = threading.Lock()
_pause_lock = threading.Lock()


def is_enabled() -> bool:
    from hermes_cli.google_ai_ultra import enabled

    return enabled()


def require_enabled() -> None:
    if not is_enabled():
        raise AuthError(OFF_MESSAGE, provider=PROVIDER, code="google_ai_ultra_off", relogin_required=False)


def prime_client_default() -> None:
    """Give upstream's blanked ``DEFAULT_GOOGLE_DESKTOP_CLIENT_ID`` the value its own Portal fetch
    returns, in memory only. Upstream pairs the Portal's client secret with a stored grant only when
    the grant's client id equals that constant, so token refresh needs it. Skipped when the owner
    supplies their own client (``GOOGLE_OAUTH_CLIENT_ID`` / ``GOOGLE_OAUTH_CLIENT_SECRET``) or
    disabled the Portal lookup. Never logs the value."""
    if _auth.DEFAULT_GOOGLE_DESKTOP_CLIENT_ID:
        return
    from agent.secret_scope import get_secret

    if str(get_secret("GOOGLE_OAUTH_CLIENT_ID") or "").strip() or _auth.desktop_client_secret():
        return
    with _prime_lock:
        if _auth.DEFAULT_GOOGLE_DESKTOP_CLIENT_ID:
            return
        client_id, _secret = _auth.fetch_desktop_oauth_config(allow_stale_on_error=True, for_refresh=True)
        if client_id:
            _auth.DEFAULT_GOOGLE_DESKTOP_CLIENT_ID = client_id


def _gate(*, prime: bool = True) -> None:
    require_enabled()
    if prime:
        prime_client_default()


# ── pause state (monthly allowance) ──────────────────────────────────────────────────────────────

def _pause_path():
    from hermes_constants import get_hermes_home

    return get_hermes_home() / _PAUSE_FILE


def record_pause(reset_after_s: Any, reason: str) -> None:
    """Remember a monthly-allowance pause. Only when Google gave timing: without it there is no
    moment to lift the pause, so nothing is stored and the turn's own error says what happened."""
    try:
        seconds = float(reset_after_s)
    except (TypeError, ValueError):
        return
    if seconds <= 0:
        return
    from utils import atomic_json_write

    with _pause_lock:
        try:
            atomic_json_write(_pause_path(), {"paused_until": time.time() + seconds, "pause_reason": str(reason or "")})
        except OSError:
            logger.warning("Google AI Ultra plan: could not record the allowance pause", exc_info=True)


def clear_pause() -> None:
    with _pause_lock:
        try:
            _pause_path().unlink(missing_ok=True)
        except OSError:
            logger.debug("Google AI Ultra plan: pause file not removed", exc_info=True)
    reset_cooldowns()


def pause_state() -> tuple[Optional[str], Optional[str]]:
    """``(paused_until ISO-8601 UTC, pause_reason)``; ``(None, None)`` when not paused or lapsed."""
    try:
        data = json.loads(_pause_path().read_text(encoding="utf-8-sig"))
        until = float(data["paused_until"])
    except (OSError, ValueError, TypeError, KeyError):
        return None, None
    if until <= time.time():
        return None, None
    stamp = datetime.fromtimestamp(until, tz=UTC).isoformat(timespec="seconds").replace("+00:00", "Z")
    return stamp, str(data.get("pause_reason") or "") or None


# ── gated hooks ──────────────────────────────────────────────────────────────────────────────────

def _auth_handler(action: str, args: Any) -> bool:
    """Upstream's handler behind the gate. ``status`` is local and always answers; a plain
    ``logout`` only removes local credentials, so it works while off (to clean up)."""
    revoking = action == "disconnect" or (
        action == "logout" and (getattr(args, "disconnect", False) or getattr(args, "revoke", False)))
    if action in ("add", "refresh") or revoking:
        _gate()
    owned = _account._auth_handler(action, args)
    if owned and action in ("add", "logout", "disconnect"):
        clear_pause()
    return owned


def _refresh_credential(entry: Any) -> Any:
    _gate()
    return _account._refresh_credential(entry)


def _start_pkce_login() -> Any:
    _gate()
    return _account._start_pkce_login()


def _disconnect_account(*, mode: str = "disconnect", sub: Optional[str] = None) -> Any:
    if str(mode or "").strip().lower() != "sign_out":
        _gate()  # revocation talks to Google; a local sign-out does not
    outcome = _account._disconnect_account(mode=mode, sub=sub)
    clear_pause()
    return outcome


def _account_status() -> dict[str, Any]:
    """Upstream's network-free status; while off it reads no stored credential at all."""
    if not is_enabled():
        return {"logged_in": False, "source": None}
    return _auth.google_account_status()


def _classify_api_error(error: Any, **context: Any) -> Any:
    verdict = _account.classify_profile_api_error(error, **context)
    info = verdict.get("error_context") if isinstance(verdict, dict) else None
    if isinstance(info, dict) and info.get("google_error_kind") == "allowance_limit":
        record_pause(info.get("reset_after_s"), str(getattr(error, "message", "") or error))
    return verdict


class ForkGoogleAccountProfile(GoogleAccountProfile):
    """Upstream's profile, off until ``google_ai_ultra.enabled`` is true."""

    def listed(self) -> bool:
        return is_enabled()

    def create_client(self, **client_kwargs: Any) -> Any:
        _gate(prime=False)  # inference sends only the bearer; refresh primes when it runs
        return super().create_client(**client_kwargs)

    def subscription_not_ready(self) -> str:
        """Why a chat cannot use this route when no pooled sign-in resolved (read by the runtime
        resolver, which would otherwise fall through to its OpenRouter default)."""
        if not is_enabled():
            return OFF_MESSAGE
        return ("Google AI Ultra plan is not signed in. Sign in from the app's Gemini settings, or run "
                "`hermes auth add google-ai-ultra` on the gateway host.")

    def subscription_route_state(self) -> dict[str, Any]:
        """What the gateway shows for this route. Network-free; reads no credential."""
        models = []
        for model_id in FALLBACK_MODELS:
            levels, default = _account._THINKING_LEVELS[model_id]
            models.append({"id": model_id, "label": MODEL_DISPLAY_NAMES.get(model_id, model_id),
                           "thinking_levels": list(levels), "default_level": default})
        paused_until, pause_reason = pause_state()
        return {"default_model": FALLBACK_MODELS[0], "models": models,
                "paused_until": paused_until, "pause_reason": pause_reason}


def build_profile() -> ForkGoogleAccountProfile:
    """Upstream's profile object with the fork's aliases and gated hooks."""
    values = {f.name: getattr(_upstream_profile, f.name) for f in fields(_upstream_profile) if f.init}
    values.update(
        aliases=ALIASES,
        auth_handler=_auth_handler,
        refresh_credential=_refresh_credential,
        start_pkce_login=_start_pkce_login,
        disconnect_account=_disconnect_account,
        account_status=_account_status,
        classify_api_error=_classify_api_error,
    )
    return ForkGoogleAccountProfile(**values)
