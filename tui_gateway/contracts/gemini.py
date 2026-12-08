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


class GeminiRoutesResult(Result):
    antigravity: AntigravityRouteState
    gemini_api: GeminiApiRouteState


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
