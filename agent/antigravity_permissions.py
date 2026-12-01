"""ACP ``session/request_permission`` → the owning session's existing thread approval.

The request is raised on the owning session's approval queue with the worker's ``subagent_id`` and
``goal`` and ``choices: ["once", "deny"]``. Only a one-time allow or reject is ever selected: a
"session" or "always" answer applies to this one request and nothing is persisted, and Hermes's own
session approval memory is never consulted. With no client that can answer, D9 applies:
``delegation.subagent_approval: auto`` + ``subagent_auto_approve: true`` → once, otherwise deny.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from typing import Optional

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

    def ask(self, params: dict) -> str:
        from tools import approval
        from tools.delegate_tool_config import subagent_approval_mode
        notify_cb = approval._gateway_notify_cb(self.session_key) if self.session_key else None
        if subagent_approval_mode() == "auto" or notify_cb is None:
            return self._no_client_answer()
        raw_tool = params.get("toolCall")
        tool: dict = raw_tool if isinstance(raw_tool, dict) else {}
        title = str(tool.get("title") or "tool call")
        kind = str(tool.get("kind") or "tool")
        request_id = uuid.uuid4().hex
        self.open_ids[id(params)] = request_id
        data = {
            "request_id": request_id, "command": title,
            "description": f"Antigravity worker requests permission ({kind}): {title}",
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
