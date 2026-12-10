"""Session project scope RPCs, checked admission, scratch persistence, and owner consent transport.

Bodies are rebound onto server.py's globals at install time (``method_ctx.bind_module``),
so functions import non-server helpers lazily inside their bodies.
"""

from __future__ import annotations

from .method_ctx import HandlerRegistry, bind_module

_registry = HandlerRegistry()
method = _registry.method

SESSION_SCOPE_CAPABILITIES: tuple[str, ...] = ("session_scope.v1",)
SCOPE_CONFLICT_CODE = 4094


def _scope_obj_from_dict(
    data: dict,
    *,
    profile_home: str | None = None,
    owner_user_id: str | None = None,
):
    from agent.session_scope import SessionScope

    return SessionScope(
        session_id=str(data.get("session_id") or ""),
        mode=str(data.get("mode") or "unscoped"),
        project_id=data.get("project_id") or None,
        project_name=data.get("project_name") or None,
        allowed_roots=tuple(str(r) for r in (data.get("allowed_roots") or ()) if r),
        scratch_dir=data.get("scratch_dir") or None,
        revision=int(data.get("revision") or 0),
        creation_mode=str(data.get("creation_mode") or "standard"),
        legacy_ambiguous=bool(data.get("legacy_ambiguous")),
        profile_home=profile_home,
        owner_user_id=owner_user_id,
    )


def _project_roots_from_record(proj) -> list[str]:
    from agent.session_scope import canonical_path

    roots: list[str] = []
    if getattr(proj, "primary_path", None):
        roots.append(canonical_path(proj.primary_path))
    for folder in getattr(proj, "folders", ()) or ():
        if getattr(folder, "path", None):
            norm = canonical_path(folder.path)
            if norm not in roots:
                roots.append(norm)
    return roots


def _lookup_project_in_profile(
    profile_home: str | None,
    *,
    project_id: str | None = None,
    cwd: str | None = None,
) -> tuple[str | None, str | None, list[str], str | None]:
    """Resolve ``(project_id, project_name, allowed_roots, primary_path)`` from profile ``projects.db``."""
    from pathlib import Path
    from agent.session_scope import canonical_path
    from hermes_cli import projects_db as pdb
    from hermes_constants import get_hermes_home

    db_path = (Path(profile_home) if profile_home else get_hermes_home()) / "projects.db"
    if not db_path.exists():
        return None, None, [], None
    with pdb.connect_closing(db_path) as conn:
        proj = None
        if project_id:
            proj = pdb.get_project(conn, project_id)
        elif cwd:
            proj = pdb.project_for_path(conn, canonical_path(cwd))
        if proj is None:
            return None, None, [], None
        roots = _project_roots_from_record(proj)
        primary = roots[0] if roots else None
        return proj.id, proj.name, roots, primary


