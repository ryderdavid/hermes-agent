"""Route A failures (openspec gemini-chat-routes GR11): each way an Antigravity chat turn can fail, as the one
line the chat shows and the actions its error row offers (Retry and Change model). The route never moves the chat
onto another model; the owner picks one with Change model.

A failure's ``route_error`` rides on the turn result and becomes the ``error_surface`` of ``message.complete``
(``agent/error_surface.py``), so the app draws the row without parsing text.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any, Iterable, Optional

ACTIONS = ("retry", "change_model")
QUOTA = "Antigravity's quota is used up for now"
CRASHED = "Antigravity stopped during this turn"
# The served-log patterns (agent/transports/antigravity_served.py) that mean a quota or capacity limit, not a
# plain retry. A guess from agy's log wording until a real quota error is recorded (task 3.3).
_QUOTA = re.compile(r"no capacity|resource.?exhausted|quota|rate.?limit|\b(429|503)\b", re.IGNORECASE)
_RESET_TEXT = re.compile(r"\b(?:resets?|try again|retry)\s+((?:at|in|after)\s+[^.;,\n\]]{1,40})", re.IGNORECASE)
_RESET_KEYS = ("resetTime", "reset_time", "resetsAt", "resets_at", "resetAt", "reset_at")
_RETRY_KEYS = ("retryAfter", "retry_after", "retryAfterSeconds", "retry_after_seconds")


@dataclass(frozen=True)
class RouteFailure:
    code: str
    message: str
    keeps_session: bool = False  # the ACP session stays open (quota, refusal)

    @property
    def failure_reason(self) -> str:
        return f"antigravity_{self.code}"

    def route_error(self) -> dict[str, Any]:
        return {"route": "antigravity", "code": self.failure_reason, "message": self.message,
                "actions": list(ACTIONS), "retryable": True}


def _texts(value: Any) -> Iterable[str]:
    if isinstance(value, dict):
        for item in value.values():
            yield from _texts(item)
    elif isinstance(value, (list, tuple)):
        for item in value:
            yield from _texts(item)
    elif value is not None:
        yield str(value)


def _reset_phrase(rpc_error: Optional[dict], texts: list[str]) -> Optional[str]:
    """When agy said when the limit lifts: a reset time or a retry delay from the error data, else from the text."""
    data = (rpc_error or {}).get("data")
    if isinstance(data, dict):
        for key in _RESET_KEYS:
            if data.get(key):
                return f"at {data[key]}"
        for key in _RETRY_KEYS:
            if isinstance(data.get(key), (int, float)) and not isinstance(data.get(key), bool):
                return f"in {data[key]:g} s"
    for text in texts:
        if found := _RESET_TEXT.search(text):
            return found.group(1).strip()
    return None


def quota_failure(rpc_error: Optional[dict], error_text: str = "",
                  log_lines: Iterable[str] = ()) -> Optional[RouteFailure]:
    """A quota or capacity failure from a turn error or agy's log lines for the turn; None when neither says so."""
    texts = [*_texts(rpc_error), error_text, *log_lines]
    if not any(_QUOTA.search(text) for text in texts if text):
        return None
    reset = _reset_phrase(rpc_error, texts)
    return RouteFailure("quota", f"{QUOTA}; agy says it resets {reset}." if reset else f"{QUOTA}.", keeps_session=True)


def startup_failure(exc: Any, startup_timeout_seconds: float) -> RouteFailure:
    """A failure before the turn's prompt (``AntigravityWorkerError``): not installed, slots busy, not signed in,
    an API-key sign-in, a start-up timeout, another mode; else the error as raised."""
    from agent.antigravity_route import API_KEY_SIGN_IN, NOT_INSTALLED, NOT_SIGNED_IN
    from agent.antigravity_worker import CHAT_SLOTS_BUSY
    stage, text = str(getattr(exc, "stage", "") or ""), str(exc)
    if stage == "availability" and NOT_INSTALLED in text:
        return RouteFailure("not_installed", NOT_INSTALLED)
    if stage == "availability" and CHAT_SLOTS_BUSY in text:
        return RouteFailure("slots_busy", CHAT_SLOTS_BUSY)
    if stage == "auth":
        return RouteFailure("api_key_sign_in", API_KEY_SIGN_IN) if API_KEY_SIGN_IN in text \
            else RouteFailure("not_signed_in", NOT_SIGNED_IN)
    if getattr(exc, "kind", None) == "startup_timeout":
        return RouteFailure("startup_timeout", f"Antigravity did not start in {float(startup_timeout_seconds):g} s")
    if stage == "mode_selection":
        return RouteFailure("mode", text)
    return RouteFailure(f"{stage or 'turn'}_failed", text)


def turn_failure(outcome: Any, log_lines: Iterable[str] = ()) -> RouteFailure:
    """A failed or timed-out turn (``TurnOutcome``): crash, refusal, quota; else the error as reported."""
    from agent.transports.antigravity_acp_session import REFUSAL_TEXT
    kind = getattr(outcome, "kind", None)
    if kind == "lost":
        return RouteFailure("crashed", CRASHED)
    if kind == "refusal":
        return RouteFailure("refused", REFUSAL_TEXT, keeps_session=True)
    if outcome.status == "error" and (quota := quota_failure(getattr(outcome, "rpc_error", None),
                                                             str(outcome.error or ""), log_lines)):
        return quota
    if outcome.status == "timeout":
        return RouteFailure("turn_timeout", str(outcome.error or "Antigravity's turn timed out."))
    return RouteFailure("turn_failed", str(outcome.error or "Antigravity's turn failed."))
