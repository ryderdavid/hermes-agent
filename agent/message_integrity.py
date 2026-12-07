"""Admitted human prompt and steer identity tracking and outbound payload verification.

Guarantees:
1. Every admitted human prompt and every mid-turn steer carries its own unique ``_admission_id``,
   separate from positional indices and immune to model-switch merges or steer re-anchoring.
2. Before upstream inference, the final outbound provider payload (``messages`` or ``input``)
   is checked so any newly admitted prompt or newly delivered steer appears in its intended
   tail user message with ordered text and supported nontext parts preserved.
3. Tool-only continuations, legitimate wrappers/metadata, attachment-only turns, and background
   events remain valid. Historical occurrences of identical text cannot satisfy a new admission.
4. Diagnostics record only IDs, kinds, counts, and match outcomes — never raw user content.
"""

from __future__ import annotations

import hashlib
import logging
import uuid
from typing import Any, Iterable, Optional

logger = logging.getLogger("agent.message_integrity")

ADMISSION_ID_KEY = "_admission_id"
ADMISSION_KIND_KEY = "_admission_kind"  # "prompt" | "steer"
ADMISSION_EXPECTED_PARTS_KEY = "_admission_expected_parts"
ABSORBED_ADMISSION_IDS_KEY = "_absorbed_admission_ids"

_NONTEXT_IMAGE_TYPES = frozenset({"image_url", "input_image", "image"})
_NONTEXT_FILE_TYPES = frozenset({"file", "input_file", "document", "input_audio", "audio"})


class AdmittedMessageIntegrityError(RuntimeError):
    """Raised before upstream inference when an admitted prompt or steer is missing or altered."""

    code = "admitted_message_integrity_error"

    def __init__(
        self,
        *,
        admission_id: str,
        kind: str,
        reason: str,
        expected_part_count: int = 0,
        actual_part_count: int = 0,
    ) -> None:
        self.admission_id = admission_id
        self.kind = kind
        self.reason = reason
        self.expected_part_count = expected_part_count
        self.actual_part_count = actual_part_count
        super().__init__(
            f"Outbound request failed human-input integrity check "
            f"(admission_id={admission_id}, kind={kind}, reason={reason})."
        )

    def to_details(self) -> dict[str, Any]:
        return {
            "code": self.code,
            "admission_id": self.admission_id,
            "kind": self.kind,
            "reason": self.reason,
            "expected_part_count": self.expected_part_count,
            "actual_part_count": self.actual_part_count,
        }