def _resolve_create_scope_intent(
    params: dict,
    explicit_cwd: str | None,
    profile_home: str | None,
) -> tuple[dict | None, tuple[int, str] | None]:
    """Compute initial scope intent from explicit client parameters only.

    Process cwd, discovery roots, and the global active project confer NO authority here.
    """
    from pathlib import Path
    from agent.session_scope import canonical_path

    req_project_id = str(params.get("project_id") or "").strip() or None
    req_scope_mode = str(params.get("scope_mode") or "").strip().lower() or None
    req_creation_mode = str(params.get("creation_mode") or "").strip().lower() or None
    client_cwd = str(params.get("cwd") or "").strip() or None
    cwd_explicit = params.get("cwd_explicit")

    if req_scope_mode == "quick_chat" or req_creation_mode == "quick_chat":
        if req_project_id:
            return None, (4002, "quick_chat cannot also specify project_id")
        return {
            "mode": "quick_chat",
            "project_id": None,
            "project_name": None,
            "allowed_roots": [],
            "creation_mode": "quick_chat",
        }, None

    if req_project_id:
        pid, pname, roots, primary = _lookup_project_in_profile(profile_home, project_id=req_project_id)
        if pid is None:
            if client_cwd:
                norm_cwd = canonical_path(client_cwd)
                return {
                    "mode": "project",
                    "project_id": req_project_id,
                    "project_name": None,
                    "allowed_roots": [norm_cwd],
                    "creation_mode": req_creation_mode or "project",
                    "primary_path": norm_cwd,
                }, None
            return None, (4007, f"unknown project_id: {req_project_id}")
        return {
            "mode": "project",
            "project_id": pid,
            "project_name": pname,
            "allowed_roots": roots,
            "creation_mode": req_creation_mode or "project",
            "primary_path": primary,
        }, None

    chosen_dir = explicit_cwd or (client_cwd if cwd_explicit is not False else None)
    if chosen_dir and req_scope_mode != "unscoped":
        pid, pname, roots, primary = _lookup_project_in_profile(profile_home, cwd=chosen_dir)
        if pid is not None:
            return {
                "mode": "project",
                "project_id": pid,
                "project_name": pname,
                "allowed_roots": roots,
                "creation_mode": req_creation_mode or "project",
                "primary_path": primary or canonical_path(chosen_dir),
            }, None
        if cwd_explicit is True or req_scope_mode == "project":
            norm_cwd = canonical_path(chosen_dir)
            return {
                "mode": "project",
                "project_id": None,
                "project_name": Path(norm_cwd).name or norm_cwd,
                "allowed_roots": [norm_cwd],
                "creation_mode": req_creation_mode or "project",
                "primary_path": norm_cwd,
            }, None

    return {
        "mode": "unscoped",
        "project_id": None,
        "project_name": None,
        "allowed_roots": [],
        "creation_mode": req_creation_mode or "standard",
    }, None


def _persist_create_scope(
    params: dict,
    session_key: str,
    intent: dict,
    *,
    profile_home: str | None,
    idempotency_key: str | None,
) -> tuple[dict | None, dict | None]:
    """Persist initial scope atomically; detect idempotent project conflicts before returning."""
    from agent.session_scope import SCOPE_PROTOCOL_VERSION

    fallback = {
        "session_id": session_key,
        "mode": intent["mode"],
        "project_id": intent.get("project_id"),
        "project_name": intent.get("project_name"),
        "allowed_roots": list(intent.get("allowed_roots") or []),
        "scratch_dir": None,
        "revision": 1,
        "creation_mode": intent.get("creation_mode") or "standard",
        "legacy_ambiguous": False,
        "protocol_version": SCOPE_PROTOCOL_VERSION,
    }
    try:
        import sqlite3
        with _profile_db(params, writer=True) as db:
            if db is None:
                return fallback, None
            scope_dict, created = db.create_or_get_session_scope(
                session_key,
                mode=intent["mode"],
                project_id=intent.get("project_id"),
                project_name=intent.get("project_name"),
                allowed_roots=intent.get("allowed_roots"),
                creation_mode=intent.get("creation_mode") or "standard",
                idempotency_key=idempotency_key,
            )
    except (sqlite3.Error, OSError, RuntimeError, ValueError):
        return fallback, None

    if not created and idempotency_key:
        req_pid = intent.get("project_id")
        if req_pid and scope_dict.get("project_id") and req_pid != scope_dict.get("project_id"):
            return None, {
                "reason": "idempotency_scope_conflict",
                "stored_session_id": scope_dict["session_id"],
                "scope": scope_dict,
            }
    return scope_dict, None


def _bind_live_session_scope(sid: str, session: dict, scope_dict: dict):
    from agent.session_scope import register_session_scope

    session["scope"] = dict(scope_dict)
    obj = _scope_obj_from_dict(
        scope_dict,
        profile_home=session.get("profile_home"),
        owner_user_id=session.get("auth_user_id"),
    )
    register_session_scope(obj, task_id=sid)
    return obj


