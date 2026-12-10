"""``assist.capture`` (what in a chat is worth keeping) and ``assist.capture.save`` (the only code that
writes captured notes into the wiki).

Saving follows the wiki's own inbox convention so its ingest skill promotes the notes: one new file per
item at ``<wiki>/<inbox>/<YYYY-MM-DD>-<slug>.md`` (inbox ``_raw`` by default) with the raw-note
frontmatter, the source chat recorded in it. A save only ever creates a file: the name is made unique
and the file is opened for exclusive creation, so nothing is overwritten. Text the repository's secret
redaction would change is refused, at capture and again at save.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
from datetime import date
from pathlib import Path
from typing import Any, Callable, Mapping, Optional

from . import llm, transcript, wiki
from .models import WRITE_TASK

KINDS = ("fact", "decision", "howto", "reference", "idea")
MAX_ITEMS = 5
MAX_TAGS = 5
TITLE_CHARS = 120
BODY_CHARS = 6000
SUMMARY_CHARS = 200
CAPTURE_SOURCE = "hermes-assist"
_TAG = re.compile(r"[^a-z0-9/-]+")
_SLUG = re.compile(r"[^a-z0-9]+")

_SYSTEM = """You read the latest part of a chat between a user and an assistant and pick out what is worth keeping in the user's personal wiki after the chat is gone. Reply with one JSON object and nothing else:

{"items": [{"title": "specific, at most 12 words", "kind": "fact" | "decision" | "howto" | "reference" | "idea", "body_md": "self-contained Markdown, 2 to 12 lines, written so it makes sense without the chat", "tags": ["lowercase-hyphenated", "at most 5"], "confidence": 0.0-1.0}], "round_summary": "one sentence on what this part of the chat was about"}

Rules:
- At most 5 items. An empty list is the normal answer when nothing durable was learned.
- Keep: confirmed facts, decisions and their reasons, how-to steps that worked, references worth finding again, ideas the user wants to return to.
- Never keep: passwords, keys, tokens or other secrets; chit-chat; things true only for today; the assistant's guesses presented as facts.
- confidence is how sure the chat makes you that the item is correct and worth keeping."""


class CaptureError(ValueError):
    """An ``assist.capture.save`` that cannot run at all (no wiki, an inbox outside it)."""


def has_secret(text: str) -> bool:
    """Whether the repository's secret redaction would change *text* (forced on, whatever the config)."""
    from agent.redact import redact_sensitive_text
    return redact_sensitive_text(text, force=True) != text


def _tags(value: Any) -> list[str]:
    out: list[str] = []
    for tag in value if isinstance(value, list) else []:
        clean = _TAG.sub("-", str(tag or "").strip().lower()).strip("-/")[:40]
        if clean and clean not in out:
            out.append(clean)
    return out[:MAX_TAGS]


def clean_item(value: Any) -> Optional[dict[str, Any]]:
    """One capture item with every field in bounds, or None when it has no title or body, or holds a
    secret. The id is derived from the title and body, so the same item keeps its id."""
    if not isinstance(value, Mapping):
        return None
    title = transcript.clip(str(value.get("title") or ""), TITLE_CHARS)
    body = str(value.get("body_md") or "").strip()[:BODY_CHARS]
    if not title or not body or has_secret(f"{title}\n{body}"):
        return None
    try:
        confidence = min(1.0, max(0.0, float(value.get("confidence", 0.5))))
    except (TypeError, ValueError):
        confidence = 0.5
    kind = value.get("kind") if value.get("kind") in KINDS else "fact"
    digest = hashlib.sha256(f"{title}\n{body}".encode()).hexdigest()[:12]
    return {"id": str(value.get("id") or "").strip()[:64] or f"cap_{digest}", "title": title, "kind": kind,
            "body_md": body, "tags": _tags(value.get("tags")), "confidence": round(confidence, 2)}


def clean_items(values: Any) -> list[dict[str, Any]]:
    items, seen = [], set()
    for value in values if isinstance(values, list) else []:
        item = clean_item(value)
        if item is not None and item["title"].lower() not in seen:
            seen.add(item["title"].lower())
            items.append(item)
    return items[:MAX_ITEMS]


