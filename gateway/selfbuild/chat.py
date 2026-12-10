"""Self-build in a chat: the ``@Hermes`` tag, the rows it leaves in the transcript, the notices
a finished run sends back, and the ``selfbuild.run`` event every connected client gets.

Three call-outs reach this module:

* ``GatewayRunner._handle_message`` calls :func:`intercept` first, before reply intercepts,
  admission, the busy path and slash commands. A tagged message from the owner is answered here
  and never becomes a model turn.
* ``AuthorityConnection.submit`` calls :func:`prefile` after it queued a viewer's message. A busy
  session runs its queue only when the turn ends; the run is filed now, and the queued message
  finds that run (same message key) when its turn in the queue comes.
* The API server calls :func:`session_reply` before it admits a session chat turn.

Transcript rows are written between turns only (a running turn refuses them), so they go
through a small durable queue: :func:`flush_rows` writes what it can and the watcher
(:func:`watcher`) retries the rest.
"""

from __future__ import annotations

import asyncio
import logging
import sys
import threading
import time
from pathlib import Path
from typing import Any, Optional

from gateway.selfbuild.service import SelfBuildError, SelfBuildService, ack_text, get_service
from gateway.selfbuild.store import PROCESS_TOKEN, UnknownRun
from gateway.selfbuild.tag import parse_tag

logger = logging.getLogger(__name__)

EVENT = "selfbuild.run"
_TICK_S = 2.0
_pumps: dict = {}
_pumps_lock = threading.Lock()


# ── which service, which store ────────────────────────────────────────────────────────────────

def service_for(authority: Any = None) -> SelfBuildService:
    """The service of the profile *authority* owns, else of the Hermes home in scope."""
    home = Path(str(getattr(authority, "profile_id", "") or ""))
    service = get_service(home) if home.is_absolute() else get_service()
    ensure_broadcast(service)
    return service


def _authority(runner: Any) -> Any:
    from gateway.session_authorities import active_authority
    return active_authority(runner)


def _may_start(runner: Any, source: Any) -> bool:
    from gateway.session_local import authorize_local_source
    if source is not None and authorize_local_source(runner, source) is True:
        return True
    return bool(runner._resume_caller_is_admin(source))


def _message_key(event: Any) -> Optional[str]:
    """A stable name for this message, so a redelivery files nothing twice. A queued viewer
    message carries its admission id, the same id :func:`prefile` used."""
    message_id = getattr(event, "message_id", None)
    if not message_id:
        return None
    from gateway.session_ingress import executing_admission
    if executing_admission.get():
        return str(message_id)
    source = getattr(event, "source", None)
    platform = getattr(getattr(source, "platform", None), "value", "") or ""
    return f"{platform}:{getattr(source, 'chat_id', '')}:{message_id}"


# ── the tag ───────────────────────────────────────────────────────────────────────────────────

def _waiting_run(service: SelfBuildService, session_id: Optional[str], text: str) -> Optional[dict]:
    """The run from this chat that is waiting for an answer this message gives: any text for
    "what should I fix", a bare ``app`` / ``gateway`` for "which one"."""
    if not session_id:
        return None
    tagged = parse_tag(text)
    for run in service.store.list_runs():
        if run["state"] != "needs_input" or (run.get("origin") or {}).get("session_id") != session_id:
            continue
        if not (run.get("_body") or "").strip():
            return run if tagged and tagged.body.strip() else None
        return run if tagged and tagged.hint and not tagged.body.strip() else None
    return None


def handle_tagged(service: SelfBuildService, db: Any, text: str, *, session_id: Optional[str],
                  key: Optional[str] = None, client: Optional[dict] = None) -> str:
    """File (or answer) the run a tagged message asks for and return the one-line reply. Blocks
    for the filing; call it off the event loop."""
    try:
        waiting = _waiting_run(service, session_id, text)
        if waiting is not None:
            run = service.answer(waiting["id"], text=text)
        else:
            run = service.start(text, session_id=session_id, message_key=key, client=client)
    except SelfBuildError as refusal:
        return str(refusal)
    reply = ack_text(run)
    if session_id:
        token = "".join(ch if ch.isalnum() else "_" for ch in (key or str(time.time_ns())))[-80:]
        queue_row(service, session_id, "user", text, f"{run['id']}-{token}-0")
        queue_row(service, session_id, "assistant", reply, f"{run['id']}-{token}-1")
        flush_rows(service, db)
    return reply


