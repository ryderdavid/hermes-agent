"""Gemini routes (``methods_gemini.py``, GR19): both routes' state for the app's Gemini page, their
settings, the 1Password key test and this month's metered usage. No result carries the Gemini API
key; ``gemini.routes.set`` accepts only a 1Password reference (``op://vault/item/field``).
"""

from __future__ import annotations

from .base import Params, Result, WireEnum
from .common import ProfileParams
from .registry import method

# ── shapes ────────────────────────────────────────────────────────────────────────────────────


class GeminiAtLimit(WireEnum):
    stop = "stop"
    fallback = "fallback"


class GeminiKeyState(WireEnum):
    works = "works"
    refused = "refused"
    unreachable = "unreachable"
    unknown = "unknown"


class AntigravityRouteState(Result):
    """Route A (subscription, experimental). ``signed_in`` is null until route A's chat holder reports
    it; ``models`` is empty until its model probe has run."""

    labels: list[str]
    found: bool
    version: str | None = None
    error: str | None = None
    signed_in: bool | None = None
    models: list[str]
    live_chat_sessions: int
    default_model: str
    idle_timeout_seconds: int


class GeminiBudgetState(Result):
    """This calendar month (profile time zone) against the budget. Hermes' estimate, not Google's bill."""

    month: str
    monthly_usd: float
    spent_usd: float
    fraction: float
    warning: bool
    stopped: bool
    calls: int
    input_tokens: int
    cached_tokens: int
    output_tokens: int
    thinking_tokens: int
    at_limit: GeminiAtLimit
    fallback_provider: str
    fallback_model: str
    estimate: bool
    note: str


class GeminiAllow(Result):
    """GR13a: where Gemini API models may run. Defaults: chats on, delegated tasks off, background off."""

    chat: bool
    delegation: bool
    background: bool


class GeminiApiRouteState(Result):
    """Route B (metered). ``available`` is false with ``unavailable_reason`` while off, unlinked or
    refused. ``listed_models`` is null before the first key test."""

    labels: list[str]
    enabled: bool
    available: bool
    unavailable_reason: str | None = None
    key_ref_set: bool
    key_ref: str
    key_state: GeminiKeyState
    models: list[str]
    listed_models: list[str] | None = None
    default_model: str
    paid_per_call: bool
    allow: GeminiAllow
    budget: GeminiBudgetState | None = None


class GoogleAiUltraModel(Result):
    """One model of the plan with its own ``thinkingLevel`` values (weakest first) and default."""

    id: str
    label: str
    thinking_levels: list[str]
    default_level: str


class GoogleAiUltraRouteState(Result):
    """Google AI Ultra plan (subscription; provider ``google-ai-ultra``). ``unavailable_reason`` is
    ``off`` until the owner sets ``google_ai_ultra.enabled`` (nothing is contacted and no stored
    sign-in is read while off), ``not_installed`` when the provider is absent, else null.
    ``expires_at`` is when the sign-in itself lapses. ``paused_until`` / ``pause_reason`` are set
    while the monthly allowance is used up and Google said when it resets. Never a token or key."""

    labels: list[str]
    installed: bool
    signed_in: bool
    email: str | None = None
    expires_at: str | None = None
    default_model: str
    models: list[GoogleAiUltraModel]
    paused_until: str | None = None
    pause_reason: str | None = None
    pilot_ends: str
    unavailable_reason: str | None = None


class GeminiRoutesResult(Result):
    antigravity: AntigravityRouteState
    gemini_api: GeminiApiRouteState
    google_ai_ultra: GoogleAiUltraRouteState


class GeminiUltraSigninStartResult(Result):
    """Open ``auth_url`` in a browser. The gateway host listens on ``127.0.0.1:port``; a browser on
    another device is redirected to its own ``127.0.0.1:port``, and the caller forwards that URL to
    ``gemini.ultra.signin.complete``. ``state`` is the value the callback must carry."""

    auth_url: str
    port: int
    state: str


class GeminiUltraSigninCompleteParams(ProfileParams):
    callback_url: str


class GeminiUltraSignoutParams(ProfileParams):
    """``revoke``: also revoke Hermes' access at Google before removing the local sign-in."""

    revoke: bool = False


class GeminiFallbackModel(Params):
    provider: str
    model: str


class GeminiAllowChanges(Params):
    chat: bool | None = None
    delegation: bool | None = None
    background: bool | None = None


class GeminiApiChanges(Params):
    enabled: bool | None = None
    key_ref: str | None = None
    default_model: str | None = None
    monthly_usd: float | None = None
    at_limit: GeminiAtLimit | None = None
    fallback_model: GeminiFallbackModel | None = None
    allow: GeminiAllowChanges | None = None


class AntigravityChanges(Params):
    default_model: str | None = None
    idle_timeout_seconds: int | None = None


class GeminiRoutesSetParams(ProfileParams):
    """Only the fields sent change. Turning route B on needs a reference (sent or already set)."""

    gemini_api: GeminiApiChanges | None = None
    antigravity: AntigravityChanges | None = None


class GeminiKeyTestResult(Result):
    """``models`` says which of route B's ids the API lists (null when the test did not reach it)."""

    ok: bool
    state: GeminiKeyState
    message: str
    models: dict[str, bool] | None = None


class GeminiUsageTotals(Result):
    calls: int
    input_tokens: int
    cached_tokens: int
    output_tokens: int
    thinking_tokens: int
    spent_usd: float


class GeminiUsageDay(GeminiUsageTotals):
    day: str


class GeminiUsageSession(GeminiUsageTotals):
    session_id: str


class GeminiUsageResult(Result):
    month: str
    totals: GeminiUsageTotals
    by_day: list[GeminiUsageDay]
    by_session: list[GeminiUsageSession]


# ── methods ───────────────────────────────────────────────────────────────────────────────────

method("gemini.routes.get", params=ProfileParams, result=GeminiRoutesResult,
       doc="Both Gemini routes: Antigravity (subscription) and the Gemini API (metered, budgeted).")
method("gemini.routes.set", params=GeminiRoutesSetParams, result=GeminiRoutesResult,
       doc="Change route settings; never accepts a key value, only a 1Password reference.")
method("gemini.key.test", params=ProfileParams, result=GeminiKeyTestResult,
       doc="Read the key through 1Password Connect and make one free call (list models); the key is never returned.")
method("gemini.usage.get", params=ProfileParams, result=GeminiUsageResult,
       doc="This month's Gemini API ledger totals, by day and by session (Hermes' estimate).")
method("gemini.ultra.signin.start", params=ProfileParams, result=GeminiUltraSigninStartResult,
       doc="Begin the Google AI Ultra plan sign-in on the gateway host (PKCE loopback, no browser opened); a second start cancels the first.")
method("gemini.ultra.signin.complete", params=GeminiUltraSigninCompleteParams, result=GeminiRoutesResult,
       doc="Finish the sign-in with the callback URL the browser was redirected to; state is verified.")
method("gemini.ultra.signout", params=GeminiUltraSignoutParams, result=GeminiRoutesResult,
       doc="Remove the Google AI Ultra plan sign-in on this install; revoke also revokes access at Google.")
