"""Branch (session.branch / session.branch_whole) helpers (``methods_session`` split).

Moved verbatim from ``tui_gateway/methods_session.py`` (file-line ratchet, #66663 CI repair):
the bodies close over server.py globals through ``method_ctx.bind_module`` exactly as before —
publication still runs from the parent's ``register()``.
"""

import threading

from .method_ctx import HandlerRegistry, bind_module

_registry = HandlerRegistry()

#: ``session.info.capabilities`` key: ``session.branch`` accepts ``through_message_id``, an exact cutoff at
#: a stored assistant reply. A client sends the field only after seeing this key: a gateway without it
#: refuses the key (closed params) or, before params were closed, ignored it and copied every row.
BRANCH_CAPABILITIES = ("session.branch.through_message",)


class _BranchRefused(Exception):
    """A branch refused before any child row or runtime exists; ``args`` is ``(code, message)``."""


# ── session.branch ───────────────────────────────────────────────────
def _branch_title(db, parent_key: str) -> str:
    """Next title in the parent's lineage (mirrors the TUI /branch naming)."""
    current = db.get_session_title(parent_key) or "branch"
    if hasattr(db, "get_next_title_in_lineage"):
        return db.get_next_title_in_lineage(current)
    return f"{current} (branch)"


def _visible_branch_history(messages) -> list:
    """user/assistant rows with visible text, as FULL copies (reasoning + timeline-marker tags survive)."""
    return [dict(message) for message in messages or []
            if isinstance(message, dict) and message.get("role") in {"user", "assistant"}
            and _coerce_message_text(message.get("content")).strip()]


def _build_branch_agent(session: dict, new_sid: str, new_key: str, history: list, source: str):
    """Build + register the branched agent in the parent's profile; the DEDICATED db handle is ours until
    ``_transfer_db_to_agent`` (released here on failure)."""
    parent_home = session.get("profile_home")
    parent_user_id = _session_auth_user_id(session)
    branch_db, branch_owns_db = _profile_session_db(parent_home) if parent_home else (None, False)
    try:
        with _profile_build_scope(parent_home):
            agent = _make_agent_in_context(new_sid, new_key, session_db=branch_db, platform_override=source,
                                           cwd_override=_session_cwd(session),
                                           context_cwd_is_launch_artifact=_context_cwd_is_launch_artifact(session),
                                           auth_user_id=parent_user_id)
            _init_session(new_sid, new_key, agent, list(history), cols=session.get("cols", 80),
                          cwd=_session_cwd(session), session_db=branch_db, source=source, profile_home=parent_home,
                          explicit_cwd=bool(session.get("explicit_cwd")))
            _transfer_db_to_agent(agent, branch_db)
            branch_owns_db = False
        if new_sid in _sessions:
            _sessions[new_sid]["active_session_lease"] = None  # claimed lazily on the first turn
            _sessions[new_sid]["auth_user_id"] = parent_user_id
            # The parent's STORED key: the idempotent-hit reply for a retried
            # session.branch answers the same ``parent`` as the fresh path, and
            # later readers (lineage, retry) get the linkage from the runtime.
            _sessions[new_sid]["parent_session_id"] = session.get("session_key")
        return agent
    finally:
        if branch_owns_db and branch_db is not None:
            _release_db(branch_db)


_BRANCH_COPY_FIELDS = (
    "reasoning", "reasoning_content", "reasoning_details", "codex_reasoning_items", "codex_message_items",
    # Timeline markers ride as role=user; untagged they become bare user turns after a restart, corrupting
    # the truncate ordinal address space.
    "display_kind", "display_metadata",
    # Branch copies are history, not new activity: keep the parent's timestamps.
    "timestamp")


def _branch_source_history(db, session: dict, old_key: str) -> list:
    """Rows a branch copies: the persisted DISPLAY projection reconciled with live memory (live history is
    the MODEL projection — post-compaction summary + tail — the child would lose every archived turn)."""
    with session["history_lock"]:
        in_memory_history = [
            dict(msg) for msg in list(session.get("display_history_prefix") or []) + list(session.get("history", []))
            if isinstance(msg, dict)]
    history = None
    if callable(get_resume_conversations := getattr(db, "get_resume_conversations", None)):
        try:
            _, display_history = get_resume_conversations(old_key)
            history = _visible_branch_history(_reconcile_display_with_live(display_history, in_memory_history))
        except Exception:
            logger.debug("branch display projection read failed", exc_info=True)
    return history or _visible_branch_history(in_memory_history)


