"""What a run captures when it is filed: where it came from and the recent conversation.

The snapshot is taken at trigger time and written to ``<run dir>/context.md``; the bead and
the worker's prompt both point at it. Reading the session store is best effort: a run started
with no chat (``selfbuild.start`` without a session) simply has no context.
"""

from __future__ import annotations

import logging
from typing import Any, Optional

logger = logging.getLogger(__name__)

_TOOL_CHARS = 600
_TEXT_CHARS = 3000
BEAD_CONTEXT_CHARS = 8000


def _text(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for part in content:
            if isinstance(part, dict) and part.get("type") == "text":
                parts.append(str(part.get("text") or ""))
            elif isinstance(part, dict):
                parts.append(f"[{part.get('type') or 'attachment'}]")
        return "\n".join(parts)
    return "" if content is None else str(content)


def _clip(text: str, limit: int) -> str:
    text = text.strip()
    return text if len(text) <= limit else text[:limit].rstrip() + f"\n… [{len(text) - limit} more characters trimmed]"


def _render(message: dict) -> Optional[str]:
    role = message.get("role")
    if role == "system":
        return None
    body = _text(message.get("content"))
    if role == "tool":
        name = message.get("name") or message.get("tool_name") or "tool"
        return f"### tool result ({name})\n{_clip(body, _TOOL_CHARS)}"
    calls = message.get("tool_calls") or []
    names = [str((call.get("function") or {}).get("name") or "tool") for call in calls
             if isinstance(call, dict)]
    if names:
        body = (body + "\n" if body.strip() else "") + "[called: " + ", ".join(names) + "]"
    if not body.strip():
        return None
    return f"### {role or 'message'}\n{_clip(body, _TEXT_CHARS)}"


def last_turns(messages: list, turns: int) -> list:
    """The tail of *messages* that holds the last *turns* user messages and what followed them."""
    seen = 0
    for index in range(len(messages) - 1, -1, -1):
        if isinstance(messages[index], dict) and messages[index].get("role") == "user":
            seen += 1
            if seen >= turns:
                return messages[index:]
    return messages


def render_conversation(messages: list, *, turns: int, max_chars: int) -> str:
    blocks = [block for block in (_render(m) for m in last_turns(messages, turns) if isinstance(m, dict))
              if block]
    kept: list = []
    used = 0
    for block in reversed(blocks):  # newest first: the oldest turns are the ones dropped
        if used + len(block) + 2 > max_chars and kept:
            kept.append("… [earlier turns trimmed]")
            break
        kept.append(block if len(block) <= max_chars else block[:max_chars])
        used += len(block) + 2
    return "\n\n".join(reversed(kept))


def read_origin(db: Any, session_id: Optional[str]) -> dict:
    """``origin`` of the run object, plus private ``_model``; all ``None`` without a session."""
    origin = {"session_id": session_id, "session_title": None, "platform": None,
              "project_name": None, "_model": None}
    if db is None or not session_id:
        return origin
    try:
        session = db.get_session(session_id) or {}
        origin["session_title"] = session.get("title") or None
        origin["platform"] = session.get("source") or session.get("platform") or None
        origin["_model"] = session.get("model") or None
        scope = db.resolve_session_scope(session_id) or {}
        origin["project_name"] = scope.get("project_name") or None
    except Exception:
        logger.info("selfbuild: session %s could not be read for its origin", session_id, exc_info=True)
    return origin


def snapshot(db: Any, origin: dict, *, request: str, turns: int, max_chars: int,
             client: Optional[dict] = None) -> str:
    """The context document of a run (Markdown)."""
    session_id = origin.get("session_id")
    conversation = ""
    if db is not None and session_id:
        try:
            messages = db.get_messages_as_conversation(session_id, include_ancestors=True)
            conversation = render_conversation(messages, turns=turns, max_chars=max_chars)
        except Exception:
            logger.info("selfbuild: transcript of %s could not be read", session_id, exc_info=True)
    lines = ["# Self-build context", "", "## Request", "", request.strip() or "(empty)", "",
             "## Where it was asked", ""]
    for label, key in (("Chat", "session_title"), ("Session id", "session_id"),
                       ("Surface", "platform"), ("Project", "project_name"), ("Model", "_model")):
        if origin.get(key):
            lines.append(f"- {label}: {origin[key]}")
    for key, value in sorted((client or {}).items()):
        lines.append(f"- Client {key}: {value}")
    if lines[-1] == "":
        lines.append("- Started without a chat.")
    lines += ["", "## Recent conversation (oldest first)", "",
              conversation or "(no conversation was available)", ""]
    return "\n".join(lines)


def bead_body(*, request: str, run_id: str, origin: dict, context: str) -> str:
    title = origin.get("session_title") or "untitled chat"
    source = (f'from chat "{title}" ({origin["session_id"]})' if origin.get("session_id")
              else "without a chat")
    clipped = context if len(context) <= BEAD_CONTEXT_CHARS else (
        context[:BEAD_CONTEXT_CHARS].rstrip() + "\n… [context trimmed; the run keeps the full copy]")
    return f"{request.strip()}\n\nFiled by self-build run {run_id} {source}.\n\n{clipped}\n"
