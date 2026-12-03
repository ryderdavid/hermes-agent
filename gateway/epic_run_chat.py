"""The originating chat's ``/epic`` command and the delivery of epic-run messages (hermes-agent-dkt.26).

Board logic lives in ``hermes_cli/kanban_epic_run_chat.py``; this module only binds it to a chat.

* ``/epic`` runs through the slash registry (``hermes_cli/commands.py``) in every surface: a
  messaging chat's handler and a local session's ``slash.exec`` both reach
  ``GatewayRunner._handle_epic_command``. The chat is its stored session plus every segment it
  continues by compression, in this owner's profile home, the same identity the Threads list
  uses; a run started from another chat is invisible here. Pause, resume and answers are
  controls: a local session's owner may use them, a messaging chat only through an explicit admin.
  An API-server session chat (``POST /api/sessions/<id>/chat``) runs no gateway command, so the API
  server answers ``/epic`` itself before admitting a turn (:func:`handle_session_epic_command`).
* ``/epic start <epic> [repo]`` (hermes-agent-dkt.41) is a control too: it records this chat's
  proposal for the epic (``hermes_cli/kanban_epic_run_entry.py``) and replies with it in plain
  words. Nothing starts until the chat agent confirms the person's yes against its digest.
* :func:`deliver_run_messages` runs on the Kanban notifier's tick. For each serving profile it
  publishes every undelivered message of a run started from one of its live sessions as a keyed
  ``notification.show`` whose key and id are the message's stable ``message_id``. The attempt is
  recorded before the publish and the message is marked delivered only after a viewer took it, so
  a restart in between publishes the same key again, and the viewer replaces it in place
  instead of showing it twice.
* With no viewer attached (hermes-agent-dkt.53) the message is written into the chat's transcript
  instead: an app or Desktop chat whose viewer left, and an API-server session, which has no viewer
  at all. It is one assistant row keyed by the message ID, so it lands once across restarts and the
  person reads it when the chat is opened next. A chat with a viewer gets only the frame.
* :func:`deliver_platform_run_messages` (hermes-agent-dkt.42) runs on the same tick for a run
  started from a messaging chat (Telegram and others): the origin session's stored route names
  the platform and chat, and the message goes through the adapter that answers that chat. Such a
  platform cannot remove duplicates by ID, so the send is claimed durably on the board before it
  is tried (``kanban_epic_run_chat.claim_send``); a claim found after a restart is acknowledged,
  never sent again. Live-viewer delivery leaves those messages to it.
"""

from __future__ import annotations

import asyncio
import logging
from contextlib import closing
from functools import partial
from pathlib import Path
from typing import Any, Optional

logger = logging.getLogger(__name__)

_WRITE_VERBS = frozenset({"pause", "resume", "answer", "abandon", "start"})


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


_NOT_OWNER = "Only this chat's owner or an admin can pause, resume, answer or abandon an epic run."


async def handle_epic_command(runner, event) -> str:
    args = event.get_command_args() or ""
    verb = (args.split() or [""])[0].lower()
    if verb in _WRITE_VERBS and not _may_control(runner, event.source):
        return _NOT_OWNER
    entry = await runner.async_session_store.get_or_create_session(event.source)
    session_id = getattr(entry, "session_id", None)
    if not session_id:
        return "This chat has no stored session yet, so it has no epic run."
    return await _run_epic(runner, args, session_id, reply_key=_reply_key(event))


def epic_command_args(text: Any) -> Optional[str]:
    """The arguments of an ``/epic`` command typed as a chat message (``/epic status`` -> ``status``),
    else None. ``/epic@bot`` counts; ``/epicure`` and a path such as ``/epic/x`` do not."""
    if not isinstance(text, str):
        return None
    parts = text.strip().split(None, 1)
    if not parts or parts[0].split("@", 1)[0].lower() != "/epic":
        return None
    return parts[1].strip() if len(parts) > 1 else ""


