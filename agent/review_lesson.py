"""The self-improvement card's lesson: a headline + one or two sentences on what a background review
actually changed, grounded in the successful skill/memory writes of the review fork.

The legacy receipt (``display.review.summary_callback``) stays the record's ``text`` so every client
keeps rendering. Evidence is collected only from applied results (a staged proposal, a failed or
rolled-back batch, or a merely proposed argument never counts), redacted and bounded before a fast
route (``auxiliary.activity_summary``) sees it. The chosen record is stored once as a display-only
``review_summary`` row with a stable ``review_id`` before any client is notified, so live and reopened
chats show the same card without another model call. Any failure leaves the receipt alone.
"""

from __future__ import annotations

import json
import logging
import re
import uuid
from typing import Any, Optional

logger = logging.getLogger(__name__)

REVIEW_DISPLAY_KIND = "review_summary"

_EVIDENCE_MAX_ITEMS = 6
_EXCERPT_MAX_CHARS = 300
_HEADLINE_MAX_CHARS = 90
_EXPLANATION_MAX_CHARS = 360
_SENTENCE_END_RE = re.compile(r"[.!?](?:\s|$)")


class ReviewSummary(str):
    """The legacy receipt string, carrying the structured record for callbacks that read it. Callbacks
    built on ``str(message)`` keep working unchanged."""

    payload: dict[str, Any]

    def __new__(cls, text: str, payload: dict[str, Any]):
        obj = super().__new__(cls, text)
        obj.payload = payload
        return obj


def review_summary_payload(message: Any) -> dict[str, Any]:
    """The ``review.summary`` frame for a ``background_review_callback`` argument."""
    payload = getattr(message, "payload", None)
    return dict(payload) if isinstance(payload, dict) else {"text": str(message)}


# ── evidence ─────────────────────────────────────────────────────────────────────────────────


def _excerpt(value: Any) -> str:
    from agent.redact import redact_for_egress
    text = redact_for_egress(str(value or "")).strip()
    return text[:_EXCERPT_MAX_CHARS] + ("…" if len(text) > _EXCERPT_MAX_CHARS else "")


def _item(kind: str, name: Any, action: Any, before: Any = "", after: Any = "") -> dict[str, str]:
    item = {"kind": kind, "name": str(name or ""), "action": str(action or "")}
    for key, value in (("before", before), ("after", after)):
        if text := _excerpt(value):
            item[key] = text
    return item


def _skill_batch_evidence(data: dict, detail: dict) -> list[dict]:
    if not data.get("operations_applied") or not isinstance(data.get("results"), list):
        return []  # an aborted batch rolled back every op
    ops = detail.get("operations")
    ops = ops if isinstance(ops, list) else []
    items = []
    for index, result in enumerate(data["results"]):
        if not isinstance(result, dict) or result.get("success") is not True:
            continue
        op = ops[index] if index < len(ops) and isinstance(ops[index], dict) else {}
        items.append(_item("skill", result.get("name"), result.get("action"),
                           op.get("old_string", ""), op.get("new_string") or op.get("content", "")))
    return items


def _skill_evidence(data: dict, detail: dict) -> list[dict]:
    if "results" in data:
        return _skill_batch_evidence(data, detail)
    change = data.get("_change") if isinstance(data.get("_change"), dict) else {}
    before = change.get("old") or detail.get("old_string", "")
    after = change.get("new") or change.get("description") or detail.get("new_string", "")
    return [_item("skill", detail.get("name"), detail.get("action"), before, after)]


def _memory_evidence(detail: dict) -> list[dict]:
    target = detail.get("target") or "memory"
    ops = detail.get("operations")
    ops = [op for op in ops if isinstance(op, dict)] if isinstance(ops, list) and ops else [detail]
    return [_item("memory", target, op.get("action"), op.get("old_text", ""), op.get("content", "")) for op in ops]


def collect_applied_evidence(review_messages: list[dict], prior_snapshot: list[dict]) -> list[dict]:
    """Bounded, redacted before/after excerpts of the review fork's applied skill/memory writes."""
    from agent.background_review import _collect_review_call_details, _prior_tool_keys, _tool_messages
    prior_ids, _contents = _prior_tool_keys(prior_snapshot)
    _ids, call_details = _collect_review_call_details(review_messages)
    evidence: list[dict] = []
    for msg in _tool_messages(review_messages):
        tcid = msg.get("tool_call_id")
        detail = call_details.get(tcid) if tcid and tcid not in prior_ids else None
        if detail is None:
            continue
        try:
            data = json.loads(msg.get("content") or "{}")
        except (json.JSONDecodeError, TypeError):
            continue
        if not isinstance(data, dict) or data.get("success") is not True or data.get("staged"):
            continue
        evidence.extend(_skill_evidence(data, detail) if detail.get("tool") == "skill_manage"
                        else _memory_evidence(detail))
    return [item for item in evidence if item.get("after") or item.get("before")][:_EVIDENCE_MAX_ITEMS]


