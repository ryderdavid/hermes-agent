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
* ``surface_publish``: ``(event, payload)`` onto the session's event stream, in place of tui_gateway's emit.
"""
from __future__ import annotations

from pathlib import Path


def _record(authority, session_id: str, physical: str, agent=None) -> dict | None:
    live = getattr(authority, "sessions", {}).get(session_id)
    if live is None or not physical:
        return None
    runner = getattr(authority, "runner", None)
    home = Path(str(getattr(authority, "profile_id", "") or ""))
    multiplexed = getattr(getattr(runner, "config", None), "multiplex_profiles", False) and home.is_absolute()
    stream = live.event_stream

    def publish(event: str, payload: dict) -> bool:
        return bool(stream.publish(session_id, payload, event_type=event))

    return {"session_key": physical, "profile_home": str(home) if multiplexed else None, "agent": agent,
            "transport": stream.fanout, "surface_publish": publish, "authority_session": True}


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
        return _record(authority, session_id, _physical(authority, session_id))
    return None
