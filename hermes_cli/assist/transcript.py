"""A stored chat as plain text for the assist prompts: visible user and assistant words only."""

from __future__ import annotations

from typing import Any, Iterable, Optional


def message_text(content: Any) -> str:
    """Text of a message body (a string, or a parts list whose text parts are kept; images dropped)."""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "".join(part if isinstance(part, str) else str(part.get("text") or "")
                       for part in content if isinstance(part, (str, dict)))
    return ""


def _model_only(message: dict) -> bool:
    meta = message.get("display_metadata")
    return isinstance(meta, dict) and bool(meta.get("model_only"))


def visible_turns(messages: Optional[Iterable[Any]], *, after_row_id: Optional[int] = None) -> list[dict[str, Any]]:
    """``[{role, text, row_id}]`` for the user and assistant rows a person saw: no tool rows, no hidden or
    model-only rows, no empty bodies. ``after_row_id`` keeps only rows stored after that row."""
    turns = []
    for message in messages or []:
        if not isinstance(message, dict) or message.get("role") not in ("user", "assistant"):
            continue
        if message.get("display_kind") or _model_only(message):
            continue
        text = message_text(message.get("content")).strip()
        row_id = message.get("_row_id") if type(message.get("_row_id")) is int else None
        if not text or (after_row_id is not None and (row_id is None or row_id <= after_row_id)):
            continue
        turns.append({"role": message["role"], "text": text, "row_id": row_id})
    return turns


def clip(text: str, limit: int) -> str:
    text = " ".join(str(text or "").split()) if limit <= 200 else str(text or "").strip()
    return text if len(text) <= limit else text[: max(0, limit - 1)].rstrip() + "…"


def render(turns: list[dict[str, Any]], *, max_chars: int, per_turn: int = 1200) -> str:
    """The newest turns that fit *max_chars*, oldest first, as ``User:`` / ``Assistant:`` paragraphs."""
    lines: list[str] = []
    used = 0
    for turn in reversed(turns):
        line = f"{'User' if turn['role'] == 'user' else 'Assistant'}: {clip(turn['text'], per_turn)}"
        if lines and used + len(line) > max_chars:
            break
        lines.append(line)
        used += len(line) + 2
    return "\n\n".join(reversed(lines))


def last_exchanges(turns: list[dict[str, Any]], count: int = 2) -> list[dict[str, Any]]:
    """The last *count* exchanges: each a user row and what followed it up to the next user row."""
    starts = [index for index, turn in enumerate(turns) if turn["role"] == "user"]
    if not starts:
        return turns[-count * 2:]
    return turns[starts[-count] if len(starts) >= count else starts[0]:]


def user_turn_count(turns: list[dict[str, Any]]) -> int:
    return sum(turn["role"] == "user" for turn in turns)


def words(text: str, limit: int) -> str:
    """*text* cut to at most *limit* words."""
    parts = str(text or "").split()
    return " ".join(parts) if len(parts) <= limit else " ".join(parts[:limit]).rstrip(",;:") + "…"
