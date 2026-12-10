"""Which repository a request is about, what kind of request it is, and a short title.

Order: the owner's explicit hint, then keyword heuristics over the request and the recent chat,
then one small auxiliary-model call, else ``target=None`` and the run asks the owner.
"""

from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass
from typing import Callable, Optional

logger = logging.getLogger(__name__)

# Weighted words. A word about the thing on the phone points at the app; a word about the
# process behind it points at the gateway.
_APP = {
    "screen": 2, "tap": 2, "taps": 2, "tapping": 2, "button": 2, "buttons": 2, "notification": 2,
    "notifications": 2, "apk": 3, "composer": 2, "fold": 2, "fold8": 3, "app": 2, "layout": 2,
    "android": 3, "compose": 2, "scroll": 2, "scrolling": 2, "swipe": 2, "keyboard": 2, "icon": 2,
    "theme": 1, "font": 1, "animation": 2, "flicker": 2, "flickers": 2, "picker": 2, "bubble": 2,
    "drawer": 2, "sheet": 2, "widget": 2, "rotate": 2, "rotation": 2, "haptic": 2, "phone": 2,
    "tablet": 2, "toolbar": 2, "dialog": 1, "chip": 1, "padding": 2, "dark": 1, "ui": 1,
}
_GATEWAY = {
    "gateway": 3, "server": 2, "tool": 2, "tools": 2, "routing": 2, "cron": 3, "session": 1,
    "sessions": 1, "api": 2, "dashboard": 3, "restart": 2, "restarts": 2, "telegram": 3,
    "discord": 3, "slack": 3, "prompt": 1, "memory": 2, "skill": 2, "skills": 2, "kanban": 3,
    "subagent": 2, "delegation": 2, "compression": 2, "provider": 2, "token": 1, "tokens": 1,
    "launchd": 3, "profile": 2, "mcp": 3, "webhook": 3, "cli": 2, "tui": 2, "python": 3,
    "transcript": 1, "timeout": 1, "rpc": 2, "websocket": 2, "epic": 2, "bead": 1, "beads": 1,
}
_FEATURE = re.compile(
    r"\b(add|adds|adding|support|allow|let me|can you make|could you make|would be nice|"
    r"i want|i'd like|i wish|new option|new setting|feature|implement|make it possible)\b", re.IGNORECASE)
_IDEA = re.compile(r"\b(idea|maybe|what if|someday|consider|think about|brainstorm)\b", re.IGNORECASE)
_BUG = re.compile(
    r"\b(bug|broken|breaks|crash|crashes|crashed|fails|failing|error|wrong|doesn't|does not|"
    r"don't|isn't|won't|can't|cannot|stuck|freez|flicker|regression|fix|glitch|missing|lost)\b",
    re.IGNORECASE)
_WORD = re.compile(r"[a-z0-9]+")
KINDS = ("bug", "feature", "idea")
TITLE_MAX = 80

Llm = Callable[[str], Optional[str]]


@dataclass(frozen=True)
class Decision:
    target: Optional[str]
    kind: str
    title: str
    #: How the target was chosen: ``hint`` | ``keywords`` | ``model`` | ``none``.
    by: str


def score(text: str) -> tuple[int, int]:
    """``(app score, gateway score)`` of *text*."""
    words = _WORD.findall((text or "").lower())
    return sum(_APP.get(word, 0) for word in words), sum(_GATEWAY.get(word, 0) for word in words)


def _by_keywords(request: str, context: str) -> Optional[str]:
    app, gateway = score(request)
    if app != gateway and max(app, gateway) >= 2:
        return "app" if app > gateway else "gateway"
    # The request alone is silent or tied: let the recent chat break it, at a higher bar.
    ctx_app, ctx_gateway = score(context)
    app, gateway = app * 3 + ctx_app, gateway * 3 + ctx_gateway
    if max(app, gateway) >= 6 and max(app, gateway) >= 2 * min(app, gateway) + 2:
        return "app" if app > gateway else "gateway"
    return None


def classify_kind(request: str) -> str:
    if _IDEA.search(request) and not _BUG.search(request):
        return "idea"
    if _FEATURE.search(request) and not _BUG.search(request):
        return "feature"
    return "bug"


def make_title(request: str) -> str:
    """The request's first sentence as a title: one line, capitalized, at most 80 characters."""
    line = next((part.strip() for part in (request or "").splitlines() if part.strip()), "")
    line = re.split(r"(?<=[.!?])\s", line, maxsplit=1)[0].rstrip(".!? ")
    line = re.sub(r"\s+", " ", line)
    if len(line) > TITLE_MAX:
        line = line[:TITLE_MAX - 1].rsplit(" ", 1)[0].rstrip(",;: ") + "…"
    return (line[:1].upper() + line[1:]) if line else "Self-build request"


_MODEL_PROMPT = (
    "Hermes is two programs: an Android app (Jetpack Compose: screens, layout, taps, "
    "notifications) and a Python gateway (server, agent loop, tools, model routing, cron, "
    "sessions, API, dashboard). Decide which one the request below is about.\n"
    'Answer with one JSON object and nothing else: {"target": "app" | "gateway" | "unknown", '
    '"kind": "bug" | "feature" | "idea", "title": "<at most 70 characters, plain words>"}\n\n'
    "Request:\n__REQUEST__\n\nRecent chat (may be unrelated):\n__CONTEXT__\n")


def _by_model(request: str, context: str, llm: Llm) -> Optional[dict]:
    try:
        raw = llm(_MODEL_PROMPT.replace("__REQUEST__", request[:2000])
                  .replace("__CONTEXT__", context[-3000:] or "(none)"))
    except Exception:
        logger.info("selfbuild: target classification call failed", exc_info=True)
        return None
    match = re.search(r"\{.*\}", raw or "", re.DOTALL)
    if match is None:
        return None
    try:
        answer = json.loads(match.group(0))
    except ValueError:
        return None
    return answer if isinstance(answer, dict) else None


def classify(request: str, *, hint: Optional[str] = None, context: str = "",
             llm: Optional[Llm] = None) -> Decision:
    """Decide target, kind and title for *request* (the text after the mention)."""
    kind, title = classify_kind(request), make_title(request)
    if hint in ("app", "gateway"):
        return Decision(hint, kind, title, "hint")
    target = _by_keywords(request, context)
    if target is not None:
        return Decision(target, kind, title, "keywords")
    answer = _by_model(request, context, llm) if llm is not None and request.strip() else None
    if answer is not None:
        if answer.get("kind") in KINDS:
            kind = answer["kind"]
        model_title = answer.get("title")
        if isinstance(model_title, str) and model_title.strip():
            title = make_title(model_title)
        if answer.get("target") in ("app", "gateway"):
            return Decision(answer["target"], kind, title, "model")
    return Decision(None, kind, title, "none")


def auxiliary_llm(prompt: str) -> Optional[str]:
    """One small side call through the auxiliary client (the title generator's route)."""
    from agent.auxiliary_client import call_llm
    response = call_llm(task="title_generation", messages=[{"role": "user", "content": prompt}],
                        max_tokens=200, temperature=None, timeout=20,
                        reasoning_config={"enabled": False})
    return response.choices[0].message.content
