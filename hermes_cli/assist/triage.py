"""``assist.triage``: where a prompt should run (``route``) and whether it left the chat's topic (``drift``).

A free rule pass answers the clear cases. Only what the rules leave open reaches the judge, and one judge
call answers every open key. The judge's deadline is 2.5 s; a late, failed or malformed reply gives the
fallback (``route: main``, ``drift: continuation``, ``source: fallback``). A prompt leaves the main model
only at confidence 0.7 or more, and only when the target exists: ``quick`` needs a quick model, and
``delegate`` needs a code session.
"""

from __future__ import annotations

import re
import time
from typing import Any, Callable, Mapping, Optional

from . import llm, transcript
from .models import JUDGE_TASK

ROUTES = ("main", "quick", "delegate")
TIERS = ("trivial", "lookup", "moderate", "deep", "agentic")
DRIFT_LABELS = ("continuation", "elaboration", "tangent", "new_topic")
LEAVE_MAIN_CONFIDENCE = 0.7
LONG_PROMPT_CHARS = 1200
SHORT_PROMPT_CHARS = 60
NO_DRIFT_USER_TURNS = 4
REASON_LIMIT = 80
TITLE_WORDS = 6

_DEEP = re.compile(
    r"\b(think (?:very |really )?(?:hard|harder|deeply|carefully)|ultrathink|take your time|be thorough|"
    r"deep dive|in depth|in-depth|step by step|think it through|think this through)\b", re.IGNORECASE)
_QUICK = re.compile(
    r"^\s*(?:quick(?:ly)?\b|quick question\b|real quick\b|tl;?dr\b|briefly\b|in (?:one|a) (?:line|word|sentence)\b|"
    r"short answer\b|just (?:tell|give) me\b)|\b(?:quick question|real quick|quickly|in one line|"
    r"in one sentence|short answer|tl;?dr)\b", re.IGNORECASE)
_SMALL_TALK = re.compile(
    r"^\s*(?:hi|hello|hey|thanks|thank you|thanks!|thx|ok|okay|cool|great|nice|got it|good morning|"
    r"good night|cheers|perfect|sounds good)[\s.!]*$", re.IGNORECASE)
_WORK = re.compile(
    r"\b(fix|implement|refactor|debug|build|deploy|commit|merge|rebase|run the|write (?:a|the|some) (?:test|code|"
    r"script|function)|edit|rename|migrate|install|review (?:the|this|my))\b", re.IGNORECASE)

_JUDGE_SYSTEM = """You triage one new prompt in an ongoing chat with an assistant. Reply with one JSON object and nothing else.

{keys}

Be conservative: when unsure, say route "main" and drift "continuation" with low confidence."""

_ROUTE_KEY = """"route": {{"route": "main" | "quick"{delegate}, "tier": "trivial" | "lookup" | "moderate" | "deep" | "agentic", "confidence": 0.0-1.0, "reason": "at most 80 characters, plain words"}}
- "quick": a small fast model can answer this prompt well by itself with the chat's history (a fact, a definition, a short rewrite, a simple follow-up). Not for anything that needs tools, files, careful reasoning or long output.
- "main": everything else.{delegate_rule}"""

_DRIFT_KEY = """"drift": {"label": "continuation" | "elaboration" | "tangent" | "new_topic", "confidence": 0.0-1.0, "title": "at most 6 words naming the new topic, else empty", "short": true | false}
- "continuation": the same thread of work. "elaboration": more depth on the same topic.
- "tangent": a side question related to the chat. "new_topic": unrelated to what the chat is about.
- "short": true when it is a one-question aside that one answer settles."""


def _clamp(value: Any, default: float = 0.0) -> float:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return default
    return min(1.0, max(0.0, number)) if number == number else default


def _route(route: str, tier: str, confidence: float, reason: str, source: str,
           quick_model: Optional[Mapping[str, str]]) -> dict[str, Any]:
    return {"route": route, "tier": tier, "confidence": round(confidence, 2),
            "reason": transcript.clip(reason, REASON_LIMIT), "source": source,
            "quick_model": dict(quick_model) if route == "quick" and quick_model else None}


def _drift(label: str, confidence: float, title: str, short: bool, source: str) -> dict[str, Any]:
    return {"label": label, "confidence": round(confidence, 2),
            "title": transcript.words(" ".join(str(title or "").split()), TITLE_WORDS).rstrip("…") if label in ("tangent", "new_topic") else "",
            "short": bool(short) and label in ("tangent", "new_topic"), "source": source}


def fallback_route() -> dict[str, Any]:
    return _route("main", "moderate", 0.0, "no verdict in time", "fallback", None)


def fallback_drift() -> dict[str, Any]:
    return _drift("continuation", 0.0, "", False, "fallback")