def capture(turns: list[dict[str, Any]], *, title: str = "", route: Optional[Mapping[str, str]] = None,
            can_write: bool = True, deadline_s: float = llm.WRITE_DEADLINE_S,
            call: Optional[Callable[..., Any]] = None) -> dict[str, Any]:
    """``{items, round_summary}`` for *turns* (already cut to the rows since the last capture). No model
    reply, a malformed one or nothing to read gives the empty answer."""
    empty = {"items": [], "round_summary": ""}
    if not turns or not can_write:
        return empty
    user = (f"Chat title: {transcript.clip(title, 120) or '(untitled)'}\n\nChat:\n"
            f"{transcript.render(turns, max_chars=16000, per_turn=3000)}")
    reply = llm.json_object(llm.ask(WRITE_TASK, route, _SYSTEM, user, deadline_s=deadline_s, max_tokens=1800, call=call))
    if not reply:
        return empty
    summary = transcript.clip(str(reply.get("round_summary") or ""), SUMMARY_CHARS)
    return {"items": clean_items(reply.get("items")), "round_summary": "" if has_secret(summary) else summary}


def _quoted(text: str) -> str:
    """A YAML double-quoted scalar (JSON string syntax is valid YAML)."""
    return json.dumps(" ".join(str(text).split()), ensure_ascii=False)


def _slug(title: str) -> str:
    return _SLUG.sub("-", title.lower()).strip("-")[:60].strip("-") or "note"


def note_text(item: Mapping[str, Any], *, session_id: str, session_title: str, today: date) -> str:
    """The inbox file for one item: raw-note frontmatter, then the item as a ``##`` finding block."""
    stamp = today.isoformat()
    summary = transcript.clip(str(item["body_md"]), SUMMARY_CHARS)
    confidence = float(item.get("confidence", 0.5))
    tags = list(item.get("tags") or []) or ["uncategorized"]
    source = f"{session_title.strip() or 'Hermes chat'} ({stamp})"
    lines = [
        "---", f"title: {_quoted(item['title'])}", "category: skills", "tags:",
        *[f"  - {tag}" for tag in tags],
        f"summary: {_quoted(summary)}", "tier: supporting", "related: []", "extends: null",
        "contradicts: null", "superseded_by: null", f"capture_source: {CAPTURE_SOURCE}",
        f"capture_kind: {item['kind']}", f"source_session_id: {_quoted(session_id)}",
        f"source_session_title: {_quoted(session_title)}", "project: null",
        f"base_confidence: {confidence:.2f}", "lifecycle: draft", f"lifecycle_changed: {stamp}",
        "provenance:", f"  extracted: {confidence:.2f}", f"  inferred: {1 - confidence:.2f}",
        "sources:", f"  - {_quoted(source)}", "---", "",
        f"## {item['title']}", "", str(item["body_md"]).strip(), "",
    ]
    return "\n".join(lines)


def _create(folder: Path, stem: str, text: str) -> Path:
    """Write *text* to a NEW file ``<stem>.md`` (``<stem>-2.md`` … when taken) and return its path."""
    for number in range(1, 1000):
        path = folder / (f"{stem}.md" if number == 1 else f"{stem}-{number}.md")
        try:
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o644)
        except FileExistsError:
            continue
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(text)
        return path
    raise CaptureError("could not find a free file name in the wiki inbox")


def save(root: Optional[Path], inbox: str, items: Any, *, session_id: str, session_title: str = "",
         today: Optional[date] = None) -> dict[str, Any]:
    """Write each item as a new inbox note. ``{saved: [{path, title}], refused: [{title, reason}]}``;
    ``path`` is relative to the wiki root. An item with a secret, or without a title or body, is refused
    and the others are still saved."""
    if root is None:
        raise CaptureError("no wiki is configured (assist.capture.wiki_path)")
    folder = root / inbox
    if folder.is_symlink() or not wiki.inside(root, folder):
        raise CaptureError("the wiki inbox must be a folder inside the wiki")
    if not isinstance(items, list) or not items:
        raise CaptureError("items must be a non-empty list")
    folder.mkdir(exist_ok=True)
    today = today or date.today()
    saved, refused = [], []
    for raw in items[:MAX_ITEMS * 4]:
        item = clean_item(raw)
        if item is None:
            title = transcript.clip(str(raw.get("title") or ""), TITLE_CHARS) if isinstance(raw, Mapping) else ""
            body = str(raw.get("body_md") or "") if isinstance(raw, Mapping) else ""
            reason = "secret" if title and body.strip() and has_secret(f"{title}\n{body}") else "incomplete"
            refused.append({"title": "" if reason == "secret" and has_secret(title) else title, "reason": reason})
            continue
        if has_secret(session_title):
            session_title = ""
        path = _create(folder, f"{today.isoformat()}-{_slug(item['title'])}",
                       note_text(item, session_id=session_id, session_title=session_title, today=today))
        saved.append({"path": path.relative_to(root).as_posix(), "title": item["title"]})
    return {"saved": saved, "refused": refused}