async def intercept(runner: Any, event: Any, source: Any) -> Optional[str]:
    """The reply to a tagged message from the owner, else ``None`` (the message goes on as usual).
    Never raises: a failure here must not eat the message."""
    text = getattr(event, "text", None)
    if not isinstance(text, str) or getattr(event, "internal", False) or parse_tag(text) is None:
        return None
    try:
        authority = _authority(runner)
        service = service_for(authority)
        if not service.enabled() or not _may_start(runner, source):
            return None
        entry = await runner.async_session_store.get_or_create_session(source)
        session_id = getattr(entry, "session_id", None)
        return await asyncio.to_thread(handle_tagged, service, getattr(authority, "db", None), text,
                                       session_id=session_id, key=_message_key(event))
    except Exception:
        logger.exception("selfbuild: the tag could not be handled; the message goes on as a normal one")
        return None


def prefile(authority: Any, session_id: str, text: Any, admission_id: str) -> None:
    """A viewer's tagged message was queued: file its run now, in the background, so a busy
    session does not delay it. The queued message reaches :func:`intercept` later with the same
    key and gets this run's reply."""
    if not isinstance(text, str) or parse_tag(text) is None:
        return
    try:
        service = service_for(authority)
        if not service.enabled():
            return
    except Exception:
        logger.warning("selfbuild: prefile skipped", exc_info=True)
        return

    def run() -> None:
        try:
            handle_tagged(service, getattr(authority, "db", None), text, session_id=session_id,
                          key=str(admission_id))
        except Exception:
            logger.exception("selfbuild: prefile of %s failed", admission_id)

    from agent.memory_provider import spawn_context_thread
    spawn_context_thread(run, name="selfbuild-prefile").start()


async def session_reply(runner: Any, session_id: str, text: Any, *, may_start: bool) -> Optional[str]:
    """The reply to a tagged message typed into an API-server session chat, else ``None``."""
    if not may_start or not isinstance(text, str) or parse_tag(text) is None:
        return None
    try:
        authority = _authority(runner)
        service = service_for(authority)
        if not service.enabled():
            return None
        return await asyncio.to_thread(handle_tagged, service, getattr(authority, "db", None), text,
                                       session_id=session_id)
    except Exception:
        logger.exception("selfbuild: the tag could not be handled; the message goes on as a normal one")
        return None


# ── transcript rows ───────────────────────────────────────────────────────────────────────────

def queue_row(service: SelfBuildService, session_id: str, role: str, content: str, key: str) -> None:
    service.store.put_doc("rows", key, {"session_id": session_id, "role": role, "content": content,
                                        "key": key, "created_at": time.time()})


def _write_row(db: Any, row: dict) -> bool:
    try:
        target = db.get_compression_tip(row["session_id"]) or row["session_id"]
        if db.get_session(target) is None:
            return True  # the chat is gone: nothing to write, ever
        db.append_selfbuild_message(target, row["key"], row["content"], role=row["role"])
    except Exception:
        logger.debug("selfbuild: row %s waits (the chat is mid-turn)", row.get("key"), exc_info=True)
        return False
    return True


def flush_rows(service: SelfBuildService, db: Any) -> int:
    """Write every queued row its chat accepts now, oldest first; a chat that refuses one keeps
    its later rows queued too, so their order holds. Returns how many rows still wait."""
    if db is None:
        return len(service.store.docs("rows"))
    blocked: set = set()
    waiting = 0
    for key, row in sorted(service.store.docs("rows"), key=lambda item: (item[1].get("created_at") or 0, item[0])):
        session_id = row.get("session_id")
        if session_id in blocked or not _write_row(db, row):
            blocked.add(session_id)
            waiting += 1
            continue
        service.store.take_doc("rows", key)
    return waiting


# ── notices: ready, failed, promoted ──────────────────────────────────────────────────────────

def _notice_route(authority: Any, session_id: str) -> tuple:
    """``("platform", source)`` for a messaging chat, ``("viewer", (live id, live))`` for a chat
    someone has open, else ``("transcript", None)``."""
    from gateway.epic_run_chat import _live_session, _messaging_source, _viewed
    source = _messaging_source(authority, session_id)
    if source is not None:
        return "platform", source
    live_id, live = _live_session(authority, session_id, {})
    if _viewed(live):
        return "viewer", (live_id, live)
    return "transcript", None


def deliver_notices(runner: Any, authority: Any, service: SelfBuildService) -> list:
    """Deliver every notice of an app or API chat: a keyed ``notification.show`` to a viewer,
    else one assistant row. Returns the messaging-chat notices, which need the event loop."""
    platform = []
    for key, notice in service.store.docs("notices"):
        kind, target = _notice_route(authority, notice["session_id"])
        if kind == "platform":
            platform.append((key, notice, target))
        elif kind == "viewer":
            live_id, live = target
            sent = live.event_stream.publish(live_id, {
                "text": notice["text"], "level": "info", "kind": "sticky", "key": key, "id": key,
                "selfbuild": {"run_id": notice["run_id"], "kind": notice["kind"]}}, event_type="notification.show")
            if sent:
                queue_row(service, notice["session_id"], "assistant", notice["text"], key)
                service.store.take_doc("notices", key)
        else:
            queue_row(service, notice["session_id"], "assistant", notice["text"], key)
            service.store.take_doc("notices", key)
    return platform