def rule_route(text: str, *, attachments: int, code_session: bool,
               quick_model: Optional[Mapping[str, str]]) -> Optional[dict[str, Any]]:
    """The rule table for ``route``; None when no rule is sure. First match wins:

    1. no quick model, outside a code session    → main
    2. attachments                               → main
    3. a slash command                           → main
    4. a code fence                              → main
    5. "think hard" and similar                  → main (deep)
    6. longer than 1200 characters               → main (deep)
    7. small talk ("thanks", "ok")               → quick (trivial)
    8. "quick"/"briefly" on a short prompt that asks for no work → quick (lookup)
    9. a code session asking for work            → main (agentic); delegation is the judge's call
    """
    body = str(text or "").strip()
    if quick_model is None and not code_session:
        return _route("main", "moderate", 1.0, "no quick model is set up", "rule", None)
    if attachments > 0:
        return _route("main", "moderate", 0.95, "has attachments", "rule", None)
    if body.startswith("/"):
        return _route("main", "moderate", 0.95, "a command", "rule", None)
    if "```" in body:
        return _route("main", "moderate", 0.9, "contains code", "rule", None)
    if _DEEP.search(body):
        return _route("main", "deep", 0.95, "asks for careful thought", "rule", None)
    if len(body) > LONG_PROMPT_CHARS:
        return _route("main", "deep", 0.85, "a long prompt", "rule", None)
    if _SMALL_TALK.match(body):
        return _route("quick", "trivial", 0.9, "small talk", "rule", quick_model)
    asks_work = bool(_WORK.search(body))
    if _QUICK.search(body) and len(body) <= 4 * SHORT_PROMPT_CHARS and not asks_work:
        return _route("quick", "lookup", 0.85, "asks for a quick answer", "rule", quick_model)
    if code_session and asks_work and len(body) <= SHORT_PROMPT_CHARS:
        return _route("main", "agentic", 0.8, "asks for work in a code chat", "rule", None)
    return None


def rule_drift(text: str, *, user_turns: int) -> Optional[dict[str, Any]]:
    """The rule table for ``drift``: a chat's first four user turns never drift, and neither does an empty
    prompt or a command. None when the judge should look."""
    body = str(text or "").strip()
    if user_turns < NO_DRIFT_USER_TURNS:
        return _drift("continuation", 1.0, "", False, "rule")
    if not body or body.startswith("/") or _SMALL_TALK.match(body):
        return _drift("continuation", 0.95, "", False, "rule")
    return None


def judge_route(value: Any, *, code_session: bool, quick_model: Optional[Mapping[str, str]]) -> dict[str, Any]:
    """A judge's ``route`` object as a result. Malformed gives the fallback; a verdict that may not leave
    the main model (low confidence, no target) stays on main and keeps the judge's tier and reason."""
    if not isinstance(value, Mapping) or value.get("route") not in ROUTES:
        return fallback_route()
    route, confidence = str(value["route"]), _clamp(value.get("confidence"))
    tier = value.get("tier") if value.get("tier") in TIERS else "moderate"
    reason = str(value.get("reason") or "")
    if route != "main":
        unsure = confidence < LEAVE_MAIN_CONFIDENCE
        if unsure or (route == "quick" and quick_model is None) or (route == "delegate" and not code_session):
            route = "main"
    return _route(route, tier, confidence, reason, "judge", quick_model)


def judge_drift(value: Any) -> dict[str, Any]:
    if not isinstance(value, Mapping) or value.get("label") not in DRIFT_LABELS:
        return fallback_drift()
    return _drift(str(value["label"]), _clamp(value.get("confidence")), str(value.get("title") or ""),
                  value.get("short") is True, "judge")


def judge_prompts(text: str, open_keys: list[str], turns: list[dict[str, Any]], *, title: str,
                  code_session: bool) -> tuple[str, str]:
    keys = []
    if "route" in open_keys:
        keys.append(_ROUTE_KEY.format(
            delegate=' | "delegate"' if code_session else "",
            delegate_rule=('\n- "delegate": this is a coding chat and the prompt is a self-contained chore '
                           "(a search, a mechanical edit, running a check) that a helper can do while the "
                           "main model stays in charge.") if code_session else ""))
    if "drift" in open_keys:
        keys.append(_DRIFT_KEY)
    system = _JUDGE_SYSTEM.format(keys="\n\n".join(keys))
    history = transcript.render(turns, max_chars=3000, per_turn=400) or "(no earlier turns)"
    user = (f"Chat title: {transcript.clip(title, 120) or '(untitled)'}\n\nRecent turns:\n{history}\n\n"
            f"New prompt:\n{transcript.clip(text, 2000)}")
    return system, user


def triage(text: str, want: list[str], *, attachments: int = 0, code_session: bool = False,
           turns: Optional[list[dict[str, Any]]] = None, title: str = "",
           quick_model: Optional[Mapping[str, str]] = None, judge_model: Optional[Mapping[str, str]] = None,
           can_judge: bool = True, deadline_s: float = llm.JUDGE_DEADLINE_S,
           call: Optional[Callable[..., Any]] = None, clock: Callable[[], float] = time.monotonic) -> dict[str, Any]:
    """The ``assist.triage`` result for *want* (``route`` and/or ``drift``; a key not wanted is left out)."""
    started = clock()
    turns = turns or []
    result: dict[str, Any] = {}
    if "route" in want:
        result["route"] = rule_route(text, attachments=attachments, code_session=code_session, quick_model=quick_model)
    if "drift" in want:
        result["drift"] = rule_drift(text, user_turns=transcript.user_turn_count(turns))
    open_keys = [key for key, value in result.items() if value is None]
    if open_keys:
        verdict = None
        if can_judge:
            system, user = judge_prompts(text, open_keys, turns, title=title, code_session=code_session)
            verdict = llm.json_object(llm.ask(JUDGE_TASK, judge_model, system, user, deadline_s=deadline_s,
                                              max_tokens=220, call=call))
        verdict = verdict or {}
        if "route" in open_keys:
            result["route"] = judge_route(verdict.get("route"), code_session=code_session, quick_model=quick_model)
        if "drift" in open_keys:
            result["drift"] = judge_drift(verdict.get("drift"))
    result["elapsed_ms"] = int((clock() - started) * 1000)
    return result
