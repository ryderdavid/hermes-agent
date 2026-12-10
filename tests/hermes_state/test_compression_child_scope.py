"""A compression continuation keeps its parent's project scope (hermes-agent-4p5).

Before the fix the child got no ``session_scopes`` row, so ``resolve_session_scope`` synthesized
legacy unscoped state (project_id None, revision 0): file and terminal tools were denied mid-chat,
the cwd fell back to a fresh scratch dir, and the chat dropped out of its project's list.
"""

from __future__ import annotations

from agent.session_scope import canonical_path
from hermes_state import SessionDB


def _publish(db: SessionDB, parent: str, child: str) -> None:
    db.publish_compression_child(
        parent_session_id=parent, child_session_id=child, source="tui",
        messages=[{"role": "user", "content": "summary of the earlier conversation"}],
        require_compression_lease=False,
    )


def test_child_inherits_project_scope(tmp_path):
    db = SessionDB(db_path=tmp_path / "state.db")
    try:
        repo = tmp_path / "hermes-compose"
        repo.mkdir()
        scratch = tmp_path / "scratch" / "parent"
        db.create_session("parent", source="tui")
        db.create_or_get_session_scope(
            "parent", mode="project", project_id="p_a92a3b21", project_name="hermes-compose",
            allowed_roots=[str(repo)], scratch_dir=str(scratch), creation_mode="project",
            idempotency_key="draft-parent",
        )
        parent_scope = db.resolve_session_scope("parent")

        _publish(db, "parent", "child")

        child_scope = db.resolve_session_scope("child")
        assert child_scope["session_id"] == "child"
        assert child_scope["mode"] == "project"
        assert child_scope["project_id"] == "p_a92a3b21"
        assert child_scope["project_name"] == "hermes-compose"
        assert child_scope["allowed_roots"] == [canonical_path(repo)]
        assert child_scope["scratch_dir"] == canonical_path(scratch)
        assert child_scope["revision"] == parent_scope["revision"]
        assert child_scope["creation_mode"] == "project"
        # The idempotency key belongs to the original draft; it must stay unique to the parent.
        assert child_scope["idempotency_key"] is None
        assert db.get_session_scope_by_idempotency("draft-parent")["session_id"] == "parent"
    finally:
        db.close()


def test_child_of_a_legacy_session_stays_legacy(tmp_path):
    """No parent row: the child keeps the synthesized legacy answer instead of inventing a scope."""
    db = SessionDB(db_path=tmp_path / "state.db")
    try:
        db.create_session("parent", source="tui")
        _publish(db, "parent", "child")
        assert db.get_session_scope("child") is None
        assert db.resolve_session_scope("child")["mode"] == "unscoped"
    finally:
        db.close()


def test_scope_carries_across_two_compressions(tmp_path):
    db = SessionDB(db_path=tmp_path / "state.db")
    try:
        repo = tmp_path / "repo"
        repo.mkdir()
        db.create_session("root", source="tui")
        db.create_or_get_session_scope(
            "root", mode="project", project_id="p_x", project_name="x",
            allowed_roots=[str(repo)], creation_mode="project",
        )
        _publish(db, "root", "mid")
        _publish(db, "mid", "tip")
        assert db.resolve_session_scope("tip")["project_id"] == "p_x"
    finally:
        db.close()
