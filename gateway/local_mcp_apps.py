"""MCP App surfaces (rung 2) for a session the session authority owns: a Desktop chat.

``tui_gateway/methods_mcp_apps.py`` stores an ``mcp_app`` surface for the session whose turn called the tool
and answers ``ui.mcp.*`` for the session a request names, both through tui_gateway's own session records.
A Desktop chat on the canonical wire has no such record: its turn runs on the authority (``gateway.run``
platform ``local``) and its viewers attach to the authority's event stream. This module gives those helpers
the same record shape for an authority session, so the rules stay in one place:

* ``session_key``: the physical stored session, where the turn writes and the surface store keys;
* ``profile_home``: the owning profile's home under multiplex, else ``None`` (the launch profile's database);
* ``transport``: the session's viewer fanout, so a viewer that hosts views is found as on tui_gateway;
* ``agent``: the turn's agent (the local-model check), on the turn path only;
* ``surface_publish``: ``(event, payload)`` onto the session's event stream, in place of tui_gateway's emit;
* ``approval_key``: the chat's route, the key its own turns keep approvals under, so a view's call and the
  chat's turns share one "allow for this session";
* ``post_message`` and ``ask_owner`` (``ui.mcp.*`` from an attached viewer only): a view's ``ui/message`` as a
  hidden turn of this chat, and a view's tool call asked on this chat's approval card.
"""
from __future__ import annotations

import asyncio
import logging
from pathlib import Path
import uuid

logger = logging.getLogger(__name__)

# How long a view's ``ui/message`` waits for the chat's admission (a committed row, not the turn).
_SUBMIT_TIMEOUT_S = 30


def _viewer_actor(authority, live, transport):
    """The attached viewer whose connection is *transport*, or ``None``."""
    events = getattr(authority, "events", {})
    return next((actor for actor in list(live.subscribers.values())
                 if events.get(getattr(actor, "transport_id", None)) is transport), None)


def _post_message(authority, session_id: str, transport, block: str) -> bool:
    """Admit an accepted ``ui/message`` block as a hidden turn of the chat, as the viewer that forwarded it
    (design M4). True once the chat's queue holds it.

    The authority expands ``@file:`` / ``@url:`` references in admitted text, where tui_gateway's
    ``GatewayText`` keeps a surface's text literal. Every ``@`` in the block is written as the JSON escape
    ``\\u0040``: the view's text is a JSON string in the block, so it reads the same and no reference can
    match."""
    from gateway.session_contract import SessionRef, Submission
    live = getattr(authority, "sessions", {}).get(session_id)
    actor = _viewer_actor(authority, live, transport) if live is not None else None
    loop = getattr(getattr(authority, "runner", None), "_gateway_loop", None)
    if actor is None or loop is None or loop.is_closed():
        return False
    request = Submission(f"mcp-app-message:{uuid.uuid4().hex}", SessionRef(authority.profile_id, session_id),
                         {"text": block.replace("@", "\\u0040"), "display_kind": "hidden"}, "queue")

    async def submit():
        from gateway.session_authorities import async_owner_scope
        async with async_owner_scope(authority):
            return await authority.submit(actor, request)

    try:
        receipt = asyncio.run_coroutine_threadsafe(submit(), loop).result(timeout=_SUBMIT_TIMEOUT_S)
    except Exception:  # a refused admission, a stalled owner: the view is told it was not delivered
        logger.warning("mcp_app ui/message not admitted session_id=%s", session_id, exc_info=True)
        return False
    return getattr(receipt, "status", None) in ("queued", "started")