def _session_scope_wire(session: dict | None) -> dict | None:
    from agent.session_scope import SCOPE_PROTOCOL_VERSION, get_session_scope

    if not isinstance(session, dict):
        return None
    raw = session.get("scope")
    if isinstance(raw, dict) and raw.get("session_id"):
        return {
            "session_id": str(raw["session_id"]),
            "mode": str(raw.get("mode") or "unscoped"),
            "project_id": raw.get("project_id") or None,
            "project_name": raw.get("project_name") or None,
            "allowed_roots": list(raw.get("allowed_roots") or []),
            "scratch_dir": raw.get("scratch_dir") or None,
            "revision": int(raw.get("revision") or 0),
            "creation_mode": str(raw.get("creation_mode") or "standard"),
            "legacy_ambiguous": bool(raw.get("legacy_ambiguous")),
            "protocol_version": int(raw.get("protocol_version") or SCOPE_PROTOCOL_VERSION),
        }
    key = str(session.get("session_key") or "")
    if not key:
        return None
    live = get_session_scope(key)
    return live.to_wire() if live is not None else None


def _validate_admission_scope(rid, session: dict, params: dict) -> dict | None:
    """Verify client's expected scope revision / project / mode before accepting a turn or attachment."""
    exp_rev = params.get("expected_scope_revision")
    exp_pid = params.get("expected_project_id")
    exp_mode = params.get("expected_scope_mode")
    if exp_rev is None and exp_pid is None and exp_mode is None:
        return None
    current = _session_scope_wire(session)
    if current is None:
        return _err(
            rid,
            SCOPE_CONFLICT_CODE,
            "Session has no acknowledged project scope.",
            {"reason": "scope_missing", "stored_session_id": session.get("session_key")},
        )
    if exp_rev is not None and int(exp_rev) != int(current["revision"]):
        return _err(
            rid,
            SCOPE_CONFLICT_CODE,
            f"Stale scope revision: expected {exp_rev}, current {current['revision']}",
            {
                "reason": "scope_revision_mismatch",
                "stored_session_id": current["session_id"],
                "expected_revision": int(exp_rev),
                "actual_revision": int(current["revision"]),
                "scope": current,
            },
        )
    if exp_pid is not None and (str(exp_pid).strip() or None) != (current.get("project_id") or None):
        return _err(
            rid,
            SCOPE_CONFLICT_CODE,
            "Session project binding does not match expected project_id.",
            {
                "reason": "scope_project_mismatch",
                "stored_session_id": current["session_id"],
                "expected_project_id": exp_pid,
                "actual_project_id": current.get("project_id"),
                "scope": current,
            },
        )
    if exp_mode is not None and str(exp_mode).strip().lower() != str(current.get("mode") or "").lower():
        return _err(
            rid,
            SCOPE_CONFLICT_CODE,
            "Session scope mode does not match expected scope_mode.",
            {
                "reason": "scope_mode_mismatch",
                "stored_session_id": current["session_id"],
                "expected_scope_mode": exp_mode,
                "actual_scope_mode": current.get("mode"),
                "scope": current,
            },
        )
    return None


def _ensure_lazy_scratch_for_session(session: dict):
    """Allocate private per-session scratch lazily for unscoped / Quick Chat file operations."""
    from agent.session_scope import ensure_session_scratch

    wire = _session_scope_wire(session)
    if wire is None or wire.get("mode") == "project":
        return None
    obj = _scope_obj_from_dict(
        wire,
        profile_home=session.get("profile_home"),
        owner_user_id=session.get("auth_user_id"),
    )
    updated, scratch_path = ensure_session_scratch(obj)
    session["scope"] = updated.to_wire()
    return scratch_path


def _persist_scratch_to_db(session_id: str, scratch_dir: str, profile_home: str | None) -> None:
    import contextlib

    params = {"profile": profile_name_for_home(profile_home)} if profile_home else {}
    with contextlib.suppress(Exception):
        with _profile_db(params, writer=True) as db:
            if db is not None:
                db.update_session_scratch(session_id, scratch_dir)


