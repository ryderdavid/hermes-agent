"""Durable session scope persistence, legacy migration, and Quick Chat scratch tests (cbq)."""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from agent.session_scope import (
    ScopeRevisionConflictError,
    SessionScope,
    acquire_scratch_lease,
    canonical_path,
    classify_path_access,
    cleanup_session_scratch,
    ensure_session_scratch,
    register_session_scope,
    release_scratch_lease,
    retained_artifacts_dir,
)
from hermes_state import SessionDB


def test_durable_scope_create_idempotent_and_transition(tmp_path):
    db = SessionDB(db_path=tmp_path / "state.db")
    try:
        repo_a = tmp_path / "VoiceBar"
        repo_b = tmp_path / "HermesMaterial"
        repo_a.mkdir()
        repo_b.mkdir()

        scope1, created1 = db.create_or_get_session_scope(
            "sess-1",
            mode="project",
            project_id="p_voicebar",
            project_name="VoiceBar",
            allowed_roots=[str(repo_a)],
            creation_mode="project",
            idempotency_key="draft-key-1",
        )
        assert created1 is True
        assert scope1["session_id"] == "sess-1"
        assert scope1["project_id"] == "p_voicebar"
        assert scope1["revision"] == 1
        assert scope1["allowed_roots"] == [canonical_path(repo_a)]

        # Concurrent retry with same idempotency_key converges on the exact canonical session.
        scope2, created2 = db.create_or_get_session_scope(
            "sess-duplicate",
            mode="project",
            project_id="p_voicebar",
            project_name="VoiceBar",
            allowed_roots=[str(repo_a)],
            creation_mode="project",
            idempotency_key="draft-key-1",
        )
        assert created2 is False
        assert scope2["session_id"] == "sess-1"
        assert scope2["revision"] == 1

        # Create the sessions row and exercise an atomic project switch.
        db.create_session("sess-1", source="mobile", model="claude-opus")
        moved = db.transition_session_scope(
            "sess-1",
            mode="project",
            project_id="p_material",
            project_name="Hermes Material",
            allowed_roots=[str(repo_b)],
            expected_revision=1,
            cwd=str(repo_b),
            actor="owner",
            reason="move",
        )
        assert moved["scope"]["revision"] == 2
        assert moved["scope"]["project_id"] == "p_material"
        assert moved["scope"]["allowed_roots"] == [canonical_path(repo_b)]
        assert moved["transcript_event"] is not None
        assert moved["transcript_event"]["display_kind"] == "scope_transition"

        # Stale expected_revision is rejected atomically.
        with pytest.raises(ScopeRevisionConflictError):
            db.transition_session_scope(
                "sess-1",
                mode="unscoped",
                expected_revision=1,
                actor="owner",
                reason="move",
            )
    finally:
        db.close()


def test_legacy_session_without_scope_starts_unscoped_ambiguous(tmp_path):
    db = SessionDB(db_path=tmp_path / "state.db")
    try:
        legacy_dir = tmp_path / "legacy-cwd"
        legacy_dir.mkdir()
        db.create_session("legacy-1", source="mobile", model="gpt-5", cwd=str(legacy_dir))
        db.append_message("legacy-1", role="user", content="historic message")

        resolved = db.resolve_session_scope("legacy-1")
        assert resolved is not None
        assert resolved["mode"] == "unscoped"
        assert resolved["project_id"] is None
        assert resolved["revision"] == 0
        assert resolved["legacy_ambiguous"] is True
        assert resolved["allowed_roots"] == []

        # Transcript remains intact.
        msgs = db.get_messages("legacy-1")
        assert any(m["content"] == "historic message" for m in msgs)
    finally:
        db.close()


def test_quick_chat_lazy_scratch_isolation_retention_and_lease_cleanup(tmp_path, monkeypatch):
    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))

    scope_a = register_session_scope(
        SessionScope(session_id="qc-a", mode="quick_chat", creation_mode="quick_chat", profile_home=str(home))
    )
    scope_b = register_session_scope(
        SessionScope(session_id="qc-b", mode="quick_chat", creation_mode="quick_chat", profile_home=str(home))
    )

    # Text-only Quick Chat allocates no scratch directory.
    assert scope_a.scratch_dir is None
    assert not (home / "scratch").exists()

    # First file need allocates private 0700 scratch per session.
    scope_a, scratch_a = ensure_session_scratch(scope_a)
    scope_b, scratch_b = ensure_session_scratch(scope_b)
    assert scratch_a.is_dir() and scratch_b.is_dir()
    assert scratch_a != scratch_b

    csv_file = scratch_a / "metrics.csv"
    chart_file = scratch_a / "chart.png"
    csv_file.write_text("x,y\n1,2\n", encoding="utf-8")
    chart_file.write_bytes(b"\x89PNG\r\n\x1a\nchart")

    # Session A can access its own scratch; Session B is denied access to Session A's scratch.
    dec_a = classify_path_access(scope_a, str(csv_file))
    dec_b = classify_path_access(scope_b, str(csv_file))
    assert dec_a.allowed is True and dec_a.reason == "in_scratch"
    assert dec_b.allowed is False and dec_b.reason == "other_scratch" and dec_b.requires_consent is False

    # Active lease prevents reclamation.
    acquire_scratch_lease(str(scratch_a), "job-1")
    blocked = cleanup_session_scratch("qc-a", str(scratch_a), profile_home=str(home))
    assert blocked["removed"] is False and blocked["reason"] == "active_leases"
    assert csv_file.exists()

    # Release lease -> artifacts retained across archive, scratch reclaimed, retry is idempotent.
    release_scratch_lease(str(scratch_a), "job-1")
    cleaned = cleanup_session_scratch("qc-a", str(scratch_a), profile_home=str(home), retain_artifacts=True)
    assert cleaned["removed"] is True
    assert not scratch_a.exists()
    art_dir = retained_artifacts_dir("qc-a", str(home))
    assert (art_dir / "metrics.csv").read_text(encoding="utf-8") == "x,y\n1,2\n"
    assert (art_dir / "chart.png").read_bytes() == b"\x89PNG\r\n\x1a\nchart"

    # Re-running cleanup after restart/interruption is idempotent and preserves retained artifacts.
    retry = cleanup_session_scratch("qc-a", str(scratch_a), profile_home=str(home), retain_artifacts=True)
    assert retry["removed"] is False and retry["reason"] == "already_absent"
    assert (art_dir / "metrics.csv").exists()
