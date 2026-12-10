"""Assist service JSON-RPC handlers (OpenSpec ``assist-service``): ``assist.settings.*``,
``assist.triage``, ``assist.branch``, ``assist.merge_back``, ``assist.capture`` (+ ``.save``),
``assist.wiki.search``, ``assist.notes.*`` and ``assist.mindmap.*``. The logic lives in
``hermes_cli/assist``; the routed turn (``prompt.submit`` ``route``) in ``tui_gateway/assist_turn.py``.

Every handler is a long handler (off the reader thread). A handler that asks a model answers its
documented fallback when the model is late or wrong, never an error. ``session_id`` may be a live
runtime id or a stored session id.

Bodies are rebound onto server.py's globals (method_ctx.bind_module) and reference them bare.
"""

from __future__ import annotations

import threading

from .method_ctx import HandlerRegistry, bind_module

_registry = HandlerRegistry()
method = _registry.method
_profile_scoped = _registry.profile_scoped

_ASSIST_ERR = 5420
NOTE_CONFLICT_CODE = 4090
#: Model-only rows that open an ``assist.branch`` child: never drawn, always sent to the model.
_CONTEXT_ROW_FIELDS = ("display_kind", "display_metadata")
_BRANCH_KEY_TTL_S = 300.0
_branch_keys_lock = threading.Lock()  # guards the two dicts below; never held across I/O or a model call
_branch_keys: dict = {}
_branch_key_locks: dict = {}


def _assist_cfg() -> dict:
    cfg = _load_cfg()
    return cfg if isinstance(cfg, dict) else {}


def _assist_settings_payload(cfg: dict, *, refresh: bool = False) -> dict:
    from hermes_cli.assist import models, settings
    candidates = models.available_candidates(cfg, refresh=refresh)
    routes = models.resolve_routes(cfg, candidates, models._aux_default)
    return settings.settings_payload(cfg, candidates, can_judge=routes.can(models.JUDGE_TASK))


def _assist_target(rid, params: dict, key: str = "session_id"):
    """``(session, stored_key, error)`` for a live runtime id or a stored session id. A stored id gets a
    stub record that only names the profile whose store holds it."""
    sid = _str_param(params, key)
    if not sid:
        return None, "", _err(rid, 4006, f"{key} is required")
    session = _sessions.get(sid)
    if session is not None:
        return session, str(session.get("session_key") or sid), None
    from hermes_constants import get_hermes_home
    home = Path(get_hermes_home())
    launch = home.resolve() == Path(_hermes_home).resolve()
    return {"profile_home": None if launch else str(home), "_assist_stub": True}, sid, None


def _assist_chat(db, session: dict, key: str):
    """``(messages, title)`` of a chat as a person saw it, or ``(None, "")`` when it is not stored."""
    if session.get("_assist_stub"):
        if db.get_session(key) is None:
            return None, ""
        messages = db.get_resume_conversations(key)[1]
    else:
        messages = _branch_source_history(db, session, key)
    return messages, str(db.get_session_title(key) or "")


def _assist_read(rid, params: dict, key: str = "session_id"):
    """``(turns_source, title, session, stored_key, error)``: the chat's messages for a model helper."""
    session, stored, err = _assist_target(rid, params, key)
    if err is not None:
        return None, "", None, "", err
    with _session_db(session) as db:
        if db is None:
            return None, "", None, "", _db_unavailable_error(rid, code=5008)
        messages, title = _assist_chat(db, session, stored)
    if messages is None:
        return None, "", None, "", _err(rid, 4007, "session not found")
    return messages, title, session, stored, None


@method("assist.settings.get")
@_profile_scoped
def _(rid, params: dict) -> dict:
    try:
        return _ok(rid, _assist_settings_payload(_assist_cfg(), refresh=True))
    except Exception as e:  # RPC boundary: the client gets an error, the log the traceback
        logger.warning("assist.settings.get failed", exc_info=True)
        return _err(rid, _ASSIST_ERR, str(e))