def _apply_scope_transition_for_session(
    stored_key: str,
    *,
    params: dict,
    mode: str,
    project_id: str | None,
    project_name: str | None,
    allowed_roots: list[str],
    target_cwd: str | None,
    branch: str | None,
    repo_root: str | None,
    expected_revision: int | None,
    actor: str,
    reason: str,
) -> dict:
    """Commit an owner-authorized scope change, fence old work, and notify live sessions."""
    import contextlib
    from agent.session_scope import register_session_scope
    from agent.session_scope_confinement import get_scope_consent_manager

    with _sessions_lock:
        live_matches = [
            (sid, sess)
            for sid, sess in list(_sessions.items())
            if sess.get("session_key") == stored_key
        ]

    get_scope_consent_manager().cancel_for_session(stored_key, reason=reason)

    with _profile_db(params, writer=True) as db:
        if db is None:
            raise RuntimeError("Session database unavailable")
        result = db.transition_session_scope(
            stored_key,
            mode=mode,
            project_id=project_id,
            project_name=project_name,
            allowed_roots=allowed_roots,
            expected_revision=expected_revision,
            cwd=target_cwd,
            git_branch=branch,
            git_repo_root=repo_root,
            actor=actor,
            reason=reason,
            emit_transcript_event=True,
        )

    new_scope_wire = _session_scope_wire({"scope": result["scope"]}) or result["scope"]
    for live_sid, live in live_matches:
        _bind_live_session_scope(live_sid, live, new_scope_wire)
        if target_cwd:
            with contextlib.suppress(Exception):
                _set_session_cwd(live, target_cwd)
        info = _cwd_info(live, target_cwd or live.get("cwd") or "", branch=branch)
        info["scope"] = new_scope_wire
        _emit("session.info", live_sid, info)

    if not live_matches:
        home = str(_profile_home(params.get("profile"))) if params.get("profile") else None
        register_session_scope(_scope_obj_from_dict(new_scope_wire, profile_home=home))

    return {"scope": new_scope_wire, "transcript_event": result["transcript_event"]}


def _emit_scope_decision_via_gateway(req) -> dict | None:
    """Deliver a blocking ``scope_decision`` server→client request to the owning live session."""
    with _sessions_lock:
        live_sid = next(
            (sid for sid, sess in list(_sessions.items()) if sess.get("session_key") == req.stored_session_id),
            None,
        )
    if not live_sid:
        return None
    from tui_gateway import server_requests

    payload = req.to_wire(runtime_session_id=live_sid)
    try:
        # The answer is the structured ScopeDecisionResult dict. ``_ask`` keeps only a ``value`` string,
        # which dropped the decision and left the tool waiting for the request to expire (hmy-4wjj).
        answer = server_requests.send("scope_decision", live_sid, payload,
                                      timeout=max(1.0, req.expires_at - time.time()))
        if isinstance(answer, dict) and answer.get("decision"):
            return {
                "decision": answer.get("decision"),
                "chosen_project_id": answer.get("chosen_project_id"),
                "revision": answer.get("revision", req.revision),
                "session_id": req.stored_session_id,
                "owner_user_id": req.owner_user_id,
                "profile_home": req.profile_home,
            }
    except (OSError, RuntimeError, ValueError, TimeoutError):
        return None
    return None


def _handle_consent_transition(req, decision: str, chosen_project_id: str | None) -> dict:
    """Atomically commit a ``bind`` or ``switch`` authorized via the consent card."""
    from pathlib import Path
    from agent.session_scope import canonical_path

    params = {"profile": profile_name_for_home(req.profile_home)} if req.profile_home else {}
    target_pid = chosen_project_id or req.destination_project_id
    pid, pname, roots, primary = _lookup_project_in_profile(
        req.profile_home,
        project_id=target_pid,
        cwd=req.destination_root or req.target_path,
    )
    if pid is None and req.destination_root:
        roots = [canonical_path(req.destination_root)]
        primary = roots[0]
        pname = req.destination_project_name or Path(primary).name
    target_cwd = primary or req.destination_root or req.target_path
    branch = git_probe.branch(target_cwd) if target_cwd else None
    repo_root = git_probe.common_repo_root(target_cwd) if target_cwd else None
    return _apply_scope_transition_for_session(
        req.stored_session_id,
        params=params,
        mode="project",
        project_id=pid,
        project_name=pname,
        allowed_roots=roots,
        target_cwd=target_cwd,
        branch=branch,
        repo_root=repo_root,
        expected_revision=req.revision,
        actor="owner",
        reason=decision,
    )