def _ask_owner(stream, session_id: str, approval_key: str, message: str, description: str, *,
               remember_key: str | None) -> bool:
    """Ask the chat's viewers on the approval card Hermes.app shows for this chat (the ``approval`` server
    request) whether a view's tool call may run; True only for an approval. Without *remember_key* (a
    destructive tool) only once/deny is offered and a broader answer covers this call alone; with it a
    session/always answer is kept under the chat's approval key. No answer, a timeout or no viewer is a deny."""
    from gateway.session_server_requests import ask_viewer_result
    from tools.approval_context import _fire_approval_hook, _get_approval_timeout
    from tools.approval_prompt import _remembered_consent
    scoped = remember_key is not None
    params = {"command": message, "description": description, "request_id": uuid.uuid4().hex,
              "choices": ["once", "session", "always", "deny"] if scoped else ["once", "deny"],
              "allow_permanent": scoped, "allow_session": scoped}
    hook = dict(command=message, description=description, pattern_key="mcp_elicitation",
                pattern_keys=["mcp_elicitation"], session_key=approval_key, surface="mcp-app")
    _fire_approval_hook("pre_approval_request", **hook)
    choice = "cancelled"
    try:
        result = ask_viewer_result(stream, session_id, "approval", params, timeout=_get_approval_timeout())
        if isinstance(result, dict):
            choice = str(result.get("choice") or "deny")
    finally:
        _fire_approval_hook("post_approval_response", **hook, choice=choice)
    return _remembered_consent(approval_key, choice, remember_key, "decline") == "accept"


def _record(authority, session_id: str, physical: str, agent=None, transport=None) -> dict | None:
    live = getattr(authority, "sessions", {}).get(session_id)
    if live is None or not physical:
        return None
    runner = getattr(authority, "runner", None)
    home = Path(str(getattr(authority, "profile_id", "") or ""))
    multiplexed = getattr(getattr(runner, "config", None), "multiplex_profiles", False) and home.is_absolute()
    stream = live.event_stream

    def publish(event: str, payload: dict) -> bool:
        return bool(stream.publish(session_id, payload, event_type=event))

    approval_key = str(getattr(live, "route", "") or physical)
    record = {"session_key": physical, "profile_home": str(home) if multiplexed else None, "agent": agent,
              "transport": stream.fanout, "surface_publish": publish, "authority_session": True,
              "approval_key": approval_key}
    if transport is not None:
        record["post_message"] = lambda block: _post_message(authority, session_id, transport, block)
        record["ask_owner"] = lambda message, description, *, remember_key: _ask_owner(
            stream, session_id, approval_key, message, description, remember_key=remember_key)
    return record


def turn_session() -> tuple[str, dict] | None:
    """``(canonical session id, record)`` for the local-viewer turn running on this thread, else ``None``."""
    from gateway import local_desktop_ui
    from gateway.session_context import get_session_env
    owner = local_desktop_ui.turn_owner()
    if owner is None:
        return None
    authority, session_id, agent = owner
    record = _record(authority, session_id, get_session_env("HERMES_SESSION_ID", ""), agent)
    return (session_id, record) if record is not None else None


def _physical(authority, session_id: str) -> str:
    """The physical transcript of logical *session_id*: a local receipt's entry, else the compression tip."""
    from hermes_state_local import local_receipt
    try:
        entry = local_receipt(authority.db, session_id).get("entry")
        if isinstance(entry, dict) and isinstance(entry.get("session_id"), str) and entry["session_id"]:
            return entry["session_id"]
    except Exception:  # no receipt (not a local session) or unreadable: the tip
        pass
    from gateway.session_contract import SessionRef
    return authority.physical_target(SessionRef(authority.profile_id, session_id))


def viewer_session(session_id: str, transport) -> dict | None:
    """The record of authority session *session_id* for a ``ui.mcp.*`` request, only when *transport* is one of
    its attached viewers (a connection that never attached to the session reads none of its views)."""
    from gateway.run_api import _ACTIVE_RUNNER
    from gateway.session_authorities import all_authorities
    if _ACTIVE_RUNNER is None or not isinstance(session_id, str) or not session_id or transport is None:
        return None
    for authority in all_authorities(_ACTIVE_RUNNER):
        live = getattr(authority, "sessions", {}).get(session_id)
        if live is None:
            continue
        if not live.event_stream.fanout.contains(transport):
            return None
        return _record(authority, session_id, _physical(authority, session_id), transport=transport)
    return None