@method("assist.settings.set")
@_profile_scoped
def _(rid, params: dict) -> dict:
    from hermes_cli.assist import models, settings
    from hermes_cli.config import is_managed
    if is_managed():
        return _err(rid, 4006, "managed install — configuration is read-only")
    try:
        updates = settings.validate_changes(params)
    except settings.SettingsError as e:
        return _err(rid, 4002, str(e))
    try:
        _write_config_keys(updates)
        models.forget_cache()
        return _ok(rid, _assist_settings_payload(_assist_cfg()))
    except Exception as e:  # RPC boundary: the client gets an error, the log the traceback
        logger.warning("assist.settings.set failed", exc_info=True)
        return _err(rid, _ASSIST_ERR, str(e))


@method("assist.triage")
@_profile_scoped
def _(rid, params: dict) -> dict:
    from hermes_cli.assist import models, transcript, triage
    messages, title, _session, _key, err = _assist_read(rid, params)
    if err is not None:
        return err
    want = [key for key in (params.get("want") or ["route", "drift"]) if key in ("route", "drift")]
    if not want:
        return _err(rid, 4002, 'want must name "route" and/or "drift"')
    routes = models.current_routes(_assist_cfg())
    return _ok(rid, triage.triage(
        str(params.get("text") or ""), want, attachments=_int_param(params, "attachments", 0),
        code_session=params.get("code_session") is True, turns=transcript.visible_turns(messages), title=title,
        quick_model=routes.quick, judge_model=routes.judge, can_judge=routes.can(models.JUDGE_TASK)))


def _assist_branch_origin(db, session: dict, key: str) -> dict:
    """Where the child row is made: the live parent's own values, else the stored parent row's."""
    home = session.get("profile_home")
    origin = {"profile_name": profile_name_for_home(home) or _current_profile_name(),
              "model": _session_default_route(session)[0]}
    if session.get("_assist_stub"):
        row = db.get_session(key) or {}
        return {**origin, "source": str(row.get("source") or "") or _session_source(None),
                "cwd": row.get("cwd") or None, "user_id": row.get("user_id"),
                "model": row.get("model") or origin["model"]}
    return {**origin, "source": _session_source(session),
            "cwd": None if _is_remote_launch_cwd(session) else _session_cwd(session),
            "user_id": _session_auth_user_id(session)}


def _assist_copy_scope(db, parent_key: str, child_key: str) -> None:
    """Give the child the parent's project scope (mode, project, roots). Best-effort: without it the
    child is a plain chat, as ``session.branch_whole`` children are."""
    try:
        scope = db.get_session_scope(parent_key)
        if not scope:
            return
        db.create_or_get_session_scope(
            child_key, mode=scope.get("mode"), project_id=scope.get("project_id"),
            project_name=scope.get("project_name"), allowed_roots=scope.get("allowed_roots"),
            scratch_dir=scope.get("scratch_dir"), creation_mode=scope.get("creation_mode"),
            idempotency_key=f"assist-branch:{child_key}")
    except Exception:
        logger.debug("assist.branch: parent scope not copied to %s", child_key, exc_info=True)


def _assist_branch_claim(idem_key: str):
    """The per-key lock that makes a retried ``assist.branch`` wait for the first attempt."""
    with _branch_keys_lock:
        now = time.time()
        for stale in [k for k, (_parent, _result, ts) in _branch_keys.items() if now - ts > _BRANCH_KEY_TTL_S]:
            _branch_keys.pop(stale, None)
            _branch_key_locks.pop(stale, None)
        return _branch_key_locks.setdefault(idem_key, threading.Lock())


