"""The owner's numbered comments on a mock (openspec mock-studio MS6, MS7; tasks 2.13): recorded open, never
reused, closed only by a listed number, and gone with their session (store schema 3)."""

import pytest

from ui_surfaces import mock_comments
from ui_surfaces.store import SurfaceStore, downgrade


def _mock(store, conversation="chat", name="threads"):
    return store.save(conversation, store.reserve_id(conversation, name), name=name, renderer="mock",
                      renderer_version="1", catalog_id=None, title="Threads", fallback_text="f", actions=(),
                      payload={"pack": "android-m3e", "tree": [], "rules": []})


def test_comments_are_recorded_open_and_numbers_are_never_reused(db):
    store = SurfaceStore(db)
    surface = _mock(store)
    assert mock_comments.record(store, "chat", surface.surface_id, [(1, "row_1", "A"), (2, "row_2", "B")]) == 2
    assert mock_comments.record(store, "chat", surface.surface_id, [(2, "row_9", "again"), (3, "row_3", "C")]) == 1
    assert [c["n"] for c in mock_comments.comments(store, "chat", surface.surface_id)] == [1, 2, 3]
    assert mock_comments.comments(store, "chat", surface.surface_id)[1]["element_id"] == "row_2"  # a retry changes nothing
    closed = mock_comments.resolve(store, "chat", surface.surface_id, [{"n": 2, "reply": "Done."}])
    assert closed == [{"n": 2, "reply": "Done."}] and mock_comments.open_numbers(store, "chat", surface.surface_id) == [1, 3]
    assert mock_comments.next_number(store, "chat", surface.surface_id) == 4  # a reopened comment gets 4


def test_only_open_numbers_can_be_resolved_and_the_refusal_names_them(db):
    store = SurfaceStore(db)
    surface = _mock(store)
    mock_comments.record(store, "chat", surface.surface_id, [(1, "row_1", "A")])
    mock_comments.resolve(store, "chat", surface.surface_id, [{"n": 1, "reply": "Done."}])
    mock_comments.record(store, "chat", surface.surface_id, [(2, "row_2", "B")])
    with pytest.raises(mock_comments.CommentRefused) as caught:
        mock_comments.check_resolves(store, "chat", surface.surface_id, [1, 9])
    assert caught.value.data == {"unknown": [1, 9], "open_comments": [2]}


def test_comments_of_another_conversation_are_invisible(db):
    store = SurfaceStore(db)
    surface = _mock(store)
    assert mock_comments.record(store, "other", surface.surface_id, [(1, "row_1", "A")]) == 0
    assert mock_comments.comments(store, "other", surface.surface_id) == []


def test_a_deleted_session_takes_its_comments_and_a_downgrade_drops_the_table(db):
    store = SurfaceStore(db)
    surface = _mock(store, "other")
    mock_comments.record(store, "other", surface.surface_id, [(1, "row_1", "A")])
    assert db.delete_session("other") is True
    assert db._read_all("SELECT COUNT(*) FROM ui_mock_comments", ())[0][0] == 0
    assert downgrade(db, 2) == 2
    assert not db._read_all("SELECT name FROM sqlite_master WHERE name = 'ui_mock_comments'", ())
    assert _mock(store).revision == 1  # the next write migrates up again
