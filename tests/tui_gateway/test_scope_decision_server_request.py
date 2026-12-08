"""A ``scope_decision`` answered over the server→client request settles at once (hmy-4wjj).

The owner's "Bind project" tap answers the blocking ``scope_decision`` request with
``{request_id, decision, revision, chosen_project_id}``. The gateway used to read that answer
through ``_ask``, which keeps only a ``value`` string, so the decision was dropped and the tool
call waited for the request to expire (300 s by default) before failing closed.
"""

from __future__ import annotations

import threading
import time
from pathlib import Path

from agent.session_scope import canonical_path, get_session_scope
from agent.session_scope_confinement import get_scope_consent_manager
from hermes_cli import projects_db as pdb
from tui_gateway import server, server_requests


def _seed(tmp_path: Path, monkeypatch):
    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    (home / "config.yaml").write_text("desktop:\n  repo_scan_roots: []\n", encoding="utf-8")
    vb = tmp_path / "Code" / "VoiceBar"
    vb.mkdir(parents=True)
    with pdb.connect_closing(home / "projects.db") as conn:
        p_vb = pdb.create_project(conn, name="VoiceBar", folders=[str(vb)], primary_path=str(vb))
    return vb, p_vb


def _answer_like_the_app(decision: str, chosen_project_id: str | None):
    """A frame sink that answers each ``scope_decision`` the way the Android app does."""
    sent: list[dict] = []

    def write(frame: dict):
        sent.append(frame)
        params = frame.get("params") or {}
        if frame.get("method") != "scope_decision":
            return True
        result = {"request_id": params["request_id"], "decision": decision, "revision": params["revision"]}
        if chosen_project_id:
            result["chosen_project_id"] = chosen_project_id
        threading.Timer(0.05, server_requests.resolve_response,
                        args=({"jsonrpc": "2.0", "id": frame["id"], "result": result},)).start()
        return True

    return write, sent


def test_bind_answered_over_server_request_settles_without_waiting_for_expiry(tmp_path, monkeypatch):
    vb, p_vb = _seed(tmp_path, monkeypatch)
    monkeypatch.setattr(server, "_schedule_agent_build", lambda sid: None)
    monkeypatch.setattr(server, "_start_agent_build", lambda sid, session: None)
    created = server.handle_request({"jsonrpc": "2.0", "id": 1, "method": "session.create", "params": {}})
    assert "error" not in created, created
    sid = created["result"]["session_id"]
    stored = created["result"]["stored_session_id"]
    try:
        scope = get_session_scope(stored)
        assert scope is not None and scope.mode != "project"
        write, sent = _answer_like_the_app("bind", p_vb)
        monkeypatch.setattr(server_requests, "_write", write)
        monkeypatch.setattr(server_requests, "_answerable", lambda _sid: True)

        started = time.monotonic()
        outcome = get_scope_consent_manager().request_decision(
            scope,
            operation="read_file",
            access_mode="read",
            target_path=str(vb / "README.md"),
            destination_project_id=p_vb,
            destination_project_name="VoiceBar",
            destination_root=str(vb),
            timeout_seconds=5.0,
        )
        elapsed = time.monotonic() - started

        assert [f.get("method") for f in sent if f.get("method") == "scope_decision"] == ["scope_decision"]
        assert outcome.get("status") == "resolved", outcome
        assert outcome.get("decision") == "bind"
        assert outcome["scope"]["project_id"] == p_vb
        assert outcome["scope"]["allowed_roots"] == [canonical_path(vb)]
        # Settles on the answer, not on the request's expiry.
        assert elapsed < 2.0, elapsed
    finally:
        server.handle_request({"jsonrpc": "2.0", "id": 9, "method": "session.close", "params": {"session_id": sid}})


def test_deny_answered_over_server_request_settles_without_waiting_for_expiry(tmp_path, monkeypatch):
    vb, p_vb = _seed(tmp_path, monkeypatch)
    monkeypatch.setattr(server, "_schedule_agent_build", lambda sid: None)
    monkeypatch.setattr(server, "_start_agent_build", lambda sid, session: None)
    created = server.handle_request({"jsonrpc": "2.0", "id": 1, "method": "session.create", "params": {}})
    assert "error" not in created, created
    sid = created["result"]["session_id"]
    stored = created["result"]["stored_session_id"]
    try:
        scope = get_session_scope(stored)
        write, _sent = _answer_like_the_app("deny", None)
        monkeypatch.setattr(server_requests, "_write", write)
        monkeypatch.setattr(server_requests, "_answerable", lambda _sid: True)

        started = time.monotonic()
        outcome = get_scope_consent_manager().request_decision(
            scope,
            operation="read_file",
            access_mode="read",
            target_path=str(vb / "README.md"),
            destination_project_id=p_vb,
            destination_project_name="VoiceBar",
            destination_root=str(vb),
            timeout_seconds=5.0,
        )
        assert outcome.get("decision") == "deny"
        assert outcome.get("status") == "resolved", outcome
        assert time.monotonic() - started < 2.0
    finally:
        server.handle_request({"jsonrpc": "2.0", "id": 9, "method": "session.close", "params": {"session_id": sid}})