def _assist_branch_make(rid, params: dict) -> dict:
    from hermes_cli.assist import branching, models, transcript
    messages, parent_title, session, parent_key, err = _assist_read(rid, params)
    if err is not None:
        return err
    turns = transcript.visible_turns(messages)
    if not turns:
        return _err(rid, 4008, "nothing to branch from — send a message first")
    routes = models.current_routes(_assist_cfg())
    notes = branching.branch_notes(
        turns, str(params.get("text") or ""), parent_title=parent_title, title=_str_param(params, "title"),
        route=routes.write, can_write=routes.can(models.WRITE_TASK))
    meta = {"model_only": True, "assist_context": True}
    rows = [{"role": "user", "content": notes["context_note"], "display_kind": "hidden", "display_metadata": dict(meta)},
            {"role": "assistant", "content": branching.CONTEXT_ACK, "display_kind": "hidden",
             "display_metadata": dict(meta)}]
    new_key = _new_session_key()
    with _session_db(session) as db:
        if db is None:
            return _db_unavailable_error(rid, code=5008)
        try:
            origin = _assist_branch_origin(db, session, parent_key)
            _persist_branch(db, new_key, parent_key, notes["title"], rows, source=origin["source"],
                            cwd=origin["cwd"], profile_name=origin["profile_name"], model=origin["model"],
                            copy_fields=_CONTEXT_ROW_FIELDS, compensate=True,
                            title_source="user" if _str_param(params, "title") else "derived",
                            user_id=origin["user_id"])
        except Exception as e:  # RPC boundary: the client gets an error, the log the traceback
            logger.warning("assist.branch could not store the child session", exc_info=True)
            return _err(rid, 5008, f"branch failed: {e}")
        _assist_copy_scope(db, parent_key, new_key)
    return _ok(rid, {"stored_session_id": new_key, "title": notes["title"], "summary": notes["summary"]})


@method("assist.branch")
@_profile_scoped
def _(rid, params: dict) -> dict:
    idem_key = _str_param(params, "idempotency_key")
    if not idem_key:
        return _assist_branch_make(rid, params)
    parent = _str_param(params, "session_id")
    with _assist_branch_claim(idem_key):
        with _branch_keys_lock:
            made = _branch_keys.get(idem_key)
        if made is not None:
            if made[0] != parent:
                return _err(rid, 4008, "idempotency_key already names a different branch")
            return _ok(rid, dict(made[1]))
        response = _assist_branch_make(rid, params)
        if "result" in response:
            with _branch_keys_lock:
                _branch_keys[idem_key] = (parent, dict(response["result"]), time.time())
        return response


@method("assist.merge_back")
@_profile_scoped
def _(rid, params: dict) -> dict:
    from hermes_cli.assist import branching, models, transcript
    messages, title, _session, _key, err = _assist_read(rid, params)
    if err is not None:
        return err
    routes = models.current_routes(_assist_cfg())
    return _ok(rid, {"text": branching.merge_back_text(
        transcript.visible_turns(messages), branch_title=title, route=routes.write,
        can_write=routes.can(models.WRITE_TASK))})


@method("assist.capture")
@_profile_scoped
def _(rid, params: dict) -> dict:
    from hermes_cli.assist import capture, models, transcript
    since = params.get("since_row_id")
    if since is not None and (type(since) is not int or since < 0):
        return _err(rid, 4002, "since_row_id must be a message row id")
    messages, title, _session, _key, err = _assist_read(rid, params)
    if err is not None:
        return err
    routes = models.current_routes(_assist_cfg())
    return _ok(rid, capture.capture(
        transcript.visible_turns(messages, after_row_id=since), title=title, route=routes.write,
        can_write=routes.can(models.WRITE_TASK)))


@method("assist.capture.save")
@_profile_scoped
def _(rid, params: dict) -> dict:
    from hermes_cli.assist import capture, settings
    session, key, err = _assist_target(rid, params)
    if err is not None:
        return err
    title = ""
    with contextlib.suppress(Exception), _session_db(session) as db:
        if db is not None:
            title = str(db.get_session_title(key) or "")
    cfg = _assist_cfg()
    try:
        return _ok(rid, capture.save(settings.wiki_root(cfg), settings.inbox_folder(cfg), params.get("items"),
                                     session_id=key, session_title=title))
    except capture.CaptureError as e:
        return _err(rid, 4004, str(e))
    except OSError as e:
        return _err(rid, 5008, f"could not write to the wiki inbox: {e.strerror or e}")