def _branch_cutoff_param(params: dict):
    """The requested ``through_message_id`` (a positive stored row id), or None for a count/whole branch."""
    through = params.get("through_message_id")
    if through is None:
        return None
    if type(through) is not int or through <= 0:
        raise _BranchRefused(4000, "through_message_id must be a positive message row id")
    if params.get("count") is not None:
        raise _BranchRefused(4000, "count and through_message_id cannot be combined")
    return through


def _branch_history_through(db, old_key: str, through: int) -> list:
    """Visible history up to and including the stored assistant row *through* of this parent's display
    lineage. Only the persisted projection addresses row ids, and the unflushed live tail is newer than any
    stored row, so it is never needed. A missing, foreign, rewound, duplicated, non-assistant or textless
    boundary is refused; it never widens to the whole history."""
    try:
        _, display = db.get_resume_conversations(old_key)
    except Exception:
        logger.debug("branch boundary projection read failed", exc_info=True)
        raise _BranchRefused(5008, "branch boundary could not be read") from None
    matches = [index for index, message in enumerate(display or [])
               if isinstance(message, dict) and message.get("_row_id") == through]
    if not matches:
        raise _BranchRefused(4008, "branch boundary is not a stored message of this session")
    if len(matches) > 1:
        raise _BranchRefused(4008, "branch boundary is ambiguous")
    boundary = display[matches[0]]
    if boundary.get("role") != "assistant" or not _coerce_message_text(boundary.get("content")).strip():
        raise _BranchRefused(4008, "branch boundary is not an assistant reply")
    return _visible_branch_history(display[: matches[0] + 1])


def _idempotent_branch(rid, idem_key: str, scope: dict, omit_messages: bool):
    """The child an earlier attempt with *idem_key* made (#65410), a refusal when that key made a branch of
    another parent or cutoff, or None for a fresh branch (first attempt, or the child is gone)."""
    with _sessions_lock:
        now_gc = time.time()
        existing_sid, ts = _idempotency_keys.get(idem_key, (None, 0.0))
        if existing_sid is None or existing_sid not in _sessions:
            return None
        if now_gc - ts > _IDEMPOTENCY_KEY_TTL:
            _idempotency_keys.pop(idem_key, None)
            return None
        child = _sessions[existing_sid]
        made = child.get("branch_scope")
        # A key that minted something without a recorded scope keeps the legacy answer for a legacy
        # request; an exact cutoff only accepts the child it provably made.
        if made != scope and (made is not None or scope["through"] is not None):
            return _err(rid, 4008, "idempotency_key already names a different branch")
        # Refresh the TTL so back-to-back retries don't age out mid-flight.
        _idempotency_keys[idem_key] = (existing_sid, now_gc)
        return _ok(rid, _branch_idempotent_hit(existing_sid, child, omit_messages))


def _branch_write(rid, params: dict, session: dict, through, *, compensate: bool = False):
    """Resolve the branch history and persist the stored child: ``(written, None, False)``, or
    ``(None, error_response, residue)`` where *residue* says a failed write left a child row behind."""
    # Write into the parent's profile-scoped state.db; the launch handle would orphan rows.
    with _session_db(session) as db:
        if db is None:
            return None, _db_unavailable_error(rid, code=5008), False
        old_key = session["session_key"]
        try:
            history = (_branch_source_history(db, session, old_key) if through is None
                       else _branch_history_through(db, old_key, through))
        except _BranchRefused as refused:
            return None, _err(rid, *refused.args), False
        if not history:
            return None, _err(rid, 4008, "nothing to branch — send a message first"), False
        if through is None and isinstance(count := params.get("count"), int) and count > 0:
            history = history[:count]
        new_key, new_sid, source = _new_session_key(), uuid.uuid4().hex[:8], _session_source(session)
        try:
            title = params.get("name", "") or _branch_title(db, old_key)
            home = session.get("profile_home")
            _persist_branch(db, new_key, old_key, title, history, source=source,
                            cwd=None if _is_remote_launch_cwd(session) else _session_cwd(session),
                            profile_name=profile_name_for_home(home) or _current_profile_name(),
                            model=_session_default_route(session)[0], copy_fields=_BRANCH_COPY_FIELDS,
                            compensate=compensate, title_source="user" if params.get("name") else "derived",
                            user_id=_session_auth_user_id(session))
        except Exception as e:
            logger.exception("branch write failed for %s", old_key)
            residue = True
            with contextlib.suppress(Exception):
                residue = db.get_session(new_key) is not None
            return None, _err(rid, 5008, f"branch failed: {e}"), residue
    return {"history": history, "new_key": new_key, "new_sid": new_sid, "source": source, "old_key": old_key,
            "title": title}, None, False


