"""Gateway RPC tests for session scope, checked admission, move, and discovery policy (cbq, 9oa)."""

from __future__ import annotations

import base64
from pathlib import Path

from agent.session_scope import canonical_path, clear_session_scope
from hermes_cli import projects_db as pdb
from tui_gateway import server


def _seed_profile(tmp_path: Path, monkeypatch):
    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    (home / "config.yaml").write_text("desktop:\n  repo_scan_roots: []\n", encoding="utf-8")
    vb = tmp_path / "Code" / "VoiceBar"
    hm = tmp_path / "Code" / "HermesMaterial"
    vb.mkdir(parents=True)
    hm.mkdir(parents=True)
    with pdb.connect_closing(home / "projects.db") as conn:
        p_vb = pdb.create_project(conn, name="VoiceBar", folders=[str(vb)], primary_path=str(vb))
        p_hm = pdb.create_project(conn, name="Hermes Material", folders=[str(hm)], primary_path=str(hm))
    return home, vb, hm, p_vb, p_hm


def test_session_create_checked_admission_move_and_discovery_policy(tmp_path, monkeypatch):
    _home, vb, hm, p_vb, p_hm = _seed_profile(tmp_path, monkeypatch)
    # Prevent background AIAgent build thread during unit RPC test.
    monkeypatch.setattr(server, "_schedule_agent_build", lambda sid: None)
    monkeypatch.setattr(server, "_start_agent_build", lambda sid, session: None)

    created = server.handle_request({
        "jsonrpc": "2.0",
        "id": 1,
        "method": "session.create",
        "params": {
            "project_id": p_vb,
            "cwd": str(vb),
            "cwd_explicit": True,
            "idempotency_key": "draft-voicebar-1",
        },
    })
    assert "error" not in created, created
    res = created["result"]
    sid = res["session_id"]
    stored_id = res["stored_session_id"]
    assert res["scope"]["project_id"] == p_vb
    assert res["scope"]["revision"] == 1
    assert res["scope"]["allowed_roots"] == [canonical_path(vb)]

    try:
        # Conflicting idempotent create with a different project_id is refused with 4094!
        conflict = server.handle_request({
            "jsonrpc": "2.0",
            "id": 2,
            "method": "session.create",
            "params": {
                "project_id": p_hm,
                "cwd": str(hm),
                "cwd_explicit": True,
                "idempotency_key": "draft-voicebar-1",
            },
        })
        assert conflict["error"]["code"] == 4094

        # Checked admission rejects stale revision or mismatched project_id BEFORE admitting work.
        stale_submit = server.handle_request({
            "jsonrpc": "2.0",
            "id": 3,
            "method": "prompt.submit",
            "params": {
                "session_id": sid,
                "text": "audit the app",
                "expected_scope_revision": 99,
                "expected_project_id": p_vb,
            },
        })
        assert stale_submit["error"]["code"] == 4094
        assert stale_submit["error"]["data"]["scope"]["revision"] == 1

        wrong_proj_attach = server.handle_request({
            "jsonrpc": "2.0",
            "id": 4,
            "method": "file.attach",
            "params": {
                "session_id": sid,
                "name": "note.txt",
                "data_url": "data:text/plain;base64," + base64.b64encode(b"hi").decode(),
                "expected_scope_revision": 1,
                "expected_project_id": p_hm,
            },
        })
        assert wrong_proj_attach["error"]["code"] == 4094

        # Owner move updates canonical stored session, bumps revision, and scope.get reads it back.
        moved = server.handle_request({
            "jsonrpc": "2.0",
            "id": 5,
            "method": "session.workspace.move",
            "params": {
                "session_key": stored_id,
                "project_id": p_hm,
                "cwd": str(hm),
                "expected_scope_revision": 1,
            },
        })
        assert "error" not in moved, moved
        assert moved["result"]["stored_session_id"] == stored_id
        assert moved["result"]["scope"]["project_id"] == p_hm
        assert moved["result"]["scope"]["revision"] == 2

        readback = server.handle_request({
            "jsonrpc": "2.0",
            "id": 6,
            "method": "scope.get",
            "params": {"stored_session_id": stored_id},
        })
        assert "error" not in readback
        assert readback["result"]["scope"]["project_id"] == p_hm
        assert readback["result"]["scope"]["revision"] == 2

        # Quick Chat stays projectless and lazily allocates scratch only when attaching a file.
        qc = server.handle_request({
            "jsonrpc": "2.0",
            "id": 7,
            "method": "session.create",
            "params": {"scope_mode": "quick_chat", "creation_mode": "quick_chat"},
        })
        assert "error" not in qc, qc
        qc_sid = qc["result"]["session_id"]
        assert qc["result"]["scope"]["mode"] == "quick_chat"
        assert qc["result"]["scope"]["scratch_dir"] is None

        qc_attach = server.handle_request({
            "jsonrpc": "2.0",
            "id": 8,
            "method": "file.attach",
            "params": {
                "session_id": qc_sid,
                "name": "data.csv",
                "data_url": "data:text/csv;base64," + base64.b64encode(b"a,b\n1,2\n").decode(),
                "expected_scope_revision": 1,
                "expected_scope_mode": "quick_chat",
            },
        })
        assert "error" not in qc_attach, qc_attach
        assert qc_attach["result"]["attached"] is True
        assert qc_attach["result"]["scope"]["scratch_dir"] is not None
        assert qc_attach["result"]["scope"]["mode"] == "quick_chat"

        # Project folders discovery policy RPCs expose desktop.repo_scan_roots without granting chat access.
        set_pol = server.handle_request({
            "jsonrpc": "2.0",
            "id": 9,
            "method": "projects.discovery_policy.set",
            "params": {"enabled": True, "roots": [str(tmp_path / "Code")]},
        })
        assert "error" not in set_pol, set_pol
        assert set_pol["result"]["discovery_policy"]["roots"] == [str(tmp_path / "Code")]

        get_pol = server.handle_request({
            "jsonrpc": "2.0",
            "id": 10,
            "method": "projects.discovery_policy.get",
            "params": {},
        })
        assert get_pol["result"]["discovery_policy"]["roots"] == [str(tmp_path / "Code")]
    finally:
        clear_session_scope(stored_id)
        with server._sessions_lock:
            server._sessions.pop(sid, None)