# ── lesson ───────────────────────────────────────────────────────────────────────────────────

_LESSON_SYSTEM = (
    "A personal AI agent just applied the changes below to its saved skills or memory. Write the lesson for a "
    "small card in the user's chat. Reply with JSON only: {\"headline\": \"...\", \"explanation\": \"...\"}. "
    "headline: at most 10 words naming the learned behaviour (e.g. \"Name your fork as the merge destination\"), "
    "no trailing period. explanation: one or two plain sentences on what changed and why, using only facts in "
    "the changes. Never mention secrets, file paths or URLs. If the changes do not support a clear lesson, reply "
    "{\"headline\": \"\", \"explanation\": \"\"}."
)


def _clean_line(value: Any, limit: int) -> str:
    if not isinstance(value, str):
        return ""
    text = " ".join(value.split())
    if not text or len(text) > limit or "://" in text or "`" in text:
        return ""
    from agent.redact import redact_for_egress
    return text if redact_for_egress(text) == text else ""


def validate_lesson(parsed: Any) -> Optional[dict[str, str]]:
    """``{headline, explanation}`` when both are present, short, safe and at most two sentences."""
    if not isinstance(parsed, dict) or any(isinstance(parsed.get(k), str) and "\n\n" in parsed[k]
                                           for k in ("headline", "explanation")):
        return None
    headline = _clean_line(parsed.get("headline"), _HEADLINE_MAX_CHARS).rstrip(".")
    explanation = _clean_line(parsed.get("explanation"), _EXPLANATION_MAX_CHARS)
    if len(headline.split()) < 2 or not explanation or len(_SENTENCE_END_RE.findall(explanation)) > 2:
        return None
    return {"headline": headline, "explanation": explanation}


def generate_lesson(evidence: list[dict], agent: Any) -> Optional[dict[str, str]]:
    """One bounded fast-route call; None without evidence, without a fast route, or on any failure."""
    if not evidence:
        return None
    from agent.tool_activity import call_fast_json, fast_route_available, main_runtime_from_agent
    runtime = main_runtime_from_agent(agent)
    if not fast_route_available(runtime):
        return None
    parsed = call_fast_json(_LESSON_SYSTEM, json.dumps({"changes": evidence}, ensure_ascii=False), runtime)
    return validate_lesson(parsed)


# ── publication ──────────────────────────────────────────────────────────────────────────────


def build_review_record(text: str, actions: list[str], lesson: Optional[dict[str, str]]) -> dict[str, Any]:
    record: dict[str, Any] = {"review_id": uuid.uuid4().hex, "text": text, "receipt": list(actions)}
    if lesson:
        record.update(lesson)
    return record


def persist_review_record(agent: Any, record: dict[str, Any]) -> Optional[int]:
    """Store the record as a display-only row of the reviewed conversation (never sent to a model)."""
    db = getattr(agent, "_session_db", None)
    session_id = getattr(agent, "session_id", None)
    if db is None or not session_id:
        return None
    try:
        return db.append_display_row(session_id, role="assistant", content=record["text"],
                                     display_kind=REVIEW_DISPLAY_KIND, display_metadata=record)
    except Exception as exc:
        logger.warning("Could not store the self-improvement review record: %s", exc, exc_info=True)
        return None


def prepare_review_summary(agent: Any, text: str, actions: list[str], review_messages: list[dict],
                           prior_snapshot: list[dict]) -> ReviewSummary:
    """Lesson (when the evidence supports one) + stored record, ready to hand to clients."""
    try:
        lesson = generate_lesson(collect_applied_evidence(review_messages, prior_snapshot), agent)
    except Exception as exc:  # the lesson is decoration; the receipt must still go out
        logger.debug("review lesson failed: %s", exc, exc_info=True)
        lesson = None
    record = build_review_record(text, actions, lesson)
    persist_review_record(agent, record)
    return ReviewSummary(text, record)


__all__ = [
    "REVIEW_DISPLAY_KIND", "ReviewSummary", "build_review_record", "collect_applied_evidence", "generate_lesson",
    "persist_review_record", "prepare_review_summary", "review_summary_payload", "validate_lesson",
]
