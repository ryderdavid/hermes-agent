"""ACP ``session/request_permission`` → the owning session's existing thread approval, or, for a chat on
route A (:class:`ChatPermissionRouter`, openspec gemini-chat-routes GR6), the chat's own approval card (a call to
the chat's own ``hermes`` MCP server is answered once without one).

The request is raised on the owning session's approval queue with the worker's ``subagent_id`` and
``goal`` and ``choices: ["once", "deny"]``. Only a one-time allow or reject is ever selected: a
"session" or "always" answer applies to this one request and nothing is persisted, and Hermes's own
session approval memory is never consulted. With no client that can answer, D9 applies:
``delegation.subagent_approval: auto`` + ``subagent_auto_approve: true`` → once, otherwise deny.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from typing import Any, Optional

PATTERN_KEY = "antigravity_acp_permission"


@dataclass
class PermissionRouter:
    """Answers one worker's permission requests on its owning session (bound at construction)."""

    session_key: Optional[str]
    subagent_id: Optional[str]
    goal: str
    open_ids: dict[int, str] = field(default_factory=dict)

    def _no_client_answer(self) -> str:
        from tools.delegate_tool_config import _cfg, subagent_approval_mode
        from utils import is_truthy_value
        auto = subagent_approval_mode() == "auto" and is_truthy_value(_cfg().get("subagent_auto_approve", False))
        return "once" if auto else "deny"

    def _answer_without_card(self, notify_cb) -> Optional[str]:
        """The answer when no card is shown (None: ask on the card). Threads follow D9."""
        from tools.delegate_tool_config import subagent_approval_mode
        if subagent_approval_mode() == "auto" or notify_cb is None:
            return self._no_client_answer()
        return None

    def _description(self, kind: str, title: str) -> str:
        return f"Antigravity worker requests permission ({kind}): {title}"

    def ask(self, params: dict) -> str:
        from tools import approval
        notify_cb = approval._gateway_notify_cb(self.session_key) if self.session_key else None
        if (answer := self._answer_without_card(notify_cb)) is not None:
            return answer
        raw_tool = params.get("toolCall")
        tool: dict = raw_tool if isinstance(raw_tool, dict) else {}
        title = str(tool.get("title") or "tool call")
        kind = str(tool.get("kind") or "tool")
        request_id = uuid.uuid4().hex
        self.open_ids[id(params)] = request_id
        data = {
            "request_id": request_id, "command": title,
            "description": self._description(kind, title),
            "pattern_key": PATTERN_KEY, "pattern_keys": [], "choices": ["once", "deny"],
            "allow_session": False, "allow_permanent": False,
            **({"subagent_id": self.subagent_id, "goal": self.goal} if self.subagent_id else {}),
        }
        from tools.approval_gateway_wait import _await_gateway_decision
        try:
            decision = _await_gateway_decision(self.session_key or "", notify_cb, data, surface="gateway")
        finally:
            self.open_ids.pop(id(params), None)
        if not decision.get("resolved") or decision.get("cancelled"):
            return "deny"
        return "once" if decision.get("choice") in ("once", "session", "always") else "deny"

    def withdraw(self, params: dict) -> None:
        """Cancel the open approval for ``params`` (sends ``request.cancel`` to the client)."""
        request_id = self.open_ids.pop(id(params), None)
        if request_id and self.session_key:
            from tools import approval
            approval.withdraw_gateway_approval(self.session_key, request_id, "worker cancelled")


@dataclass
class ChatPermissionRouter(PermissionRouter):
    """A route-A chat's permission requests (GR6): the chat's own approval card (no thread attribution), choices
    once or deny, nothing persisted. With no card shown, the chat's own approval setting decides: where the chat
    would let a dangerous command through without asking (``/yolo``, ``approvals.mode: off``) the request is
    answered once; where no one can answer, it is denied. Delegation's thread approval settings never apply.

    A call to one of the tools the chat's own bridge offers (``bridge``: the ``hermes`` server Hermes passed agy)
    is answered once without a card (owner decision 2026-12-07): Hermes' own approval layer still judges the tool
    inside the call, on this chat's card."""

    bridge: Any = None

    def ask(self, params: dict) -> str:
        if self._own_mcp_call(params):
            return "once"
        return super().ask(params)

    def _own_mcp_call(self, params: dict) -> bool:
        """agy 1.5.25 reports no MCP server in a permission request or tool_call, only the tool's agy name
        ``mcp_<server>_<tool>`` (its ``name`` field; the session fills it from agy's tool_call when the request
        has none) and ``kind: other``. So the name must be exactly the bridge's server plus a tool this bridge
        offers this chat: a server named ``hermes_x`` with a tool ``y`` passes only where ``x_y`` is such a tool,
        and a server of the owner's own agy settings named ``hermes`` cannot be told apart (residual risk)."""
        scope = getattr(self.bridge, "scope", None)
        raw_tool = params.get("toolCall") if isinstance(params, dict) else None
        if scope is None or scope.kind != "chat" or not isinstance(raw_tool, dict):
            return False
        if raw_tool.get("kind") not in (None, "other"):
            return False
        name, prefix = raw_tool.get("name"), f"mcp_{scope.server_name}_"
        return isinstance(name, str) and name.startswith(prefix) and name[len(prefix):] in scope.tools

    def _answer_without_card(self, notify_cb) -> Optional[str]:
        from tools.approval import is_approval_bypass_active_for_session
        if self.session_key and is_approval_bypass_active_for_session(self.session_key):
            return "once"
        return "deny" if notify_cb is None else None

    def _description(self, kind: str, title: str) -> str:
        return f"Antigravity asks permission ({kind}): {title}"
