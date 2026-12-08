"""The Gemini native client for route B: key from memory, budget check, ledger row per call.

Every client the ``gemini`` provider builds (the chat or thread agent, auxiliary tasks) comes from
:func:`make_gemini_client`, so this is the one place a route-B request is sent:

* before each request: the route must be on and this month's estimate under the budget, else
  nothing is sent (:func:`agent.gemini_route.before_call`);
* the ``x-goog-api-key`` header gets the key held in memory; a 401/403 re-reads it from
  1Password Connect once, and a second refusal marks the key refused (route unavailable);
* after each request: one ledger row with ``usageMetadata`` tokens and the estimated cost.
"""

from __future__ import annotations

import logging
import re
from decimal import Decimal
from typing import Any, Callable, Iterator, Optional

from agent.gemini_native_adapter import GeminiAPIError, GeminiNativeClient, _usage_from_metadata
from agent import gemini_route

logger = logging.getLogger(__name__)

_MODEL_IN_URL = re.compile(r"/models/([^/:?]+):")
_AUTH_STATUSES = (401, 403)
# A model with no bundled Google rate (e.g. gemini-2.5-flash-preview-tts, price not yet confirmed) is
# charged at gemini-4-argon's rate from 2026-12-01 ($4 / $20 / $0.20 per 1M input / output / cached),
# the highest Gemini 4 rate — a guess that errs high. The Gemini 4 ids themselves are on the card.
_UNPRICED_RATES = (Decimal("4.00"), Decimal("20.00"), Decimal("0.20"))
_UNPRICED_SOURCE = "fallback:gemini-4-argon-from-2026-12-01"

LedgerContext = Callable[[], tuple[str, str]]
# Ledger kind -> the GR13a switch that must allow the call.
_USE_FOR_KIND = {"chat": "chat", "thread": "delegation", "auxiliary": "background", "background": "background"}


def _ambient_context() -> tuple[str, str]:
    """``(session_id, kind)`` for calls made outside an agent's own loop (auxiliary tasks)."""
    try:
        from gateway.session_context import get_session_env
        return get_session_env("HERMES_SESSION_ID", "") or "", "auxiliary"
    except Exception:
        return "", "auxiliary"


def estimate_cost(model: str, *, prompt_tokens: int, cached_tokens: int, output_tokens: int,
                  thinking_tokens: int) -> tuple[float, str]:
    """``(usd, source)`` from the bundled Google rate card only (never a network lookup)."""
    from agent.usage_pricing import CanonicalUsage, _lookup_official_docs_pricing, estimate_usage_cost, resolve_billing_route
    uncached = max(0, prompt_tokens - cached_tokens)
    billed_output = output_tokens + thinking_tokens
    route = resolve_billing_route(model, provider="gemini")
    if _lookup_official_docs_pricing(route) is not None:
        usage = CanonicalUsage(input_tokens=uncached, output_tokens=billed_output, cache_read_tokens=cached_tokens,
                               reasoning_tokens=thinking_tokens)
        result = estimate_usage_cost(model, usage, provider="gemini")
        if result.amount_usd is not None:
            return float(result.amount_usd), str(result.pricing_version or result.source)
    rin, rout, rcache = _UNPRICED_RATES
    amount = (Decimal(uncached) * rin + Decimal(billed_output) * rout + Decimal(cached_tokens) * rcache) / Decimal(1_000_000)
    return float(amount), _UNPRICED_SOURCE


def record_usage(model: str, usage: Any, *, session_id: str, kind: str) -> None:
    """One ledger row for a route-B call from OpenAI-shaped ``usage`` (``_usage_from_metadata``). Also
    used by Gemini TTS, which sends its own requests. A database failure is logged, never raised."""
    prompt = int(getattr(usage, "prompt_tokens", 0) or 0)
    completion = int(getattr(usage, "completion_tokens", 0) or 0)
    details = getattr(usage, "prompt_tokens_details", None)
    cached = int(getattr(details, "cached_tokens", 0) or 0)
    thinking = int(getattr(getattr(usage, "completion_tokens_details", None), "reasoning_tokens", 0) or 0)
    visible = max(0, completion - thinking)
    cost, source = estimate_cost(model, prompt_tokens=prompt, cached_tokens=cached, output_tokens=visible,
                                 thinking_tokens=thinking)
    try:
        from agent.gemini_ledger import record_call
        record_call(session_id=session_id, kind=kind, model=model, input_tokens=max(0, prompt - cached),
                    cached_tokens=cached, output_tokens=visible, thinking_tokens=thinking,
                    estimated_cost_usd=cost, cost_source=source)
    except Exception:
        logger.warning("Gemini API ledger row not written (model=%s)", model, exc_info=True)


