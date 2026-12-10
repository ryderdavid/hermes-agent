"""``SessionDB.merge_message_display_metadata``: a metadata-only merge (a tool row's purpose label) that
keeps the row's ``display_kind`` and other writers' keys, and stays inside the named conversation."""

import pytest

from hermes_state import SessionDB


@pytest.fixture
def db(tmp_path):
    store = SessionDB(db_path=tmp_path / "state.db")
    for session_id in ("chat", "other"):
        store.create_session(session_id, source="desktop")
        store.append_message(session_id, "assistant", "", tool_calls=[
            {"id": "call_1", "type": "function", "function": {"name": "terminal", "arguments": "{}"}}])
        store.append_message(session_id, "tool", '{"exit_code": 0}', tool_name="terminal", tool_call_id="call_1")
    yield store
    store.close()


def _row(db, session_id, row_id):
    return next(m for m in db.get_messages(session_id) if m["id"] == row_id)


def test_merge_keeps_kind_and_other_keys(db):
    (row_id,) = db.tool_result_row_ids("chat", "call_1")
    db.set_message_display("chat", row_id, display_kind="ui_surface", display_metadata={"surface_id": "s1"})

    assert db.merge_message_display_metadata("chat", row_id, {"tool_activity": {"purpose": "Running tests"}})

    row = _row(db, "chat", row_id)
    assert row["display_kind"] == "ui_surface"
    assert row["display_metadata"] == {"surface_id": "s1", "tool_activity": {"purpose": "Running tests"}}
    assert row["content"] == '{"exit_code": 0}'


def test_merge_refuses_another_conversations_row(db):
    (other_row,) = db.tool_result_row_ids("other", "call_1")
    assert not db.merge_message_display_metadata("chat", other_row, {"tool_activity": {"purpose": "X-ing"}})
    assert not _row(db, "other", other_row).get("display_metadata")
