"""Session project scope RPC contracts (``tui_gateway/methods_scope.py``)."""

from __future__ import annotations

from pydantic import Field

from .base import JsonValue, Params, Result
from .common import ProfileParams, SessionScopeInfo
from .registry import method


class ScopeGetParams(ProfileParams):
    session_id: str | None = None
    stored_session_id: str | None = None


class ScopeGetResult(Result):
    stored_session_id: str
    scope: SessionScopeInfo
    open_requests: list[dict[str, JsonValue]] = Field(default_factory=list)


method(
    "scope.get",
    params=ScopeGetParams,
    result=ScopeGetResult,
    doc="Read the canonical project scope, revision, and open consent requests for a session.",
)


class ScopeDecisionRespondParams(ProfileParams):
    request_id: str
    decision: str
    session_id: str | None = None
    stored_session_id: str | None = None
    revision: int | None = None
    chosen_project_id: str | None = None


class ScopeDecisionRespondResult(Result):
    request_id: str
    decision: str
    status: str
    stored_session_id: str | None = None
    revision: int | None = None
    replayed: bool = False
    grant_id: str | None = None
    scope: SessionScopeInfo | None = None
    transcript_event: dict[str, JsonValue] | None = None


method(
    "scope.decision.respond",
    params=ScopeDecisionRespondParams,
    result=ScopeDecisionRespondResult,
    doc="Submit an explicit authenticated owner decision for a pending scope request.",
)