def _log_scope_decision(req, outcome: dict) -> None:
    """One INFO line per settled scope decision: its request id, the decision, the outcome and the time from
    the request to its settlement (a bind includes its transition), so a slow bind can be measured
    (hermes-agent-dc5.39). No paths, project names or prompt text."""
    import logging
    import time

    ms = max(0, round((time.time() - req.created_at) * 1000))
    logging.getLogger("tui_gateway.methods_scope").info(
        "scope decision request_id=%s operation=%s decision=%s outcome=%s reason=%s ms=%d",
        req.request_id, req.operation, outcome.get("decision") or "-", outcome.get("status") or "-",
        outcome.get("reason") or "-", ms,
    )


def _install_scope_runtime_hooks() -> None:
    from agent.session_scope import set_scratch_persist_hook
    from agent.session_scope_confinement import get_scope_consent_manager

    set_scratch_persist_hook(_persist_scratch_to_db)
    mgr = get_scope_consent_manager()
    mgr.set_emitter(_emit_scope_decision_via_gateway)
    mgr.set_transition_handler(_handle_consent_transition)
    mgr.set_decision_listener(_log_scope_decision)


@method("scope.get")
@_registry.profile_scoped
def _(rid, params: dict) -> dict:
    """Return the canonical scope, revision, and open consent requests for a session."""
    from agent.session_scope import get_session_scope
    from agent.session_scope_confinement import get_scope_consent_manager

    sid = str(params.get("session_id") or "").strip()
    stored_key = str(params.get("stored_session_id") or "").strip()
    if sid and not stored_key:
        with _sessions_lock:
            sess = _sessions.get(sid)
            if sess is not None:
                stored_key = str(sess.get("session_key") or "")
    if not stored_key:
        return _err(rid, 4007, "session_id or stored_session_id required")
    with _profile_db(params) as db:
        scope_dict = db.resolve_session_scope(stored_key) if db is not None else None
    if scope_dict is None:
        live = get_session_scope(stored_key)
        if live is None:
            return _err(rid, 4007, "session scope not found")
        scope_dict = live.to_wire()
    return _ok(
        rid,
        {
            "stored_session_id": stored_key,
            "scope": _session_scope_wire({"scope": scope_dict}) or scope_dict,
            "open_requests": get_scope_consent_manager().open_requests_for_session(stored_key),
        },
    )


@method("scope.decision.respond")
@_registry.profile_scoped
def _(rid, params: dict) -> dict:
    """Submit an explicit authenticated owner decision for a pending scope request."""
    from agent.session_scope import ScopeRevisionConflictError
    from agent.session_scope_confinement import get_scope_consent_manager

    request_id = str(params.get("request_id") or "").strip()
    decision = str(params.get("decision") or "").strip().lower()
    if not request_id or not decision:
        return _err(rid, 4002, "request_id and decision required")
    stored_key = str(params.get("stored_session_id") or "").strip() or None
    sid = str(params.get("session_id") or "").strip() or None
    if sid and not stored_key:
        with _sessions_lock:
            sess = _sessions.get(sid)
            if sess is not None:
                stored_key = str(sess.get("session_key") or "") or None
    profile_home = str(_profile_home(params.get("profile"))) if params.get("profile") else None
    owner_user_id = _transport_auth_user_id(current_transport())
    try:
        outcome = get_scope_consent_manager().respond(
            request_id,
            decision=decision,
            session_id=stored_key or sid,
            revision=params.get("revision"),
            owner_user_id=owner_user_id,
            profile_home=profile_home,
            chosen_project_id=params.get("chosen_project_id"),
        )
    except ScopeRevisionConflictError as exc:
        return _err(rid, SCOPE_CONFLICT_CODE, str(exc), exc.details)
    except (ValueError, RuntimeError, OSError) as exc:
        details = getattr(exc, "details", None)
        return _err(rid, 4002, str(exc), details)
    # Answered by RPC rather than over its server request: withdraw that request so the tool call
    # blocked on it resumes now instead of at the request's timeout (hmy-4wjj).
    from tui_gateway import server_requests

    server_requests.cancel_matching("scope_decision", "request_id", request_id, reason="answered")
    return _ok(rid, outcome)