@method("assist.wiki.search")
@_profile_scoped
def _(rid, params: dict) -> dict:
    from hermes_cli.assist import settings, wiki
    try:
        return _ok(rid, {"hits": wiki.search(settings.wiki_root(_assist_cfg()), _str_param(params, "query"),
                                             _int_param(params, "limit", 8))})
    except wiki.WikiError as e:
        return _err(rid, 4004, str(e))


def _assist_notes(rid, params: dict, run):
    """Run a notes operation against the configured mind map folder; maps its refusals to RPC errors."""
    from hermes_cli.assist import mindmap, settings
    cfg = _assist_cfg()
    try:
        mindmap.check_kind(params.get("kind", mindmap.KIND))
        return _ok(rid, run(mindmap, settings.wiki_root(cfg), settings.mindmap_folder(cfg)))
    except mindmap.NoteConflict as conflict:
        return _err(rid, NOTE_CONFLICT_CODE, "the note changed since it was read",
                    {"content": conflict.content, "hash": conflict.hash})
    except mindmap.NoteError as e:
        return _err(rid, e.code, str(e))
    except OSError as e:
        return _err(rid, 5008, f"mind map storage failed: {e.strerror or e}")


@method("assist.notes.list")
@_profile_scoped
def _(rid, params: dict) -> dict:
    return _assist_notes(rid, params, lambda mm, root, folder: {"notes": mm.list_notes(root, folder)})


@method("assist.notes.get")
@_profile_scoped
def _(rid, params: dict) -> dict:
    return _assist_notes(rid, params, lambda mm, root, folder: mm.get_note(root, folder, params.get("name")))


@method("assist.notes.put")
@_profile_scoped
def _(rid, params: dict) -> dict:
    return _assist_notes(rid, params, lambda mm, root, folder: mm.put_note(
        root, folder, params.get("name"), params.get("content"), _str_param(params, "base_hash") or None))


@method("assist.notes.delete")
@_profile_scoped
def _(rid, params: dict) -> dict:
    def run(mm, root, folder):
        mm.delete_note(root, folder, params.get("name"))
        return {}
    return _assist_notes(rid, params, run)


def _assist_strings(value) -> list:
    return [str(item) for item in value if isinstance(item, str)][:60] if isinstance(value, list) else []


@method("assist.mindmap.expand")
@_profile_scoped
def _(rid, params: dict) -> dict:
    from hermes_cli.assist import mindmap, models, transcript
    chat = ""
    if _str_param(params, "session_id"):
        messages, _title, _session, _key, err = _assist_read(rid, params)
        if err is None:  # an unknown chat only loses the extra context
            chat = transcript.render(transcript.visible_turns(messages), max_chars=4000, per_turn=600)
    routes = models.current_routes(_assist_cfg())
    return _ok(rid, {"children": mindmap.expand(
        str(params.get("root") or ""), _assist_strings(params.get("path")), _assist_strings(params.get("siblings")),
        _assist_strings(params.get("children")), chat=chat, route=routes.write,
        can_write=routes.can(models.WRITE_TASK))})


@method("assist.mindmap.from_chat")
@_profile_scoped
def _(rid, params: dict) -> dict:
    from hermes_cli.assist import mindmap, models, transcript
    messages, title, _session, _key, err = _assist_read(rid, params)
    if err is not None:
        return err
    routes = models.current_routes(_assist_cfg())
    return _ok(rid, mindmap.from_chat(transcript.visible_turns(messages), title=title, route=routes.write,
                                      can_write=routes.can(models.WRITE_TASK)))


def register(server) -> None:
    bind_module(globals(), server, skip=("_",))
    # Model calls, provider inventory and wiki walks can each take seconds: keep them off the reader.
    server._LONG_HANDLERS = server._LONG_HANDLERS | _registry.names()
