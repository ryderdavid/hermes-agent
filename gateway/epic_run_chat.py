"""The originating chat's ``/epic`` command and the delivery of epic-run messages (hermes-agent-dkt.26).

Board logic lives in ``hermes_cli/kanban_epic_run_chat.py``; this module only binds it to a chat.

* ``/epic`` runs through the slash registry (``hermes_cli/commands.py``) in every surface: a
  messaging chat's handler and a local session's ``slash.exec`` both reach
  ``GatewayRunner._handle_epic_command``. The chat is its stored session plus every segment it
  continues by compression, in this owner's profile home, the same identity the Threads list
  uses; a run started from another chat is invisible here. Pause, resume and answers are
  controls: a local session's owner may use them, a messaging chat only through an explicit admin.
* ``/epic start <epic> [repo]`` (hermes-agent-dkt.41) is a control too: it records this chat's
  proposal for the epic (``hermes_cli/kanban_epic_run_entry.py``) and replies with it in plain
  words. Nothing starts until the chat agent confirms the person's yes against its digest.
* :func:`deliver_run_messages` runs on the Kanban notifier's tick. For each serving profile it
  publishes every undelivered message of a run started from one of its live sessions as a keyed
  ``notification.show`` whose key and id are the message's stable ``message_id``. The attempt is
  recorded before the publish and the message is marked delivered only after a viewer took it, so
  a restart in between publishes the same key again, and the viewer replaces it in place
  instead of showing it twice.
"""

from __future__ import annotations

import logging
from contextlib import closing
from pathlib import Path
from typing import Any, Optional

logger = logging.getLogger(__name__)

_WRITE_VERBS = frozenset({"pause", "resume", "answer", "start"})


def _boards():
    from gateway.session_kanban_threads import _board_paths
    return _board_paths()


def _home(runner) -> str:
    from gateway.session_authorities import active_authority
    authority = active_authority(runner)
    if authority is not None:
        return str(Path(authority.profile_id).resolve())
    from hermes_constants import get_hermes_home
    return str(get_hermes_home().resolve())


def _lineage(runner, session_id: str) -> set[str]:
    """The chat's stored session and the segments it continues by compression."""
    ids = {session_id}
    try:
        from gateway.session_ancillary import _compression_lineage
        from gateway.session_authorities import active_authority
        authority = active_authority(runner)
        db = getattr(authority, "db", None)
        if db is not None:
            tip = db.get_compression_tip(session_id) or session_id
            ids |= set(_compression_lineage(db, tip)) | {tip}
    except Exception:
        logger.debug("epic command: compression lineage unavailable for %s", session_id, exc_info=True)
    return ids


def _reply_key(event) -> Optional[str]:
    message_id = getattr(event, "message_id", None)
    source = getattr(event, "source", None)
    if not message_id or source is None:
        return None
    platform = getattr(getattr(source, "platform", None), "value", "") or ""
    return f"{platform}:{getattr(source, 'chat_id', '')}:{message_id}"


def _may_control(runner, source) -> bool:
    from gateway.session_local import authorize_local_source
    if source is not None and authorize_local_source(runner, source) is True:
        return True
    return bool(runner._resume_caller_is_admin(source))


async def handle_epic_command(runner, event) -> str:
    import asyncio
    from hermes_cli import kanban_epic_run_chat as chat
    args = event.get_command_args() or ""
    verb = (args.split() or [""])[0].lower()
    if verb in _WRITE_VERBS and not _may_control(runner, event.source):
        return "Only this chat's owner or an admin can pause, resume or answer an epic run."
    entry = await runner.async_session_store.get_or_create_session(event.source)
    session_id = getattr(entry, "session_id", None)
    if not session_id:
        return "This chat has no stored session yet, so it has no epic run."

    if verb == "start":
        from agent.runtime_cwd import resolve_context_cwd
        from hermes_cli import kanban_epic_run_entry as entry
        rest = args.split(None, 1)[1] if len(args.split(None, 1)) > 1 else ""
        cwd = resolve_context_cwd()

        def propose() -> str:
            return entry.start_command(rest, origin={"session_id": session_id, "home": _home(runner)},
                                       cwd=str(cwd) if cwd else None, session_ids=_lineage(runner, session_id))
        return await asyncio.to_thread(propose)

    def run() -> str:
        return chat.run_command(args, session_ids=_lineage(runner, session_id), home=_home(runner),
                                boards=_boards(), reply_key=_reply_key(event))
    return await asyncio.to_thread(run)


# --------------------------------------------------------------------------
# Delivery
# --------------------------------------------------------------------------

def _live_session(authority, session_id: str, cache: dict) -> tuple[Optional[str], Any]:
    """``(live session id, live session)`` of the chat that started a run: the origin session itself,
    or the live segment that continues it by compression."""
    sessions = getattr(authority, "sessions", {}) or {}
    if session_id in sessions:
        return session_id, sessions[session_id]
    from gateway.session_ancillary import _compression_lineage
    for live_id, live in list(sessions.items()):
        if live_id not in cache:
            try:
                cache[live_id] = _compression_lineage(authority.db, live_id)
            except Exception:
                cache[live_id] = frozenset({live_id})
        if session_id in cache[live_id]:
            return live_id, live
    return None, None


def _publish(live, session_id: str, message: dict) -> bool:
    message_id = message["message_id"]
    return bool(live.event_stream.publish(session_id, {
        "text": message["body"], "level": "info", "kind": "sticky", "key": message_id, "id": message_id,
        "epic_run": {"run_id": message["run_id"], "kind": message["kind"]},
    }, event_type="notification.show"))


def deliver_run_messages(runner) -> int:
    """Publish every undelivered run message to its chat's live viewers; returns how many were delivered."""
    from gateway.session_authorities import owner_scope, serving_authorities
    delivered = 0
    for authority in serving_authorities(runner):
        try:
            with owner_scope(authority):
                delivered += _deliver_for(authority)
        except Exception:
            logger.warning("epic run messages: delivery for %s failed", authority.profile_id, exc_info=True)
    return delivered


def _deliver_for(authority) -> int:
    from hermes_cli import kanban_epic_run_chat as chat
    from hermes_cli.kanban_db_connect import connect
    home = str(Path(authority.profile_id).resolve())
    cache: dict = {}
    delivered = 0
    for _slug, path in _boards():
        try:
            with closing(connect(db_path=Path(path))) as conn:
                for message in chat.undelivered_messages(conn, home):
                    live_id, live = _live_session(authority, message["session_id"], cache)
                    if live is None:
                        continue  # nobody can see it now: it stays pending for a later tick
                    chat.note_attempt(conn, message["message_id"])
                    if not _publish(live, live_id, message):
                        continue
                    if chat.mark_delivered(conn, message["message_id"]):
                        delivered += 1
        except Exception:
            logger.warning("epic run messages: delivery from board %s failed", path, exc_info=True)
    return delivered