def _sess_nowait_scoped(params: dict, rid):
    """Resolve session via ``_sess_nowait`` and check expected scope revision/project in one step."""
    session, err = _sess_nowait(params, rid)
    if err:
        return None, err
    if (scope_err := _validate_admission_scope(rid, session, params)) is not None:
        return None, scope_err
    return session, None


def _prepare_create_scope(rid, params: dict, key: str, explicit_cwd, session_cwd, profile_home, idem_key):
    """Resolve and persist scope for ``_create_session``; returns ``(key, explicit_cwd, session_cwd, scope_dict, err)``."""
    home_str = str(profile_home) if profile_home is not None else None
    scope_intent, scope_err = _resolve_create_scope_intent(params, explicit_cwd, home_str)
    if scope_err is not None:
        return key, explicit_cwd, session_cwd, None, _err(rid, scope_err[0], scope_err[1])
    if scope_intent.get("primary_path"):
        session_cwd = scope_intent["primary_path"]
        explicit_cwd = scope_intent["primary_path"]
    scope_dict, scope_conflict = _persist_create_scope(
        params, key, scope_intent, profile_home=home_str, idempotency_key=idem_key
    )
    if scope_conflict is not None:
        return key, explicit_cwd, session_cwd, None, _err(rid, SCOPE_CONFLICT_CODE, "Idempotent session.create scope conflict", scope_conflict)
    if scope_dict is not None and scope_dict.get("session_id"):
        key = str(scope_dict["session_id"])
    return key, explicit_cwd, session_cwd, scope_dict, None


def _check_idempotent_create_scope(rid, session: dict, params: dict):
    """Return a 4094 error if an idempotent create retry requests a conflicting project_id."""
    scope_wire = _session_scope_wire(session)
    req_pid = str(params.get("project_id") or "").strip() or None
    if req_pid and scope_wire and scope_wire.get("project_id") and req_pid != scope_wire.get("project_id"):
        return None, _err(
            rid,
            SCOPE_CONFLICT_CODE,
            "Idempotent session.create conflicts with existing project binding",
            {"reason": "idempotency_scope_conflict", "stored_session_id": session["session_key"], "scope": scope_wire},
        )
    return scope_wire, None


def _attach_resume_scope(ctx, sid: str, session: dict, payload: dict) -> None:
    """Hydrate durable scope + open consent requests onto a ``session.resume`` payload."""
    import contextlib
    from agent.session_scope_confinement import get_scope_consent_manager

    payload["stored_session_id"] = ctx.target
    scope_wire = _session_scope_wire(session)
    if scope_wire is None and ctx.db is not None:
        with contextlib.suppress(Exception):
            resolved = ctx.db.resolve_session_scope(ctx.target)
            if resolved is not None:
                _bind_live_session_scope(sid, session, resolved)
                scope_wire = _session_scope_wire(session)
    if scope_wire is not None:
        payload["scope"] = scope_wire
        if isinstance(payload.get("info"), dict):
            payload["info"]["scope"] = scope_wire
    scope_open = get_scope_consent_manager().open_requests_for_session(ctx.target)
    if scope_open:
        existing_open = list(payload.get("open_requests") or [])
        # A decision still waiting on its server request is already replayed under that request's id; a
        # second entry keyed by the consent id would draw a duplicate card whose answer no request awaits.
        replayed = {
            str((entry.get("params") or {}).get("request_id") or "")
            for entry in existing_open
            if isinstance(entry, dict) and entry.get("method") == "scope_decision"
        }
        for req_wire in scope_open:
            if req_wire["request_id"] in replayed:
                continue
            existing_open.append({
                "id": req_wire["request_id"],
                "method": "scope_decision",
                "params": {**req_wire, "session_id": sid},
            })
        payload["open_requests"] = existing_open