def _digest_str(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8", errors="surrogatepass")).hexdigest()[:16]


def normalize_expected_parts(content: Any) -> list[dict[str, str]]:
    """Extract ordered normalized text and supported nontext parts from admitted human content."""
    if content is None:
        return []
    if isinstance(content, str):
        return [{"type": "text", "text": content, "digest": _digest_str(content)}] if content else []
    if isinstance(content, list):
        parts: list[dict[str, str]] = []
        for item in content:
            if isinstance(item, str):
                if item:
                    parts.append({"type": "text", "text": item, "digest": _digest_str(item)})
                continue
            if not isinstance(item, dict):
                continue
            ptype = str(item.get("type") or "").strip().lower()
            if ptype in ("text", "input_text"):
                text = str(item.get("text") or "")
                if text:
                    parts.append({"type": "text", "text": text, "digest": _digest_str(text)})
            elif ptype in _NONTEXT_IMAGE_TYPES:
                parts.append({"type": "image", "digest": _image_part_digest(item)})
            elif ptype in _NONTEXT_FILE_TYPES:
                parts.append({"type": "file", "digest": _file_part_digest(item)})
        return parts
    return []


def _image_part_digest(part: dict[str, Any]) -> str:
    img = part.get("image_url")
    if isinstance(img, dict):
        raw = str(img.get("url") or "")
    elif isinstance(img, str):
        raw = img
    elif isinstance(part.get("source"), dict):
        src = part["source"]
        raw = str(src.get("data") or src.get("url") or src.get("file_id") or "")
    else:
        raw = str(part.get("url") or part.get("data") or "")
    return _digest_str(raw) if raw else "image"


def _file_part_digest(part: dict[str, Any]) -> str:
    src = part.get("source")
    if isinstance(src, dict):
        raw = str(src.get("data") or src.get("url") or src.get("file_id") or "")
    else:
        raw = str(part.get("file_id") or part.get("data") or part.get("url") or part.get("filename") or "")
    return _digest_str(raw) if raw else "file"


def stamp_admission(
    msg: dict[str, Any],
    content: Any,
    *,
    kind: str = "prompt",
    admission_id: Optional[str] = None,
) -> str:
    """Attach a stable admission identity and expected normalized parts to a user message dict."""
    aid = str(admission_id or msg.get(ADMISSION_ID_KEY) or f"adm_{uuid.uuid4().hex[:16]}")
    msg[ADMISSION_ID_KEY] = aid
    msg[ADMISSION_KIND_KEY] = kind
    msg[ADMISSION_EXPECTED_PARTS_KEY] = normalize_expected_parts(content)
    return aid


def message_matches_admission(msg: Any, admission_id: Optional[str]) -> bool:
    if not admission_id or not isinstance(msg, dict):
        return False
    if msg.get(ADMISSION_ID_KEY) == admission_id:
        return True
    absorbed = msg.get(ABSORBED_ADMISSION_IDS_KEY)
    return isinstance(absorbed, (list, tuple, set)) and admission_id in absorbed


def _extract_outbound_messages(api_kwargs: dict[str, Any]) -> list[dict[str, Any]]:
    raw = api_kwargs.get("messages")
    if not isinstance(raw, list):
        raw = api_kwargs.get("input")
    if not isinstance(raw, list):
        return []
    return [m for m in raw if isinstance(m, dict)]


def _outbound_user_parts(msg: dict[str, Any]) -> tuple[list[str], list[str]]:
    """Return ``(ordered_text_chunks, nontext_kinds)`` from an outbound user message."""
    content = msg.get("content")
    if isinstance(content, str):
        return ([content] if content else []), []
    if isinstance(content, list):
        texts: list[str] = []
        nontext: list[str] = []
        for item in content:
            if isinstance(item, str):
                if item:
                    texts.append(item)
                continue
            if not isinstance(item, dict):
                continue
            ptype = str(item.get("type") or "").strip().lower()
            if ptype in ("text", "input_text"):
                t = str(item.get("text") or "")
                if t:
                    texts.append(t)
            elif ptype in _NONTEXT_IMAGE_TYPES:
                nontext.append("image")
            elif ptype in _NONTEXT_FILE_TYPES:
                nontext.append("file")
        return texts, nontext
    return [], []


def _expected_matches_outbound_user(expected: list[dict[str, str]], outbound_msg: dict[str, Any]) -> tuple[bool, str]:
    """Verify ordered expected text and nontext parts exist inside *outbound_msg*."""
    if not expected:
        return True, "empty_expected"
    texts, nontext = _outbound_user_parts(outbound_msg)
    joined = "\n".join(texts)
    cursor = 0
    expected_nontext: list[str] = []
    for part in expected:
        ptype = part.get("type")
        if ptype == "text":
            needle = part.get("text") or ""
            if not needle:
                continue
            pos = joined.find(needle, cursor)
            if pos < 0:
                return False, "missing_or_reordered_text"
            cursor = pos + len(needle)
        elif ptype in ("image", "file"):
            expected_nontext.append(ptype)

    if expected_nontext:
        remaining = list(nontext)
        for kind in expected_nontext:
            if kind in remaining:
                remaining.remove(kind)
            else:
                return False, f"missing_{kind}_part"
    return True, "matched"


def _active_tail_admitted_rows(messages: Iterable[Any]) -> list[dict[str, Any]]:
    """Return newly admitted human user rows at the active tail (after the newest assistant message).

    A tool-only continuation (``assistant -> tool`` with no trailing user row) returns ``[]``.
    """
    seq = [m for m in messages if isinstance(m, dict)]
    if not seq:
        return []
    last_assistant = -1
    for i in range(len(seq) - 1, -1, -1):
        if seq[i].get("role") == "assistant":
            last_assistant = i
            break
    tail = seq[last_assistant + 1:]
    out: list[dict[str, Any]] = []
    for m in tail:
        if m.get("role") == "user" and m.get(ADMISSION_ID_KEY):
            expected = m.get(ADMISSION_EXPECTED_PARTS_KEY)
            if isinstance(expected, list) and expected:
                out.append(m)
    return out


def _outbound_tail_user_rows(outbound: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Return outbound user rows appearing after the newest assistant message.

    Historical user rows before the newest assistant turn are excluded so an earlier identical
    message can never falsely satisfy a newly admitted prompt or steer.
    """
    last_assistant = -1
    for i in range(len(outbound) - 1, -1, -1):
        role = str(outbound[i].get("role") or "").lower()
        otype = str(outbound[i].get("type") or "").lower()
        if role == "assistant" or otype in ("function_call", "reasoning"):
            last_assistant = i
            break
    tail = outbound[last_assistant + 1:]
    return [m for m in tail if str(m.get("role") or "").lower() == "user"]


def verify_outbound_admitted_messages(
    messages: Iterable[Any],
    api_kwargs: dict[str, Any],
) -> dict[str, Any]:
    """Verify every newly admitted tail prompt/steer is preserved in the final outbound request.

    Returns a redacted verification receipt (IDs, kinds, counts, match status — zero user text).
    Raises :class:`AdmittedMessageIntegrityError` on mismatch before upstream inference.
    """
    admitted = _active_tail_admitted_rows(messages)
    if not admitted:
        return {"checked": 0, "status": "continuation_or_no_new_admission", "admissions": []}

    outbound = _extract_outbound_messages(api_kwargs)
    tail_users = _outbound_tail_user_rows(outbound)
    receipts: list[dict[str, Any]] = []

    if not tail_users:
        first = admitted[0]
        aid = str(first.get(ADMISSION_ID_KEY))
        kind = str(first.get(ADMISSION_KIND_KEY) or "prompt")
        expected = first.get(ADMISSION_EXPECTED_PARTS_KEY) or []
        logger.error(
            "Outbound message integrity failure: admission_id=%s kind=%s reason=missing_tail_user_message expected_parts=%d",
            aid, kind, len(expected),
        )
        raise AdmittedMessageIntegrityError(
            admission_id=aid,
            kind=kind,
            reason="missing_tail_user_message",
            expected_part_count=len(expected),
            actual_part_count=0,
        )

    # Match each admitted tail row in order against tail outbound user messages (or merged tail user).
    search_start = 0
    for adm in admitted:
        aid = str(adm.get(ADMISSION_ID_KEY))
        kind = str(adm.get(ADMISSION_KIND_KEY) or "prompt")
        expected = adm.get(ADMISSION_EXPECTED_PARTS_KEY) or []
        matched = False
        last_reason = "missing_or_reordered_text"
        actual_count = 0
        for idx in range(search_start, len(tail_users)):
            ok, reason = _expected_matches_outbound_user(expected, tail_users[idx])
            texts, nontext = _outbound_user_parts(tail_users[idx])
            actual_count = len(texts) + len(nontext)
            if ok:
                matched = True
                search_start = idx  # allow merged single user row to carry multiple absorbed parts in order
                break
            last_reason = reason
        if not matched:
            logger.error(
                "Outbound message integrity failure: admission_id=%s kind=%s reason=%s expected_parts=%d actual_parts=%d",
                aid, kind, last_reason, len(expected), actual_count,
            )
            raise AdmittedMessageIntegrityError(
                admission_id=aid,
                kind=kind,
                reason=last_reason,
                expected_part_count=len(expected),
                actual_part_count=actual_count,
            )
        receipts.append({
            "admission_id": aid,
            "kind": kind,
            "expected_parts": len(expected),
            "status": "verified",
        })

    return {"checked": len(receipts), "status": "verified", "admissions": receipts}
