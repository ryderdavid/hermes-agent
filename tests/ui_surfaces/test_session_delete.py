"""Deleting a session removes everything the surface feature kept for its conversation (docs/ui-surfaces.md
section 12): surfaces, their revisions, remembered request ids, submitted form answers, and canvas images."""

import pytest

from ui_surfaces import canvas_images
from ui_surfaces.store import SurfaceStore, conversation_id, downgrade

PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 32


def _count(db, table: str, where: str = "1 = 1") -> int:
    return db._read_all(f"SELECT COUNT(*) FROM {table} WHERE {where}", ())[0][0]


@pytest.fixture
def filled(db, tmp_path):
    """Two conversations with a card (an answered form), a canvas at revision 3, remembered request ids and
    a stored image each."""
    store = SurfaceStore(db)
    for key, card_id, canvas_id in (("chat", "s_aaaaaaaaaaa1", "s_aaaaaaaaaaa2"), ("other", "s_bbbbbbbbbbb1", "s_bbbbbbbbbbb2")):
        store.save(key, card_id, name="form", renderer="a2ui", renderer_version="1.0", catalog_id="c", title="Form",
                   fallback_text="f", actions=("submit",), payload={"messages": []}, status="waiting")
        store.set_status(key, card_id, "answered", payload={"messages": [], "answer": {
            "action": "submit", "context": {"email": f"owner@{key}.example"}, "answered_at": "2026-11-28T08:00:04Z"}})
        for label in ("one", "two", "three"):
            store.save(key, canvas_id, name="plan", renderer="canvas", renderer_version="1", catalog_id=None,
                       title="Plan", fallback_text=label, actions=(), payload={"document": {"schema": 1, "elements": []}})
        store.record_action(key, f"req-{key}", card_id, "submit", {"kind": "answer", "revision": 2})
        canvas_images.ImageStore(canvas_images.image_directory(tmp_path, key, canvas_id)).put(PNG)
    return store


def test_deleting_a_session_deletes_its_surfaces_revisions_request_ids_and_answers(db, filled, tmp_path):
    assert (_count(db, "ui_surfaces"), _count(db, "ui_surface_revisions"), _count(db, "ui_surface_actions")) == (4, 10, 2)

    assert db.delete_session("chat") is True

    assert filled.list_for("chat") == [] and filled.find_action("chat", "req-chat") is None
    assert _count(db, "ui_surfaces", "conversation_id = 'chat'") == 0
    assert _count(db, "ui_surface_revisions", "surface_id LIKE 's_aaaaaaaaaaa%'") == 0
    assert _count(db, "ui_surface_actions", "conversation_id = 'chat'") == 0
    assert "owner@chat.example" not in str(db._read_all("SELECT payload FROM ui_surface_revisions", ())[0:])
    # The other conversation keeps everything.
    assert len(filled.list_for("other")) == 2 and filled.find_action("other", "req-other") is not None
    assert (_count(db, "ui_surfaces"), _count(db, "ui_surface_revisions"), _count(db, "ui_surface_actions")) == (2, 5, 1)


def test_the_image_files_of_a_deleted_sessions_canvases_are_removed(db, filled, tmp_path):
    kept = canvas_images.image_directory(tmp_path, "other", "s_bbbbbbbbbbb2")
    gone = canvas_images.image_directory(tmp_path, "chat", "s_aaaaaaaaaaa2")
    assert any(gone.iterdir())
    db.delete_session("chat")

    noted = filled.deleted()
    assert sorted(noted) == [("s_aaaaaaaaaaa1", "chat"), ("s_aaaaaaaaaaa2", "chat")]
    removed = [canvas_images.remove_directory(tmp_path, conversation, surface_id) for surface_id, conversation in noted]
    filled.forget_deleted([surface_id for surface_id, _ in noted])

    assert removed == [False, True]  # the card had no files; the canvas's directory is gone
    assert not gone.exists() and not gone.parent.exists()
    assert any(kept.iterdir()) and filled.deleted() == []


def test_pruning_and_deleting_a_whole_compression_chain_do_the_same(db, filled):
    db.end_session("chat", "compression")
    db.create_session("chat-2", source="desktop", parent_session_id="chat")
    assert conversation_id(db, "chat-2") == "chat" and len(filled.list_for(conversation_id(db, "chat-2"))) == 2
    assert db.delete_sessions(["chat-2"], include_compression_chain=True) == 1
    assert _count(db, "ui_surfaces", "conversation_id = 'chat'") == 0

    db.end_session("other", "user_exit")
    db._execute_write(lambda conn: conn.execute(
        "UPDATE sessions SET started_at = started_at - 9999999, ended_at = ended_at - 9999999 WHERE id = 'other'"))
    assert db.prune_sessions(older_than_days=1) == 1
    assert (_count(db, "ui_surfaces"), _count(db, "ui_surface_revisions"), _count(db, "ui_surface_actions")) == (0, 0, 0)
    assert len(filled.deleted()) == 4


def test_removing_the_feature_tables_removes_the_trigger_too(db, filled):
    assert downgrade(db) == 0
    names = {row[0] for row in db._read_all("SELECT name FROM sqlite_master WHERE name LIKE 'ui_surface%'", ())}
    assert names == set()
    assert db.delete_session("chat") is True  # a session delete works with no trace of the feature left