async def handle_session_epic_command(runner, session_id: str, text: str, *, may_control: bool) -> str:
    """``/epic`` typed into an API-server session chat (``POST /api/sessions/<id>/chat``,
    hermes-agent-dkt.53). That surface never runs gateway commands (its turns enter the FIFO with
    ``allow_gateway_control`` off), so ``/epic`` would otherwise reach the model as plain text. The
    chat is the session the request names; the API key that reached it is the owner's, so only a
    request speaking for someone else (a peer's labelled turn, ``may_control`` false) is refused a
    control."""
    args = epic_command_args(text) or ""
    verb = (args.split() or [""])[0].lower()
    if verb in _WRITE_VERBS and not may_control:
        return _NOT_OWNER
    return await _run_epic(runner, args, session_id, reply_key=None)


async def _run_epic(runner, args: str, session_id: str, *, reply_key: Optional[str]) -> str:
    from hermes_cli import kanban_epic_run_chat as chat
    verb = (args.split() or [""])[0].lower()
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
                                boards=_boards(), reply_key=reply_key)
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


def _viewed(live) -> bool:
    """A viewer (the app, Desktop, a TUI) is attached to the chat's live session now. An API run's
    request-owned observer is not one: it takes only its own turn's frames."""
    return live is not None and bool(getattr(live, "subscribers", None))


def _into_transcript(authority, message: dict, attempt) -> bool:
    """Write the message into the originating chat's stored history, once (hermes-agent-dkt.53).

    For a chat nobody is viewing that is not a messaging chat: an app or Desktop chat whose viewer
    left, or an API-server session. Such a chat has no transport to push to; its history is what the
    person sees when the chat is opened next, and what the model reads on its next turn. The row is
    an assistant message (Hermes speaking, not the person) keyed by the stable message ID in its
    metadata. Check and insert share one write transaction over the compression lineage, so a
    restart before the acknowledgement finds the row and adds no second one. A turn running in the
    chat refuses the write; the message waits for the next tick."""
    db = getattr(authority, "db", None)
    if db is None:
        return False
    session_id = message["session_id"]
    try:
        target = db.get_compression_tip(session_id) or session_id
        if db.get_session(target) is None:
            return False
        attempt()
        db.append_run_message(target, message["message_id"], message["body"],
                              {"epic_run": {"run_id": message["run_id"], "kind": message["kind"]}})
    except Exception:
        logger.info("epic run messages: %s waits; the chat %s refused it for now", message["message_id"],
                    session_id, exc_info=True)
        return False
    return True


def deliver_run_messages(runner) -> int:
    """Deliver every undelivered run message of an app or API chat: as a keyed frame to the chat's
    live viewers, else into the chat's transcript. Returns how many were delivered."""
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
                    if _messaging_source(authority, message["session_id"]) is not None:
                        continue  # a messaging chat: deliver_platform_run_messages sends it
                    live_id, live = _live_session(authority, message["session_id"], cache)
                    attempt = partial(chat.note_attempt, conn, message["message_id"])
                    if _viewed(live):
                        attempt()
                        if not _publish(live, live_id, message):
                            continue  # the viewer left in between: a later tick tries again
                    elif not _into_transcript(authority, message, attempt):
                        continue  # the chat is mid-turn or unknown here: it stays pending
                    if chat.mark_delivered(conn, message["message_id"]):
                        delivered += 1
        except Exception:
            logger.warning("epic run messages: delivery from board %s failed", path, exc_info=True)
    return delivered


# --------------------------------------------------------------------------
# Delivery to messaging chats (hermes-agent-dkt.42)
# --------------------------------------------------------------------------

def _messaging_source(authority, session_id: str):
    """The stored route of the messaging chat (not an app chat) a run's origin session belongs to:
    the origin session's own entry, else the entry of the segment that continues it by compression.
    ``None`` for an app chat or an unknown session."""
    runner = getattr(authority, "runner", None)
    lookup = getattr(getattr(runner, "session_store", None), "lookup_by_session_id", None)
    if lookup is None:
        return None
    ids = [session_id]
    db = getattr(authority, "db", None)
    if db is not None:
        try:
            tip = db.get_compression_tip(session_id)
        except Exception:
            tip = None
        if tip and tip != session_id:
            ids.append(tip)
    entry = next((e for e in map(lookup, ids) if e is not None and getattr(e, "origin", None) is not None), None)
    if entry is None:
        return None
    from gateway.config import Platform
    if entry.origin.platform in (Platform.LOCAL, Platform.API_SERVER):
        return None  # an app or API chat: no platform message to send (its adapter cannot push)
    from gateway.session_identity import replace_source
    restore = getattr(runner, "_restored_source", None)
    return replace_source(restore(entry) if restore is not None else entry.origin)