async def _send_platform_notices(runner: Any, service: SelfBuildService, notices: list) -> None:
    from gateway.epic_run_chat import _send
    resolve = getattr(runner, "_delivery_adapter_for", None)
    for key, notice, source in notices:
        adapter = resolve(source) if resolve is not None else None
        if adapter is None:
            continue  # the chat's bot is not connected now: a later tick tries again
        if service.store.take_doc("notices", key) is None:
            continue  # another process sent it
        sent, _ = await _send(runner, adapter, source, {"body": notice["text"], "message_id": key})
        if not sent:
            service.store.put_doc("notices", key, notice)


async def tick(runner: Any) -> None:
    """One pass of the gateway's self-build housekeeping for every profile it serves."""
    from gateway.session_authorities import async_owner_scope, serving_authorities
    for authority in serving_authorities(runner):
        try:
            async with async_owner_scope(authority):
                service = service_for(authority)

                def work(service=service, authority=authority) -> list:
                    service.finish_pending()
                    platform = deliver_notices(runner, authority, service)
                    flush_rows(service, getattr(authority, "db", None))
                    return platform

                platform = await asyncio.to_thread(work)
                if platform:
                    await _send_platform_notices(runner, service, platform)
        except Exception:
            logger.warning("selfbuild: housekeeping for %s failed", getattr(authority, "profile_id", "?"),
                           exc_info=True)


async def watcher(runner: Any) -> None:
    """Gateway startup: mark the runs a dead process left mid-work as interrupted, then keep
    delivering notices, queued rows and finished live deploys. Nothing is resumed."""
    from gateway.session_authorities import async_owner_scope, serving_authorities
    for authority in serving_authorities(runner):
        try:
            async with async_owner_scope(authority):
                service = service_for(authority)
                interrupted = await asyncio.to_thread(service.recover)
                if interrupted:
                    logger.info("selfbuild: %d interrupted run(s) marked failed: %s", len(interrupted),
                                ", ".join(interrupted))
        except Exception:
            logger.warning("selfbuild: startup recovery for %s failed", getattr(authority, "profile_id", "?"),
                           exc_info=True)
    while getattr(runner, "_running", False):
        await tick(runner)
        await asyncio.sleep(_TICK_S)


# ── the selfbuild.run event ───────────────────────────────────────────────────────────────────

def event_frame(event: dict) -> dict:
    from tui_gateway.selfbuild_events import run_frame
    return run_frame(event)


def broadcast(service: SelfBuildService, event: dict) -> int:
    """Write the event to every client connected to this process that belongs to the service's
    profile. Returns how many took it."""
    server = sys.modules.get("tui_gateway.server")
    if server is None:
        return 0
    with server._live_transports_lock:
        targets = list(server._live_transports)
    frame, sent = event_frame(event), 0
    for transport in targets:
        home = getattr(transport, "skin_home", None)
        if home is not None and service.home is not None and Path(str(home)).resolve() != service.home:
            continue  # another profile's client
        try:
            sent += bool(transport.write(frame))
        except Exception:  # one wedged peer must not stall the rest
            logger.debug("selfbuild: event write failed", exc_info=True)
    return sent


def pump_once(service: SelfBuildService, cursor: int) -> int:
    """Broadcast the changes other processes on this home wrote after *cursor*; returns the new
    cursor. This process's own changes went out through its listener already."""
    mine = f":{PROCESS_TOKEN}"
    seen: list = []
    for entry in service.store.events_after(cursor):
        cursor = entry["seq"]
        if not str(entry.get("writer") or "").endswith(mine) and entry.get("run_id") not in seen:
            seen.append(entry["run_id"])
    for run_id in seen:
        try:
            broadcast(service, service.event_for(run_id))
        except UnknownRun:
            continue
    return cursor


def ensure_broadcast(service: SelfBuildService) -> None:
    """Once per service per process: send this process's run changes to its clients, and tail
    the store for the changes other processes make (the dashboard next to the gateway)."""
    with _pumps_lock:
        if service in _pumps:
            return
        stop = _pumps[service] = threading.Event()
    service.add_listener(lambda event: broadcast(service, event))

    def loop() -> None:
        cursor = service.store.last_seq()
        while not stop.wait(_TICK_S):
            try:
                cursor = pump_once(service, cursor)
            except Exception:
                logger.debug("selfbuild: event pump failed", exc_info=True)

    from agent.memory_provider import spawn_context_thread
    spawn_context_thread(loop, name="selfbuild-events").start()
