"""MockStudio for shared clients (docs/ui-surfaces.md, part "Mock"; openspec mock-studio): the ``ui_mock``
toolset decision, the gateway halves of ``mock_render`` and ``mock_edit``, the owner's own changes
(``ui.mock.waive``, ``ui.mock.unwaive``, ``ui.mock.targets``), and the ``ui.mock.refused`` event. The logic
lives in ``ui_surfaces/mock*.py``; this module resolves the live session, its viewers, its database and its
working folder, and publishes.

A mock revision is announced as ``ui.surface.snapshot`` (its tree is small), carrying ``resolved`` and
``removed_mids`` when the edit closed comments or removed parts."""

import contextlib
import threading

from .method_ctx import HandlerRegistry, bind_module

_registry = HandlerRegistry()
method = _registry.method

MOCK_TOOLSET = "ui_mock"
MOCK_CAPABILITY = "ui.mock"
# Session-record key: host notes (an owner's waiver) the next turn reads in front of its message.
_MOCK_NOTES = "_mock_host_notes"
_MOCK_OWNER_MESSAGES = 50
_mock_lock = threading.Lock()
_mock_state: dict = {"worker": None}


# ── the toolset ───────────────────────────────────────────────────────────────────────────────

def _mock_toolset_offered(sid: str) -> bool:
    """Whether a viewer of *sid* draws renderer ``mock`` (it advertised ``ui.mock``)."""
    from ui_surfaces import capabilities, mock
    return capabilities.viewer_support(_surface_viewers(sid), mock.RENDERER, mock.VERSION).can_draw


# ── reads ─────────────────────────────────────────────────────────────────────────────────────

def _mock_envelope(session: dict, store, conversation: str, surface) -> dict:
    """A mock's wire envelope: the stored revision plus what is derived when read (its comments, the next
    comment number, its posters)."""
    from ui_surfaces import mock_comments
    envelope = surface.envelope()
    envelope["payload"] = {
        **surface.payload, "comments": mock_comments.comments(store, conversation, surface.surface_id),
        "next_comment": mock_comments.next_number(store, conversation, surface.surface_id),
        **_mock_poster_refs(session, surface)}
    return envelope


def _mock_poster_worker():
    """The process's poster worker (headless Chromium over the bundled Studio page), made on first use."""
    from ui_surfaces import mock_posters
    with _mock_lock:
        if _mock_state["worker"] is None:
            bundle = mock_posters.BUNDLE_DIR if mock_posters.BUNDLE_DIR.is_dir() else None
            _mock_state["worker"] = mock_posters.PosterWorker(mock_posters.default_renderer(), bundle)
        return _mock_state["worker"]


def _mock_poster_cache(session: dict):
    """The poster cache under the home of the session's profile."""
    from hermes_constants import get_hermes_home
    from ui_surfaces import mock_posters
    with _session_home_scope(session):
        return mock_posters.PosterCache(mock_posters.poster_directory(get_hermes_home()))


def _mock_poster_refs(session: dict, surface) -> dict:
    """``posters`` (references to cached PNGs) and ``poster_status`` (ready, pending, unavailable) of a
    mock's envelope. While a poster is missing the card shows the mock's fallback text."""
    return _mock_poster_worker().refs(surface.payload, _mock_poster_cache(session))


def _mock_owner_texts(db, transcript: str) -> list:
    """The owner's own recent messages in this chat: the platforms they named (MS4a rule 1)."""
    with contextlib.suppress(Exception):
        rows = [m for m in db.get_messages(transcript) if m.get("role") == "user" and not m.get("display_kind")]
        return [m.get("content") for m in rows[-_MOCK_OWNER_MESSAGES:] if isinstance(m.get("content"), str)]
    return []


def _mock_project(session: dict):
    from pathlib import Path
    cwd = str(session.get("cwd") or "")
    return Path(cwd) if cwd else None