def _on_board(path, fn, *args):
    from hermes_cli.kanban_db_connect import connect
    with closing(connect(db_path=Path(path))) as conn:
        return fn(conn, *args)


def _platform_messages(conn, authority, home: str) -> list[tuple[dict, Any]]:
    from hermes_cli import kanban_epic_run_chat as chat
    out = []
    for message in chat.undelivered_messages(conn, home):
        source = _messaging_source(authority, message["session_id"])
        if source is not None:
            out.append((message, source))
    return out


async def _send(runner, adapter, source, message: dict) -> tuple[bool, Optional[str]]:
    """``(sent, platform message id)``. A raise or a ``SendResult(success=False)`` is a refusal."""
    metadata = None
    build = getattr(runner, "_thread_metadata_for_target", None)
    if build is not None:
        try:
            metadata = build(source.platform, source.chat_id, source.thread_id, chat_type=source.chat_type,
                             adapter=adapter)
        except Exception:  # thread routing is optional: send to the chat itself
            logger.debug("epic run messages: no thread metadata for %s", source.platform.value, exc_info=True)
    # Never a turn's answer: a relay stream open for a reply must not be sealed with it.
    metadata = {**(metadata or {}), "_interim_send": True}
    try:
        result = await adapter.send(str(source.chat_id), message["body"], metadata=metadata)
    except Exception:
        logger.warning("epic run messages: %s send of %s raised", source.platform.value, message["message_id"],
                       exc_info=True)
        return False, None
    if getattr(result, "success", True) is False:
        logger.warning("epic run messages: %s refused %s: %s", source.platform.value, message["message_id"],
                       getattr(result, "error", None) or "unknown error")
        return False, None
    sent_id = getattr(result, "message_id", None)
    return True, None if sent_id is None else str(sent_id)


async def deliver_platform_run_messages(runner) -> int:
    """Send every undelivered message of a run started from a messaging chat through the adapter
    that answers that chat, at most once; returns how many were delivered."""
    from gateway.session_authorities import async_owner_scope, serving_authorities
    delivered = 0
    for authority in serving_authorities(runner):
        try:
            async with async_owner_scope(authority):
                delivered += await _deliver_platform_for(runner, authority)
        except Exception:
            logger.warning("epic run messages: platform delivery for %s failed", authority.profile_id,
                           exc_info=True)
    return delivered


async def _deliver_platform_for(runner, authority) -> int:
    from hermes_cli import kanban_epic_run_chat as chat
    home = str(Path(authority.profile_id).resolve())
    resolve = getattr(runner, "_delivery_adapter_for", None)
    delivered = 0
    for _slug, path in _boards():
        try:
            pending = await asyncio.to_thread(_on_board, path, _platform_messages, authority, home)
            for message, source in pending:
                adapter = resolve(source) if resolve is not None else None
                if adapter is None:
                    continue  # the chat's bot is not connected now: it stays pending for a later tick
                message_id = message["message_id"]
                route = {"platform": source.platform.value, "chat_id": source.chat_id, "thread_id": source.thread_id}
                claim = await asyncio.to_thread(_on_board, path, chat.claim_send, message_id, route)
                if claim == chat.CLAIMED:
                    sent, platform_id = await _send(runner, adapter, source, message)
                    if not sent:
                        await asyncio.to_thread(_on_board, path, chat.release_send, message_id)
                        continue
                    await asyncio.to_thread(_on_board, path, chat.note_sent, message_id, platform_id)
                elif claim != chat.SETTLE:
                    continue
                if await asyncio.to_thread(_on_board, path, chat.mark_delivered, message_id):
                    delivered += 1
        except Exception:
            logger.warning("epic run messages: platform delivery from board %s failed", path, exc_info=True)
    return delivered
