"""Projects ``agy acp`` ``session/update`` notifications into OpenAI-shaped messages and progress events.

``agent_message_chunk`` / ``agent_thought_chunk`` are deltas (text accumulates, thoughts are stashed
onto the next assistant entry); ``tool_call`` + its terminal ``tool_call_update`` become one assistant
tool_call plus one tool result with a deterministic id from the ACP ``toolCallId``; ``plan`` becomes a
progress note only. Each item yields at most one assistant and one tool entry, so roles alternate.
"""

from __future__ import annotations

import hashlib
import json
import logging
import time
from dataclasses import dataclass, field
from typing import Any, Callable, ClassVar, Optional

logger = logging.getLogger(__name__)

_TERMINAL_TOOL_STATUSES = frozenset({"completed", "failed"})


def tool_call_id(acp_tool_call_id: Any, title: str = "") -> str:
    raw = str(acp_tool_call_id or "") or hashlib.sha256(title.encode()).hexdigest()[:16]
    return f"agy_{raw}"


def tool_name(kind: Any) -> str:
    return f"antigravity.{kind or 'tool'}"


def _text_of(content: Any) -> str:
    """Text of an ACP content block (or a list of tool-call content entries)."""
    if isinstance(content, dict):
        if content.get("type") == "text":
            return str(content.get("text") or "")
        if content.get("type") == "content":
            return _text_of(content.get("content"))
        if content.get("type") == "diff":
            return f"[diff] {content.get('path') or ''}"
        return ""
    if isinstance(content, list):
        return "\n".join(t for t in (_text_of(c) for c in content) if t)
    return ""


@dataclass
class _Tool:
    title: str
    kind: str
    args: dict
    started: float
    content: str = ""


@dataclass
class ProjectorCallbacks:
    on_text_delta: Optional[Callable[[str], None]] = None
    on_thought_delta: Optional[Callable[[str], None]] = None
    on_tool_started: Optional[Callable[[str, str, dict, str], None]] = None  # (call_id, name, args, title)
    on_tool_completed: Optional[Callable[[str, str, dict, str, bool, float], None]] = None
    on_plan: Optional[Callable[[str], None]] = None
    on_activity: Optional[Callable[[str], None]] = None


@dataclass
class AntigravityACPProjector:
    callbacks: ProjectorCallbacks = field(default_factory=ProjectorCallbacks)
    messages: list[dict] = field(default_factory=list)
    tool_iterations: int = 0
    _text: list[str] = field(default_factory=list)
    _thoughts: list[str] = field(default_factory=list)
    _tools: dict[str, _Tool] = field(default_factory=dict)
    _final_text: Optional[str] = None

    def _fire(self, name: str, *args: Any) -> None:
        cb = getattr(self.callbacks, name)
        if cb is not None:
            try:
                cb(*args)
            except Exception:  # a display hook must never break the turn
                logger.debug("antigravity: display callback %s failed", name, exc_info=True)

    def feed(self, update: dict) -> None:
        kind = update.get("sessionUpdate")
        handler = self._HANDLERS.get(str(kind or ""))
        if handler is not None:
            self._fire("on_activity", f"antigravity: {kind}")
            handler(self, update)

    def _on_message(self, update: dict) -> None:
        text = _text_of(update.get("content"))
        if text:
            self._text.append(text)
            self._fire("on_text_delta", text)

    def _on_thought(self, update: dict) -> None:
        text = _text_of(update.get("content"))
        if text:
            self._thoughts.append(text)
            self._fire("on_thought_delta", text)

    def _on_tool_call(self, update: dict) -> None:
        call_id = tool_call_id(update.get("toolCallId"), str(update.get("title") or ""))
        raw_input = update.get("rawInput")
        args = raw_input if isinstance(raw_input, dict) else ({"input": raw_input} if raw_input is not None else {})
        tool = _Tool(str(update.get("title") or ""), str(update.get("kind") or "tool"), args, time.monotonic())
        self._tools[call_id] = tool
        self._fire("on_tool_started", call_id, tool_name(tool.kind), tool.args, tool.title)
        if update.get("status") in _TERMINAL_TOOL_STATUSES:
            self._on_tool_update(update)

    def _on_tool_update(self, update: dict) -> None:
        call_id = tool_call_id(update.get("toolCallId"), str(update.get("title") or ""))
        tool = self._tools.get(call_id)
        if tool is None:  # an update for a call we never saw start: project it on its own
            tool = _Tool(str(update.get("title") or ""), str(update.get("kind") or "tool"), {}, time.monotonic())
            self._tools[call_id] = tool
        content = _text_of(update.get("content"))
        if content:
            tool.content = content
        status = update.get("status")
        if status not in _TERMINAL_TOOL_STATUSES:
            return
        self._tools.pop(call_id, None)
        is_error = status == "failed"
        result = tool.content or f"status={status}"
        self._fire("on_tool_completed", call_id, tool_name(tool.kind), tool.args, result, is_error,
                   time.monotonic() - tool.started)
        assistant = self._assistant(self._take_text() or None)
        assistant["tool_calls"] = [{"id": call_id, "type": "function", "function": {
            "name": tool_name(tool.kind),
            "arguments": json.dumps({"title": tool.title, **tool.args}, ensure_ascii=False, sort_keys=True)}}]
        self.messages += [assistant, {"role": "tool", "tool_call_id": call_id,
                                      "content": ("[error] " if is_error else "") + result[:4000]}]
        self.tool_iterations += 1

    def _on_plan(self, update: dict) -> None:
        entries = [e for e in update.get("entries") or [] if isinstance(e, dict)]
        note = "; ".join(f"[{e.get('status') or 'pending'}] {e.get('content') or ''}" for e in entries)
        if note:
            self._fire("on_plan", f"plan: {note}")

    _HANDLERS: ClassVar[dict[str, Callable[[AntigravityACPProjector, dict], None]]] = {
        "agent_message_chunk": _on_message,
        "agent_thought_chunk": _on_thought,
        "tool_call": _on_tool_call,
        "tool_call_update": _on_tool_update,
        "plan": _on_plan,
    }

    def _take_text(self) -> str:
        text, self._text = "".join(self._text), []
        return text

    def _assistant(self, content: Optional[str]) -> dict:
        msg: dict[str, Any] = {"role": "assistant", "content": content}
        if self._thoughts:
            msg["reasoning"] = "".join(self._thoughts)
            self._thoughts = []
        return msg

    def finish(self) -> Optional[str]:
        """Flush the trailing agent message (the turn's final text) and return it."""
        text = self._take_text()
        if text or self._thoughts:
            self.messages.append(self._assistant(text or None))
        self._final_text = text or None
        return self._final_text