# ── publishing ────────────────────────────────────────────────────────────────────────────────

def _mock_publish(sid: str, envelope: dict, outcome) -> None:
    payload = {"surface": envelope}
    if outcome.resolved:
        payload["resolved"] = outcome.resolved
    if outcome.removed_mids:
        payload["removed_mids"] = outcome.removed_mids
    _emit("ui.surface.snapshot", sid, payload)


def _mock_refused(sid: str, refused, *, name: str = "", surface_id: str | None = None) -> None:
    """A render or edit refused by the lint rules: the Studio's findings sheet (and its waive action) learns
    of it. Nothing else is sent for a refused call."""
    if refused.code != "lint_failed":
        return
    _emit("ui.mock.refused", sid, {"name": name, **({"surface_id": surface_id} if surface_id else {}),
                                   "failures": refused.data.get("failures", [])})


def _mock_after_store(sid: str, session: dict, surface) -> None:
    """A revision was stored: the poster worker renders its missing posters in the background, then the
    session's clients get ``ui.mock.posters``."""
    worker, cache = _mock_poster_worker(), _mock_poster_cache(session)

    def done(_made: list) -> None:
        _emit("ui.mock.posters", sid, {"surface_id": surface.surface_id, "revision": surface.revision,
                                        **worker.refs(surface.payload, cache)})
    worker.submit(surface.payload, cache, done)


# ── the tools' gateway halves ─────────────────────────────────────────────────────────────────

def _mock_refuse_local_turn(sid: str, session: dict, tool: str, tool_call_id: str | None) -> None:
    from agent.inference_locality import agent_is_local
    from ui_surfaces import diagnostics, mock_service, service
    if not agent_is_local(session.get("agent")):
        return
    if tool_call_id:
        session.setdefault(_TEXT_ONLY_PENDING, set()).add((tool, tool_call_id))  # methods_surfaces
    diagnostics.log("render_refused", session_id=sid, renderer="mock", reason="local_model")
    raise mock_service.MockRefused("local_model", service.LOCAL_MODEL_REFUSAL)


def _mock_session(tool: str, tool_call_id: str | None):
    from ui_surfaces import mock_service
    sid, session = _surface_tool_session()  # methods_surfaces
    if session is None:
        raise mock_service.MockRefused("no_session", "This chat cannot show a mock. Describe the screen in text.")
    _mock_refuse_local_turn(sid, session, tool, tool_call_id)
    return sid, session


def _mock_result(session: dict, outcome, *, verb: str) -> dict:
    from ui_surfaces import capabilities, mock, mock_targets
    surface, payload = outcome.surface, outcome.surface.payload
    draws = capabilities.viewer_support(_session_live_transports(session), mock.RENDERER, mock.VERSION).can_draw
    targets = mock_targets.Targets(payload.get("targets") or [], payload.get("targets_source") or "default")
    note = "The user's app is drawing it." if draws else (
        "No attached app can draw it: the user sees only your text and the fallback text.")
    out = {"surface_id": surface.surface_id, "name": surface.name, "revision": surface.revision,
           "pack": payload.get("pack"), "targets": targets.targets, "targets_source": targets.source,
           "viewer_can_draw": draws,
           "message": f"Mock {surface.name} {verb}; it is at revision {surface.revision} ({targets.describe()}). {note}"}
    for key in ("changed_mids", "added_mids", "removed_mids", "resolved"):
        if value := getattr(outcome, key):
            out[key] = value
    if waivers := payload.get("waivers"):
        out["waived_by_owner"] = [w["rule"] for w in waivers]
    return out