class MeteredGeminiClient(GeminiNativeClient):
    """``GeminiNativeClient`` that never holds the key in its own fields (``api_key`` is the placeholder)."""

    def __init__(self, *, base_url: Optional[str] = None, default_headers: Optional[dict[str, str]] = None,
                 timeout: Any = None, http_client: Any = None, context: Optional[LedgerContext] = None, **_: Any):
        super().__init__(api_key=gemini_route.ROUTE_KEY_PLACEHOLDER, base_url=base_url,
                         default_headers=default_headers, timeout=timeout, http_client=http_client)
        self._context = context or _ambient_context

    def _use(self) -> str:
        try:
            _session, kind = self._context()
        except Exception:
            kind = "auxiliary"
        return _USE_FOR_KIND.get(kind, "background")

    def _auth_headers(self) -> dict[str, str]:
        return {"x-goog-api-key": gemini_route.get_key()}

    # ── ledger ────────────────────────────────────────────────────────────────────────────────
    def _record(self, model: str, usage: Any) -> None:
        try:
            session_id, kind = self._context()
        except Exception:
            session_id, kind = "", "unknown"
        record_usage(model, usage, session_id=session_id, kind=kind)

    def _refused_twice(self) -> gemini_route.GeminiRouteUnavailable:
        gemini_route.set_key_state("refused")
        gemini_route.clear_keys(gemini_route._home_id())
        return gemini_route.GeminiRouteUnavailable(gemini_route.MSG_REFUSED)

    # ── requests ──────────────────────────────────────────────────────────────────────────────
    def _generate(self, url: str, request: dict[str, Any], timeout: Any) -> dict[str, Any]:
        gemini_route.before_call(use=self._use())
        model = (m.group(1) if (m := _MODEL_IN_URL.search(url)) else "")
        try:
            response = super()._generate(url, request, timeout)
        except GeminiAPIError as exc:
            if exc.status_code not in _AUTH_STATUSES:
                raise
            gemini_route.get_key(force=True)
            try:
                response = super()._generate(url, request, timeout)
            except GeminiAPIError as again:
                if again.status_code in _AUTH_STATUSES:
                    raise self._refused_twice() from None
                raise
        gemini_route.set_key_state("works")
        self._record(model, _usage_from_metadata(response.get("usageMetadata") or {}))
        return response

    def _stream_completion(self, model: str, url: str, request: dict[str, Any], timeout: Any) -> Iterator[Any]:
        gemini_route.before_call(use=self._use())
        usage, sent, retried = None, False, False
        try:
            while True:
                try:
                    for chunk in super()._stream_completion(model, url, request, timeout):
                        sent = True
                        if getattr(chunk, "usage", None) is not None:
                            usage = chunk.usage
                        yield chunk
                    break
                except GeminiAPIError as exc:
                    if sent or exc.status_code not in _AUTH_STATUSES:
                        raise
                    if retried:
                        raise self._refused_twice() from None
                    retried = True
                    gemini_route.get_key(force=True)
            gemini_route.set_key_state("works")
        finally:
            if sent or usage is not None:
                self._record(model, usage)


def make_gemini_client(*, base_url: Optional[str] = None, default_headers: Optional[dict[str, str]] = None,
                       timeout: Any = None, http_client: Any = None, context: Optional[LedgerContext] = None,
                       **_: Any) -> MeteredGeminiClient:
    """The only constructor for provider ``gemini`` clients. Any passed ``api_key`` (an env or pool
    key) is ignored: route B sends the 1Password key or nothing. Refuses while the route is off."""
    gemini_route.require_available()
    return MeteredGeminiClient(base_url=base_url, default_headers=default_headers, timeout=timeout,
                               http_client=http_client, context=context)


def agent_context(agent: Any) -> LedgerContext:
    """Ledger attribution for an agent's own calls: its live session id; ``thread`` when delegated,
    ``background`` for a background fork (``agent_use``), else ``chat``."""
    import weakref
    try:
        ref = weakref.ref(agent)
    except TypeError:  # an object without weakref support (test stand-ins)
        ref = lambda: agent

    def _ctx() -> tuple[str, str]:
        live = ref()
        if live is None:
            return "", "chat"
        use = gemini_route.agent_use(live)
        return str(getattr(live, "session_id", "") or ""), {"delegation": "thread", "background": "background"}.get(use, "chat")
    return _ctx