def _register_branch_child(written: dict, scope: dict) -> None:
    with _sessions_lock:
        if (child := _sessions.get(written["new_sid"])) is not None:
            # The fresh reply's title, so an idempotent hit answers the SAME one
            # without a DB round-trip; the scope lets a retry prove it asks for this child.
            child["branch_title"] = written["title"]
            child["branch_scope"] = scope


def _branch_response(agent, written: dict, through, omit_messages: bool, profile_home) -> dict:
    new_sid, history = written["new_sid"], written["history"]
    response = {"session_id": new_sid, "stored_session_id": written["new_key"], "title": written["title"],
                "parent": written["old_key"], "message_count": len(history),
                "info": _session_info(agent, _sessions.get(new_sid))}
    if through is not None:
        response["through_message_id"] = through
    if omit_messages:
        response["messages_omitted"] = True
    else:
        response["messages"] = _history_to_messages(history, profile_home=profile_home)
    return response


def _branch_live(rid, params: dict, session: dict, *, omit_messages: bool = False) -> dict:
    try:
        through = _branch_cutoff_param(params)
    except _BranchRefused as refused:
        return _err(rid, *refused.args)
    idem_key = _str_param(params, "idempotency_key") or None
    if through is not None:
        return _exact_branch(rid, params, session, through, idem_key)
    scope = {"parent": session.get("session_key"), "through": None}
    # Idempotency (#65410, same registry as session.create): a client retrying a
    # branch whose first response was lost gets the SAME child, not a duplicate.
    if idem_key is not None:
        with _exact_branch_lock:
            exact = idem_key in _exact_branches
        if exact:
            return _err(rid, 4008, "idempotency_key already names a different branch")
        if (hit := _idempotent_branch(rid, idem_key, scope, omit_messages)) is not None:
            return hit
    written, error, _residue = _branch_write(rid, params, session, None)
    if error is not None:
        return error
    try:
        agent = _build_branch_agent(session, written["new_sid"], written["new_key"], written["history"],
                                    written["source"])
    except Exception as e:
        logger.exception("agent init failed on branch %s", written["new_key"])
        return _err(rid, 5000, f"agent init failed on branch: {e}")
    _register_branch_child(written, scope)
    if idem_key is not None:
        with _sessions_lock:
            _idempotency_keys[idem_key] = (written["new_sid"], time.time())
    return _ok(rid, _branch_response(agent, written, None, omit_messages, session.get("profile_home")))


# ── exact branch retry window ────────────────────────────────────────
# An exact branch (``through_message_id``) with an ``idempotency_key`` reserves the key here BEFORE it
# writes anything, so an overlapping retry waits for the first attempt instead of making a second child,
# and the stored child it made stays the answer for that key after the socket drops or the child's
# runtime is reaped. The window is this gateway process only and bounded: a restart forgets every record
# (a retry after a restart branches afresh), records expire ``_EXACT_BRANCH_TTL_S`` after their last
# answer, and at most ``_EXACT_BRANCH_MAX_RECORDS`` are kept. Whole and count branches keep the
# ``_idempotency_keys`` registry shared with session.create.
_EXACT_BRANCH_TTL_S = 300.0
_EXACT_BRANCH_MAX_RECORDS = 256
#: How long an overlapping retry waits for the attempt holding its key before answering pending.
_EXACT_BRANCH_WAIT_S = 10.0
#: Typed retryable error: the attempt holding this key is still running. Retry with the SAME key.
BRANCH_PENDING_CODE = 5014
BRANCH_PENDING_REASON = "branch_pending"
_exact_branch_lock = threading.Lock()  # guards only the dict below; never held across I/O or a build
_exact_branches: dict = {}