def test_bind_answered_by_rpc_releases_the_waiting_server_request(tmp_path, monkeypatch):
    """A card answered through ``scope.decision.respond`` (e.g. one restored after a reconnect) must not
    leave the tool call parked on the original server request until its timeout."""
    vb, p_vb = _seed(tmp_path, monkeypatch)
    monkeypatch.setattr(server, "_schedule_agent_build", lambda sid: None)
    monkeypatch.setattr(server, "_start_agent_build", lambda sid, session: None)
    created = server.handle_request({"jsonrpc": "2.0", "id": 1, "method": "session.create", "params": {}})
    assert "error" not in created, created
    sid = created["result"]["session_id"]
    stored = created["result"]["stored_session_id"]
    try:
        scope = get_session_scope(stored)
        responses: list[dict] = []

        def write(frame: dict):
            # The server request reaches the client, which answers by RPC instead of by response frame.
            params = frame.get("params") or {}
            if frame.get("method") == "scope_decision":
                def answer():
                    responses.append(server.handle_request({
                        "jsonrpc": "2.0", "id": 7, "method": "scope.decision.respond",
                        "params": {"session_id": sid, "request_id": params["request_id"], "decision": "bind",
                                   "revision": params["revision"], "chosen_project_id": p_vb},
                    }))
                threading.Timer(0.05, answer).start()
            return True

        monkeypatch.setattr(server_requests, "_write", write)
        monkeypatch.setattr(server_requests, "_answerable", lambda _sid: True)

        started = time.monotonic()
        outcome = get_scope_consent_manager().request_decision(
            scope,
            operation="read_file",
            access_mode="read",
            target_path=str(vb / "README.md"),
            destination_project_id=p_vb,
            destination_project_name="VoiceBar",
            destination_root=str(vb),
            timeout_seconds=5.0,
        )
        elapsed = time.monotonic() - started

        assert responses and "error" not in responses[0], responses
        assert outcome.get("status") == "resolved", outcome
        assert outcome.get("decision") == "bind"
        assert elapsed < 2.0, elapsed
        assert server_requests.open_requests(sid) == []
    finally:
        server.handle_request({"jsonrpc": "2.0", "id": 9, "method": "session.close", "params": {"session_id": sid}})


def test_resume_lists_a_pending_decision_once(tmp_path, monkeypatch):
    """The decision already replayed under its server request id is not listed again under its consent id."""
    from types import SimpleNamespace

    vb, p_vb = _seed(tmp_path, monkeypatch)
    monkeypatch.setattr(server, "_schedule_agent_build", lambda sid: None)
    monkeypatch.setattr(server, "_start_agent_build", lambda sid, session: None)
    created = server.handle_request({"jsonrpc": "2.0", "id": 1, "method": "session.create", "params": {}})
    assert "error" not in created, created
    sid = created["result"]["session_id"]
    stored = created["result"]["stored_session_id"]
    mgr = get_scope_consent_manager()
    req = mgr.create_request(
        get_session_scope(stored),
        operation="read_file",
        access_mode="read",
        target_path=str(vb / "README.md"),
        destination_project_id=p_vb,
        destination_project_name="VoiceBar",
        destination_root=str(vb),
        timeout_seconds=5.0,
    )
    try:
        server_snapshot = {"id": "srq-1", "method": "scope_decision",
                           "params": {"session_id": sid, **req.to_wire(runtime_session_id=sid)}}
        payload = {"open_requests": [server_snapshot]}
        server._attach_resume_scope(SimpleNamespace(target=stored, db=None), sid, server._sessions[sid], payload)
        assert [e["id"] for e in payload["open_requests"] if e["method"] == "scope_decision"] == ["srq-1"]

        # With no server request waiting (none was sent), the consent snapshot is still offered.
        payload = {"open_requests": []}
        server._attach_resume_scope(SimpleNamespace(target=stored, db=None), sid, server._sessions[sid], payload)
        assert [e["id"] for e in payload["open_requests"]] == [req.request_id]
    finally:
        mgr.cancel_for_session(stored, reason="test")
        server.handle_request({"jsonrpc": "2.0", "id": 9, "method": "session.close", "params": {"session_id": sid}})