def _handle_workspace_move(rid, params: dict) -> dict:
    """Implementation of ``session.workspace.move`` with atomic scope transition & transcript event."""
    from agent.session_scope import ScopeRevisionConflictError, canonical_path
    from hermes_constants import translate_cwd_for_wsl_backend

    if not (target := _str_param(params, "session_key")):
        return _err(rid, 4007, "session_key required")
    raw = _str_param(params, "cwd")
    req_project_id = _str_param(params, "project_id") or None
    req_scope_mode = _str_param(params, "scope_mode").lower() or None
    expected_rev = params.get("expected_scope_revision")
    if not raw and not req_project_id and req_scope_mode != "unscoped":
        return _err(rid, 4016, "cwd or project_id required")
    with _sessions_lock:
        live = next((sess for sess in list(_sessions.values()) if sess.get("session_key") == target), None)
    home = live.get("profile_home") if live is not None else _profile_home(params.get("profile"))
    home_str = str(home) if home is not None else None

    if req_scope_mode == "unscoped":
        target_cwd = raw or (live.get("cwd") if live is not None else "") or ""
        branch, root = None, None
        pid, pname, allowed_roots, next_mode = None, None, [], "unscoped"
    else:
        pid, pname, allowed_roots, primary = _lookup_project_in_profile(
            home_str, project_id=req_project_id, cwd=raw or None
        )
        raw_effective = raw or (primary or "")
        if not raw_effective:
            return _err(rid, 4007, f"unknown project_id: {req_project_id}")
        try:
            target_cwd = _workspace_cwd(home, translate_cwd_for_wsl_backend(raw_effective))
        except ValueError:
            return _err(rid, 4017, f"working directory does not exist: {raw_effective}")
        branch, root = git_probe.branch(target_cwd), git_probe.common_repo_root(target_cwd)
        if pid is None:
            pid, pname, allowed_roots, _ = _lookup_project_in_profile(home_str, cwd=target_cwd)
        if not allowed_roots:
            allowed_roots = [canonical_path(target_cwd)]
        next_mode = "project"

    with _profile_db(params, writer=True) as db:
        if db is None:
            return _db_unavailable_error(rid, code=5007)
        if not db.get_session(target) and not db.get_session_scope(target) and live is None:
            return _err(rid, 4007, "session not found")
    try:
        transition = _apply_scope_transition_for_session(
            target,
            params=params,
            mode=next_mode,
            project_id=pid,
            project_name=pname,
            allowed_roots=allowed_roots,
            target_cwd=target_cwd or None,
            branch=branch,
            repo_root=root,
            expected_revision=expected_rev,
            actor="owner",
            reason="move",
        )
    except ScopeRevisionConflictError as exc:
        return _err(rid, SCOPE_CONFLICT_CODE, str(exc), exc.details)
    except ValueError as exc:
        return _err(rid, 4017, str(exc))
    except (OSError, RuntimeError) as exc:
        return _err(rid, 5007, f"move failed: {exc}")
    return _ok(
        rid,
        {
            "cwd": target_cwd,
            "branch": branch,
            "git_repo_root": root,
            "stored_session_id": target,
            "scope": transition["scope"],
            "transcript_event": transition["transcript_event"],
        },
    )


def register(server) -> None:
    """Publish scope helpers and RPC handlers onto ``server``."""
    bind_module(globals(), server, skip=("_",))
    server._install_scope_runtime_hooks()