def _exact_branch_scope(session: dict, through: int) -> dict:
    """What an exact-branch key is bound to: parent, profile, login (authority) and cutoff row."""
    return {"parent": session.get("session_key"), "profile": session.get("profile_home"),
            "authority": _session_auth_user_id(session), "through": through}


def _exact_branch_gc(now: float) -> None:
    """Drop settled records past the TTL, then the oldest settled ones over the cap (lock held). A pending
    record belongs to a running attempt, which settles or removes it itself."""
    settled = sorted((rec["ts"], key) for key, rec in _exact_branches.items() if rec["state"] != "pending")
    for ts, key in settled:
        if now - ts > _EXACT_BRANCH_TTL_S or len(_exact_branches) >= _EXACT_BRANCH_MAX_RECORDS:
            del _exact_branches[key]


def _exact_branch_claim(idem_key: str, scope: dict, *, parent_moved_ok: bool = False):
    """``(status, record)``: ``owner`` (reserved: run the branch), ``wait`` (the same branch is running),
    ``settled`` (answer from the record), ``parent_moved`` (same cutoff, profile and login under another
    parent key), ``mismatch`` (the key names a different branch) or ``full``."""
    with _exact_branch_lock:
        now = time.time()
        _exact_branch_gc(now)
        rec = _exact_branches.get(idem_key)
        if rec is None:
            if len(_exact_branches) >= _EXACT_BRANCH_MAX_RECORDS:
                return "full", None
            rec = _exact_branches[idem_key] = {"scope": dict(scope), "state": "pending", "ts": now,
                                               "done": threading.Event(), "outcome": None, "error": None}
            return "owner", rec
        made = rec["scope"]
        if any(made[field] != scope[field] for field in ("profile", "authority", "through")):
            return "mismatch", rec
        if made["parent"] != scope["parent"] and not parent_moved_ok:
            return "parent_moved", rec
        if rec["state"] == "pending":
            return "wait", rec
        rec["ts"] = now
        return "settled", rec


def _exact_branch_finish(idem_key: str, rec: dict, *, outcome=None, error=None) -> None:
    """Settle *rec* with the stored child (*outcome*) or with a failure that left a child row behind
    (*error*); with neither nothing was written, so the key is released and a retry branches afresh."""
    with _exact_branch_lock:
        if outcome is None and error is None:
            if _exact_branches.get(idem_key) is rec:
                del _exact_branches[idem_key]
            rec["state"] = "released"
        else:
            rec.update(state="stored" if outcome is not None else "failed", outcome=outcome, error=error,
                       ts=time.time())
    rec["done"].set()


def _exact_branch_same_lineage(session: dict, through: int) -> bool:
    """Whether *through* resolves in this parent's display lineage: compression rotates the parent's stored
    key, and a row id belongs to one conversation, so the same cutoff still names the same branch."""
    with _session_db(session) as db:
        if db is None:
            return False
        try:
            _branch_history_through(db, session["session_key"], through)
        except _BranchRefused:
            return False
    return True


def _exact_branch(rid, params: dict, session: dict, through: int, idem_key) -> dict:
    if idem_key is None:
        return _exact_branch_run(rid, params, session, through, None, None)
    with _sessions_lock:
        legacy_sid, ts = _idempotency_keys.get(idem_key, (None, 0.0))
        legacy = legacy_sid in _sessions and time.time() - ts <= _IDEMPOTENCY_KEY_TTL
    if legacy:  # a session.create or a whole/count branch owns this key
        return _err(rid, 4008, "idempotency_key already names a different branch")
    scope = _exact_branch_scope(session, through)
    deadline, parent_moved_ok = time.monotonic() + _EXACT_BRANCH_WAIT_S, False
    while True:
        status, rec = _exact_branch_claim(idem_key, scope, parent_moved_ok=parent_moved_ok)
        if status == "parent_moved":
            if _exact_branch_same_lineage(session, through):
                parent_moved_ok = True
                continue
            status = "mismatch"
        if status == "mismatch":
            return _err(rid, 4008, "idempotency_key already names a different branch")
        if status == "owner":
            return _exact_branch_run(rid, params, session, through, idem_key, rec)
        if status == "settled":
            return _exact_branch_answer(rid, session, rec)
        # ``wait``: the attempt holding the key is running. Its outcome answers this retry too; a released
        # key (it wrote nothing) loops back to a fresh reservation.
        remaining = deadline - time.monotonic()
        if status == "full" or remaining <= 0 or not rec["done"].wait(remaining):
            return _err(rid, BRANCH_PENDING_CODE, "this branch is still being created; retry with the same key",
                        {"reason": BRANCH_PENDING_REASON, "retryable": True})