def _mock_tool_render(args: dict, tool_call_id: str | None) -> dict:
    """``mock_render`` for the session whose turn is calling: check, lint, store, send the snapshot."""
    from ui_surfaces import mock_service
    sid, session = _mock_session("mock_render", tool_call_id)
    with _surface_store(session) as (db, store, conversation, transcript):
        if db is None:
            raise mock_service.MockRefused("storage_unavailable", "The mock could not be stored. Describe it in text.")
        try:
            outcome = mock_service.render(db, transcript, args, tool_call_id=tool_call_id, session_id=sid,
                                          project=_mock_project(session), owner_texts=_mock_owner_texts(db, transcript))
        except mock_service.MockRefused as refused:
            _mock_refused(sid, refused, name=str(args.get("name") or ""))
            raise
        envelope = _mock_envelope(session, store, conversation, outcome.surface)
    _mock_publish(sid, envelope, outcome)
    _mock_after_store(sid, session, outcome.surface)
    return _mock_result(session, outcome, verb=f"created ({outcome.surface.surface_id})")


def _mock_tool_edit(args: dict, tool_call_id: str | None) -> dict:
    """``mock_edit`` for the session whose turn is calling: patch, lint, store, send the snapshot."""
    from ui_surfaces import mock_service
    sid, session = _mock_session("mock_edit", tool_call_id)
    with _surface_store(session) as (db, store, conversation, transcript):
        if db is None:
            raise mock_service.MockRefused("storage_unavailable", "The mock could not be stored. Describe it in text.")
        try:
            outcome, exported = mock_service.edit(db, transcript, args, session_id=sid,
                                                  exporter=lambda surface: _mock_export(session, surface))
        except mock_service.MockRefused as refused:
            existing = store.find_by_name(conversation, str(args.get("name") or "")) if args.get("name") else None
            _mock_refused(sid, refused, name=str(args.get("name") or ""),
                          surface_id=args.get("surface_id") or (existing.surface_id if existing else None))
            raise
        if outcome.new_revision or outcome.resolved:
            outcome = _mock_reannotate(db, transcript, outcome)
            envelope = _mock_envelope(session, store, conversation, outcome.surface)
    if outcome.new_revision or outcome.resolved:
        _mock_publish(sid, envelope, outcome)
    if outcome.new_revision:
        _mock_after_store(sid, session, outcome.surface)
    verb = (f"edited ({len(outcome.ops)} operations applied)" if outcome.new_revision
            else f"unchanged, {len(outcome.resolved)} comments closed" if outcome.resolved else "unchanged")
    result = _mock_result(session, outcome, verb=verb)
    if exported is not None:
        result.update(exported)
    return result


def _mock_reannotate(db, transcript: str, outcome):
    from dataclasses import replace
    from ui_surfaces import service
    return replace(outcome, surface=service.annotate_row(db, transcript, outcome.surface)) if outcome.new_revision else outcome


def _mock_export(session: dict, surface) -> dict:
    """``mock_edit`` ``export``: the standalone HTML file of the mock's current revision, under the home of the
    session's profile; the model sends the returned ``media`` line."""
    from hermes_constants import get_hermes_home
    from ui_surfaces import mock_export
    with _session_home_scope(session):
        home = get_hermes_home()
    done = mock_export.export(surface, home)
    return {**done, "export_hint": "Send the media line, alone on its line, to deliver the file."}


# ── the owner's own changes ───────────────────────────────────────────────────────────────────

def _mock_owner_call(rid, params: dict, change):
    """Run *change* ``(db, transcript, sid)`` for the session of a host request; publish a stored revision."""
    from ui_surfaces import mock_service
    session, err = _sess_nowait(params, rid)
    if err is not None:
        return err
    sid = params.get("session_id", "")
    with _surface_store(session) as (db, store, conversation, transcript):
        if db is None:
            return _surface_unavailable(rid)
        try:
            outcome, extra = change(db, transcript, sid)
        except mock_service.MockRefused as refused:
            return _err(rid, 4000 if refused.code not in ("unknown_surface", "no_refused_attempt") else 4004,
                        refused.message, {"reason": refused.code, **refused.data})
        envelope = None
        if outcome is not None and outcome.new_revision:
            from dataclasses import replace
            from ui_surfaces import service
            outcome = replace(outcome, surface=service.annotate_row(db, transcript, outcome.surface))
            envelope = _mock_envelope(session, store, conversation, outcome.surface)
    if envelope is not None:
        _mock_publish(sid, envelope, outcome)
        _mock_after_store(sid, session, outcome.surface)
    return _ok(rid, {**({"revision": outcome.surface.revision, "surface_id": outcome.surface.surface_id}
                        if outcome is not None else {}), **extra})


