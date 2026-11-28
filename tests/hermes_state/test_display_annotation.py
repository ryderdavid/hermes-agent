"""``SessionDB.set_message_display`` / ``tool_result_row_ids``: row-addressed display annotation that is
scoped to the caller's conversation and never rewrites what a model reads."""

import pytest

from hermes_state import SessionDB


@pytest.fixture
def db(tmp_path):
    store = SessionDB(db_path=tmp_path / "state.db")
    for session_id in ("chat", "other"):
        store.create_session(session_id, source="desktop")
        store.append_message(session_id, "user", f"hello from {session_id}")
        store.append_message(session_id, "assistant", "", tool_calls=[
            {"id": f"call_{session_id}", "type": "function", "function": {"name": "ui_render", "arguments": "{}"}}])
        store.append_message(session_id, "tool", '{"ok": true}', tool_name="ui_render",
                             tool_call_id=f"call_{session_id}")
    yield store
    store.close()


def _row(db, session_id: str, row_id: int) -> dict:
    return next(m for m in db.get_messages(session_id) if m["id"] == row_id)


def test_annotation_sets_kind_and_metadata_and_leaves_the_row_alone(db):
    (row_id,) = db.tool_result_row_ids("chat", "call_chat")

    assert db.set_message_display("chat", row_id, display_kind="ui_surface",
                                  display_metadata={"surface_id": "s_000000000001", "revision": 1})

    row = _row(db, "chat", row_id)
    assert (row["role"], row["content"], row["tool_call_id"]) == ("tool", '{"ok": true}', "call_chat")
    assert row["display_kind"] == "ui_surface"
    assert row["display_metadata"] == {"surface_id": "s_000000000001", "revision": 1}


def test_a_later_annotation_merges_and_keeps_keys_another_writer_stored(db):
    (row_id,) = db.tool_result_row_ids("chat", "call_chat")
    db.set_message_display("chat", row_id, display_kind="ui_surface", display_metadata={"revision": 1, "title": "A"})
    db.set_message_reaction("chat", row_id, "👍")

    db.set_message_display("chat", row_id, display_kind="ui_surface", display_metadata={"revision": 2, "title": None})

    metadata = _row(db, "chat", row_id)["display_metadata"]
    assert metadata["revision"] == 2 and "title" not in metadata
    assert [r["emoji"] for r in metadata[db.REACTIONS_METADATA_KEY]] == ["👍"]


def test_a_row_of_another_conversation_is_refused_and_untouched(db):
    (foreign,) = db.tool_result_row_ids("other", "call_other")

    assert db.set_message_display("chat", foreign, display_kind="ui_surface", display_metadata={"x": 1}) is False
    assert db.tool_result_row_ids("chat", "call_other") == []
    assert "display_kind" not in _row(db, "other", foreign) or _row(db, "other", foreign)["display_kind"] is None


def test_unknown_rows_and_empty_arguments_change_nothing(db):
    assert db.set_message_display("chat", 999_999, display_kind="ui_surface") is False
    assert db.set_message_display("", 1, display_kind="ui_surface") is False
    assert db.set_message_display("chat", 1, display_kind="") is False
    assert db.tool_result_row_ids("chat", "") == []


def test_repeating_the_same_annotation_does_not_touch_the_transcript_revision(db):
    (row_id,) = db.tool_result_row_ids("chat", "call_chat")
    metadata = {"surface_id": "s_000000000001", "revision": 1}
    db.set_message_display("chat", row_id, display_kind="ui_surface", display_metadata=metadata)
    revision = db.conversation_revision("chat")

    assert db.set_message_display("chat", row_id, display_kind="ui_surface", display_metadata=metadata)
    assert db.conversation_revision("chat") == revision

    db.set_message_display("chat", row_id, display_kind="ui_surface", display_metadata={**metadata, "revision": 2})
    assert db.conversation_revision("chat") != revision


def test_a_reused_call_id_names_only_the_rows_of_the_tools_asked_for(db):
    """A provider that hands out one call id twice must not let a surface's anchor land on another tool's row."""
    db.append_message("chat", "assistant", "", tool_calls=[
        {"id": "call_chat", "type": "function", "function": {"name": "terminal", "arguments": "{}"}}])
    other = db.append_message("chat", "tool", "secret terminal output", tool_name="terminal", tool_call_id="call_chat")

    every = db.tool_result_row_ids("chat", "call_chat")
    surface_only = db.tool_result_row_ids("chat", "call_chat", ("ui_render", "ui_ask", "canvas_edit"))

    assert other in every and len(every) == 2
    assert surface_only == [every[0]] and other not in surface_only
    assert db.tool_result_row_ids("chat", "call_chat", ("canvas_edit",)) == []
