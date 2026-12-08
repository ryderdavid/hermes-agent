"""Projects ``agy acp`` ``session/update`` notifications into OpenAI-shaped messages and progress events.

``agent_message_chunk`` / ``agent_thought_chunk`` are deltas (text accumulates, thoughts are stashed
onto the next assistant entry); ``tool_call`` + its terminal ``tool_call_update`` become one assistant
tool_call plus one tool result with a deterministic id from the ACP ``toolCallId`` (named by agy's own ``name``
field when it gives one, a Hermes bridge tool by its Hermes name, else ``antigravity.<kind>``); ``plan`` becomes a
progress note only. agy 1.5.21 reports its plan as an ``update_steps`` tool call instead (``rawInput.steps``):
it stays a tool call and its steps also become the same progress note. Each item yields at most one assistant
and one tool entry, so roles alternate.
"""

from __future__ import annotations

import functools
import hashlib
import json
import time
from dataclasses import dataclass, field
from typing import Any, Callable, ClassVar, Optional

_TERMINAL_TOOL_STATUSES = frozenset({"completed", "failed"})


def tool_call_id(acp_tool_call_id: Any, title: str = "") -> str:
    raw = str(acp_tool_call_id or "") or hashlib.sha256(title.encode()).hexdigest()[:16]
    return f"agy_{raw}"


@functools.lru_cache(maxsize=1)
def _hermes_mcp_prefixes() -> tuple[str, ...]:
    """agy names an MCP tool ``mcp_<server>_<tool>``; the Hermes bridge's servers, longest first."""
    from agent.transports.surface_mcp_bridge import CHAT_SERVER_NAME, SERVER_NAME
    return tuple(sorted({f"mcp_{SERVER_NAME}_", f"mcp_{CHAT_SERVER_NAME}_"}, key=len, reverse=True))


def tool_name(kind: Any, name: Any = None) -> str:
    """A tool row's name: agy's own ``name`` (a non-standard ``tool_call`` field; agy 1.5.25 names an MCP call
    ``mcp_hermes_skills_list``), a Hermes bridge tool by its Hermes name (``skills_list``), else
    ``antigravity.<kind>`` when agy names none."""
    raw = str(name or "").strip()
    for prefix in _hermes_mcp_prefixes():
        if raw.startswith(prefix) and len(raw) > len(prefix):
            return raw[len(prefix):]
    return raw or f"antigravity.{kind or 'tool'}"


def _args_of(raw_input: Any) -> dict:
    return raw_input if isinstance(raw_input, dict) else ({"input": raw_input} if raw_input is not None else {})


def plan_steps(entries: Any, text_key: str) -> list[dict[str, str]]:
    """The worker's own plan as ``[{"status", "text"}]`` from ACP plan entries (``content``) or agy steps
    (``title``): status and text exactly as reported (a missing status reads ``pending``), nothing added."""
    rows = [e for e in entries if isinstance(e, dict)] if isinstance(entries, list) else []
    return [{"status": str(e.get("status") or "pending"), "text": str(e.get(text_key) or "")} for e in rows]


def steps_note(steps: list[dict[str, str]]) -> str:
    """``plan: [status] text; ...``: the one-line progress note for a plan (``plan_steps``)."""
    note = "; ".join(f"[{s['status']}] {s['text']}" for s in steps)
    return f"plan: {note}" if note else ""


def plan_note(entries: Any, text_key: str) -> str:
    return steps_note(plan_steps(entries, text_key))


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
    name: str = ""  # agy's own tool name, when it gives one


@dataclass
class ProjectorCallbacks:
    on_text_delta: Optional[Callable[[str], None]] = None
    on_thought_delta: Optional[Callable[[str], None]] = None
    on_tool_started: Optional[Callable[[str, str, dict, str], None]] = None  # (call_id, name, args, title)
    on_tool_completed: Optional[Callable[[str, str, dict, str, bool, float], None]] = None
    on_plan: Optional[Callable[[str], None]] = None  # the one-line note
    on_plan_steps: Optional[Callable[[list[dict[str, str]]], None]] = None  # the same plan, structured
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
    _last_plan: Optional[list[dict[str, str]]] = None

    def _fire(self, name: str, *args: Any) -> None:
        cb = getattr(self.callbacks, name)
        if cb is not None:
            try:
                cb(*args)
            except Exception:  # a display hook must never break the turn
                pass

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
        args = _args_of(update.get("rawInput"))
        tool = _Tool(str(update.get("title") or ""), str(update.get("kind") or "tool"), args, time.monotonic(),
                     name=tool_name(update.get("kind") or "tool", update.get("name")))
        self._tools[call_id] = tool
        self._fire("on_tool_started", call_id, tool.name, tool.args, tool.title)
        self._steps_note(args)
        if update.get("status") in _TERMINAL_TOOL_STATUSES:
            self._on_tool_update(update)

    def _on_tool_update(self, update: dict) -> None:
        call_id = tool_call_id(update.get("toolCallId"), str(update.get("title") or ""))
        tool = self._tools.get(call_id)
        if tool is None:  # an update for a call we never saw start: project it on its own
            tool = _Tool(str(update.get("title") or ""), str(update.get("kind") or "tool"), {}, time.monotonic(),
                         name=tool_name(update.get("kind") or "tool", update.get("name")))
            self._tools[call_id] = tool
        if update.get("rawInput") is not None and update.get("sessionUpdate") == "tool_call_update":
            tool.args = _args_of(update.get("rawInput"))  # input that arrives after the call started
            self._steps_note(tool.args)
        content = _text_of(update.get("content"))
        if content:
            tool.content = content
        status = update.get("status")
        if status not in _TERMINAL_TOOL_STATUSES:
            return
        self._tools.pop(call_id, None)
        is_error = status == "failed"
        result = tool.content or f"status={status}"
        self._fire("on_tool_completed", call_id, tool.name, tool.args, result, is_error,
                   time.monotonic() - tool.started)
        assistant = self._assistant(self._take_text() or None)
        assistant["tool_calls"] = [{"id": call_id, "type": "function", "function": {
            "name": tool.name,
            "arguments": json.dumps({"title": tool.title, **tool.args}, ensure_ascii=False, sort_keys=True)}}]
        self.messages += [assistant, {"role": "tool", "tool_call_id": call_id,
                                      "content": ("[error] " if is_error else "") + result[:4000]}]
        self.tool_iterations += 1

    def _on_plan(self, update: dict) -> None:
        self._publish_plan(plan_steps(update.get("entries"), "content"))

    def _steps_note(self, args: dict) -> None:
        self._publish_plan(plan_steps(args.get("steps"), "title"))

    def _publish_plan(self, steps: list[dict[str, str]]) -> None:
        # A call's input repeated on its terminal update is the same plan, not a new one.
        if not steps or steps == self._last_plan:
            return
        self._last_plan = steps
        self._fire("on_plan", steps_note(steps))
        self._fire("on_plan_steps", [dict(s) for s in steps])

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
