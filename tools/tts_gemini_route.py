"""Which Gemini API key Gemini TTS sends, and how its calls are metered (gemini-chat-routes GR13a, GR14).

Decision (hermes-agent-m82.9, for owner review): a Gemini TTS request is a **background** use of
route B, the metered Gemini API.

* Route B on (``providers.gemini.enabled``): TTS sends the key held in memory from
  ``providers.gemini.key_ref`` (1Password Connect, :func:`agent.gemini_route.get_key`), and only
  while ``providers.gemini.allow.background`` is on. The month's budget is checked before every
  request and each request writes one ledger row (kind ``tts``). A 401/403 re-reads the key once;
  a second refusal marks it refused, as for chats. ``GEMINI_API_KEY`` / ``GOOGLE_API_KEY`` are
  ignored, so an env key cannot bypass the switch or the budget.
* Route B off: a ``GEMINI_API_KEY`` / ``GOOGLE_API_KEY`` already in the environment, ``.env`` or
  the credential pool keeps working as before (unmetered by Hermes). Hermes no longer writes
  those names (m82.8), so a new setup goes through route B.

Streaming ``auto`` never picks Gemini while route B is on: the metered route is never chosen by
automatic selection (GR13a).
"""

from __future__ import annotations

import logging
from typing import Any, NamedTuple, Optional

logger = logging.getLogger(__name__)

USE = "background"
LEDGER_KIND = "tts"
AUTH_STATUSES = (401, 403)
MSG_NEEDS_ROUTE = ("Gemini TTS needs the Gemini API key from 1Password: turn on the Gemini API and allow "
                   "background tasks (Settings → Model → Gemini). An existing GEMINI_API_KEY is used only "
                   "while the Gemini API is off.")


class TTSKey(NamedTuple):
    value: str
    metered: bool  # True: route B's 1Password key (budget + ledger); False: a legacy env key


def route_b_on(cfg: Optional[dict] = None) -> bool:
    from agent import gemini_route
    return bool(gemini_route.settings(cfg)["enabled"])


def _legacy_key() -> str:
    from agent.gemini_route import ROUTE_KEY_PLACEHOLDER
    from tools.tts_tool import _resolve_provider_key
    for env_var in ("GEMINI_API_KEY", "GOOGLE_API_KEY"):
        key = _resolve_provider_key(env_var, "gemini")
        if key and key != ROUTE_KEY_PLACEHOLDER:
            return key
    return ""


def unavailable_reason(cfg: Optional[dict] = None) -> Optional[str]:
    """Why Gemini TTS cannot run now, or None. Passive: no 1Password or Google request."""
    if route_b_on(cfg):
        from agent import gemini_route
        return gemini_route.unavailable_reason(cfg, use=USE)
    return None if _legacy_key() else MSG_NEEDS_ROUTE


def available() -> bool:
    try:
        return unavailable_reason() is None
    except Exception:
        logger.debug("Gemini TTS availability check failed", exc_info=True)
        return False


def resolve_key() -> TTSKey:
    """The key for one Gemini TTS request. Raises ``ValueError`` with a plain reason (route off, not
    allowed for background tasks, 1Password unreachable) or ``RuntimeError`` (budget reached)."""
    if route_b_on():
        from agent import gemini_route
        gemini_route.before_call(use=USE)
        return TTSKey(gemini_route.get_key(), True)
    key = _legacy_key()
    if not key:
        raise ValueError(MSG_NEEDS_ROUTE)
    return TTSKey(key, False)


def check_host(key: TTSKey, base_url: str) -> None:
    """Route B's key goes only to Google (``*.googleapis.com``), never to a configured proxy or other
    host; a legacy env key goes wherever ``tts.gemini.base_url`` / ``GEMINI_BASE_URL`` points, as before."""
    if not key.metered:
        return
    from urllib.parse import urlparse
    host = (urlparse(base_url).hostname or "").lower()
    if host != "googleapis.com" and not host.endswith(".googleapis.com"):
        raise ValueError(f"Gemini TTS sends the Gemini API key from 1Password only to Google, not to {host or base_url!r}; "
                         "remove tts.gemini.base_url / GEMINI_BASE_URL")


def reread(key: TTSKey) -> Optional[TTSKey]:
    """After a 401/403: route B's key re-read once from 1Password; None for a legacy key (no retry)."""
    if not key.metered:
        return None
    from agent import gemini_route
    return TTSKey(gemini_route.get_key(force=True), True)


def refused(key: TTSKey) -> Optional[Exception]:
    """After a second 401/403 on route B: mark the key refused (route unavailable) and return the error
    to raise; None for a legacy key (the caller reports Google's error as before)."""
    if not key.metered:
        return None
    from agent import gemini_route
    gemini_route.set_key_state("refused")
    gemini_route.clear_keys(gemini_route._home_id())
    return gemini_route.GeminiRouteUnavailable(gemini_route.MSG_REFUSED)


def succeeded(key: TTSKey, model: str, usage_metadata: Optional[dict[str, Any]]) -> None:
    """After a route-B request Google answered: key works, one ledger row. No-op for a legacy key."""
    if not key.metered:
        return
    from agent import gemini_route
    from agent.gemini_metered_client import record_usage
    from agent.gemini_native_adapter import _usage_from_metadata
    gemini_route.set_key_state("works")
    try:
        from gateway.session_context import get_session_env
        session_id = get_session_env("HERMES_SESSION_ID", "") or ""
    except Exception:
        session_id = ""
    record_usage(model, _usage_from_metadata(usage_metadata or {}), session_id=session_id, kind=LEDGER_KIND)