@method("ui.mock.waive")
def _(rid, params: dict) -> dict:
    """The owner waives one lint rule for one mock, with a reason (MS3b). Sent only by the app on the owner's
    connection: neither mock tool has a waiver field. The model's next turn is told."""
    from ui_surfaces import mock_service
    session = _sessions.get(params.get("session_id", ""))

    def change(db, transcript, sid):
        done = mock_service.waive(db, transcript, surface_id=_str_param(params, "surface_id") or None,
                                  name=_str_param(params, "name") or None, rule=_str_param(params, "rule"),
                                  reason=params.get("reason") if isinstance(params.get("reason"), str) else "",
                                  session_id=sid)
        if not done["stored"]:
            return None, {"stored": False, "failures": done["failures"]}
        outcome = done["outcome"]
        if session is not None:
            session.setdefault(_MOCK_NOTES, []).append(mock_service.waiver_note(outcome.surface, done["waiver"]))
        return outcome, {"stored": True}
    return _mock_owner_call(rid, params, change)


@method("ui.mock.unwaive")
def _(rid, params: dict) -> dict:
    """The owner removes a waiver; the next edit lints that rule again."""
    from ui_surfaces import mock_service
    return _mock_owner_call(rid, params, lambda db, transcript, sid: (mock_service.unwaive(
        db, transcript, surface_id=_str_param(params, "surface_id"), rule=_str_param(params, "rule"),
        session_id=sid), {}))


@method("ui.mock.targets")
def _(rid, params: dict) -> dict:
    """The owner keeps a platform set for a mock from the Studio (MS4a rule 1): stored on its next revision."""
    from ui_surfaces import mock_service
    return _mock_owner_call(rid, params, lambda db, transcript, sid: (mock_service.set_targets(
        db, transcript, surface_id=_str_param(params, "surface_id"), targets=params.get("targets"),
        session_id=sid), {}))


@method("ui.mock.poster.get")
def _(rid, params: dict) -> dict:
    """The PNG of one poster of a mock of this session, by the reference its envelope listed."""
    import base64
    from ui_surfaces import mock_posters, mock_service
    session, err = _sess_nowait(params, rid)
    if err is not None:
        return err
    surface_id, pid = _str_param(params, "surface_id"), _str_param(params, "poster_id")
    with _surface_store(session) as (_db, store, conversation, _transcript):
        if store is None:
            return _surface_unavailable(rid)
        surface = store.get(conversation, surface_id)
    if not mock_service.is_mock(surface):
        return _err(rid, 4004, "no such mock in this session", {"reason": "unknown_surface"})
    known = {job.poster_id for job in mock_posters.jobs_for(surface.payload, _mock_poster_worker().bundle)}
    data = _mock_poster_cache(session).get(pid) if pid in known else None
    if data is None:
        return _err(rid, 4004, "that poster is not available", {"reason": "poster_unavailable"})
    return _ok(rid, {"poster_id": pid, "content_type": "image/png", "bytes": len(data),
                     "data_base64": base64.b64encode(data).decode("ascii")})


def _mock_host_notes(session: dict) -> list:
    """Host notes waiting for the next turn, removed from the session (``_surface_context_note``)."""
    return list(session.pop(_MOCK_NOTES, None) or ())


def register(server) -> None:
    from ui_surfaces import runtime
    bind_module(globals(), server, skip=("_",))
    runtime.bind_mock(server._mock_tool_render, server._mock_tool_edit)