def _exact_branch_run(rid, params: dict, session: dict, through: int, idem_key, rec) -> dict:
    """Make the exact branch; with a reservation *rec*, record what became of it before answering."""
    outcome = error = None
    try:
        written, failure, residue = _branch_write(rid, params, session, through, compensate=True)
        if failure is not None:
            if residue:  # a partial child row survived compensation: never write another under this key
                error = (failure["error"]["code"], failure["error"]["message"])
            return failure
        # The stored child exists from here on: every later answer for this key names it.
        outcome = {"session_id": written["new_sid"], "stored_session_id": written["new_key"],
                   "title": written["title"], "parent": written["old_key"],
                   "message_count": len(written["history"]), "through_message_id": through}
        try:
            agent = _build_branch_agent(session, written["new_sid"], written["new_key"], written["history"],
                                        written["source"])
        except Exception:
            logger.warning("branch %s was stored but its runtime did not start; answering the stored child",
                           written["new_key"], exc_info=True)
            return _exact_branch_answer_outcome(rid, session, outcome)
        _register_branch_child(written, {"parent": written["old_key"], "through": through})
        try:
            return _ok(rid, _branch_response(agent, written, through, False, session.get("profile_home")))
        except Exception:
            logger.warning("branch %s reply failed after it was stored; answering the stored child",
                           written["new_key"], exc_info=True)
            return _exact_branch_answer_outcome(rid, session, outcome)
    finally:
        if rec is not None:
            _exact_branch_finish(idem_key, rec, outcome=outcome, error=error)


def _exact_branch_answer(rid, session: dict, rec: dict) -> dict:
    if rec["state"] == "failed":
        return _err(rid, *rec["error"])
    return _exact_branch_answer_outcome(rid, session, rec["outcome"])


def _exact_branch_answer_outcome(rid, session: dict, outcome: dict) -> dict:
    """The stored child an earlier attempt made: the live child's own answer while its runtime lives, else
    the recorded result with the child's stored transcript (its runtime was reaped or never started;
    ``session_id`` then names no live runtime and clients open the child by ``stored_session_id``)."""
    sid = outcome["session_id"]
    with _sessions_lock:
        child = _sessions.get(sid)
    if child is not None and child.get("session_key") == outcome["stored_session_id"]:
        return _ok(rid, _branch_idempotent_hit(sid, child, False))
    history = []
    with contextlib.suppress(Exception), _session_db(session) as db:
        if db is not None:
            history = _visible_branch_history(db.get_resume_conversations(outcome["stored_session_id"])[1])
    return _ok(rid, {**outcome, "messages": _history_to_messages(history, profile_home=session.get("profile_home")),
                     "info": {"stored_session_id": outcome["stored_session_id"], "title": outcome["title"]}})


def _branch_idempotent_hit(existing_sid: str, session: dict, omit_messages: bool) -> dict:
    """The SAME result shape a fresh ``_branch_live`` returns for the existing child."""
    history = session.get("history") or []
    key = session.get("session_key") or ""
    response = {"session_id": existing_sid, "stored_session_id": key,
                "title": session.get("branch_title") or _branch_title_for(session),
                "parent": session.get("parent_session_id"), "message_count": len(history),
                "info": _fallback_session_info(session)}
    if (through := (session.get("branch_scope") or {}).get("through")) is not None:
        response["through_message_id"] = through
    if omit_messages:
        response["messages_omitted"] = True
    else:
        response["messages"] = _history_to_messages(history, profile_home=session.get("profile_home"))
    return response


def _branch_title_for(session: dict) -> str:
    """The child's persisted title from its stored row, best-effort."""
    with contextlib.suppress(Exception):
        with _session_db(session) as db:
            if db is not None:
                return db.get_session_title(session.get("session_key") or "") or ""
    return ""


def register(server) -> None:
    """Publish this module's helpers onto ``server`` (rebound to its globals)."""
    bind_module(globals(), server, skip=("_",))
