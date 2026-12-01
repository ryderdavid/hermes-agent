"""A chat's own ``kanban_create`` links the card to that chat, durably and exactly once (hmy-sjz.4).

The link (``chat_origin``) comes only from the dispatcher-injected session id, inside the creating
transaction. A model-supplied ``session_id``, a Kanban worker's own card, an unpersisted session and an
idempotent retry never add or move a link.
"""
import json
from pathlib import Path

import pytest

from hermes_state import SessionDB


@pytest.fixture
def board(tmp_path, monkeypatch):
    from hermes_cli import kanban_db as kb
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    monkeypatch.setenv("HERMES_KANBAN_HOME", str(tmp_path))
    monkeypatch.delenv("HERMES_KANBAN_TASK", raising=False)
    monkeypatch.delenv("HERMES_KANBAN_DB", raising=False)
    kb.init_db()
    state = SessionDB(db_path=tmp_path / "state.db")
    for sid in ("chat-a", "chat-b"):
        state.create_session(sid, source="tui")
    state.close()
    return tmp_path


def _create(chat=None, **args):
    """``kanban_create`` as the dispatcher runs it for ``chat``'s agent (``kw['session_id']``)."""
    from tools import kanban_tools as kt
    kw = {"session_id": chat} if chat is not None else {}
    result = json.loads(kt._handle_create({"title": "card", "assignee": "default", **args}, **kw))
    assert result.get("ok"), result
    return result["task_id"]


def _origins(task_id):
    from hermes_cli import kanban_db_connect as kbc
    with kbc.connect_closing() as conn:
        return [json.loads(r[0]) for r in conn.execute(
            "SELECT payload FROM task_events WHERE task_id=? AND kind='chat_origin' ORDER BY id", (task_id,))]


def test_chat_create_links_the_creating_session_and_profile(board):
    task = _create("chat-a")
    assert _origins(task) == [{"session_id": "chat-a", "home": str(Path(board).resolve())}]


def test_model_supplied_session_never_names_the_chat(board):
    from hermes_cli import kanban_db as kb, kanban_db_connect as kbc
    # The model points the legacy provenance override at another chat: the board column follows it,
    # the chat link does not.
    task = _create("chat-a", session_id="chat-b")
    with kbc.connect_closing() as conn:
        assert kb.get_task(conn, task).session_id == "chat-b"
    assert [o["session_id"] for o in _origins(task)] == ["chat-a"]
    # With no dispatcher session at all, a model-supplied one links nothing.
    assert _origins(_create(session_id="chat-b")) == []


def test_unpersisted_session_links_nothing(board):
    assert _origins(_create("phantom")) == []


def test_retry_with_the_same_idempotency_key_links_once(board):
    first = _create("chat-a", idempotency_key="retry-1")
    again = _create("chat-a", idempotency_key="retry-1")
    # Another chat replaying the key gets the existing card but never claims it.
    other = _create("chat-b", idempotency_key="retry-1")
    assert first == again == other
    assert [o["session_id"] for o in _origins(first)] == ["chat-a"]


def test_kanban_worker_cards_are_not_chat_launched(board, monkeypatch):
    from hermes_cli import kanban_db as kb, kanban_db_connect as kbc
    with kbc.connect_closing() as conn:
        owner = kb.create_task(conn, title="owner", assignee="default", session_id="chat-a")
    monkeypatch.setenv("HERMES_KANBAN_TASK", owner)
    child = _create("chat-a")
    assert _origins(child) == []
    with kbc.connect_closing() as conn:
        # The inherited board provenance is unchanged; it is just not a chat link.
        assert kb.get_task(conn, child).session_id == "chat-a"


def test_link_lands_in_the_creating_transaction(board, monkeypatch):
    from hermes_cli import kanban_chat_threads, kanban_db_connect as kbc

    def fail(*_a, **_k):
        raise RuntimeError("link write failed")
    monkeypatch.setattr(kanban_chat_threads, "record_chat_origin", fail)
    from tools import kanban_tools as kt
    result = json.loads(kt._handle_create({"title": "atomic", "assignee": "default"}, session_id="chat-a"))
    assert "error" in result
    with kbc.connect_closing() as conn:
        # No card without its link: the create rolled back with it.
        assert conn.execute("SELECT COUNT(*) FROM tasks WHERE title='atomic'").fetchone()[0] == 0


def test_linked_tasks_read_only_the_first_origin_for_this_home(board):
    from hermes_cli import kanban_chat_threads as threads, kanban_db as kb, kanban_db_connect as kbc
    mine, theirs = _create("chat-a"), _create("chat-b")
    home = str(Path(board).resolve())
    with kbc.connect_closing() as conn:
        # A later origin row for an existing card (never written by the tool) does not move it.
        with kb.write_txn(conn):
            kb._append_event(conn, theirs, threads.CHAT_ORIGIN, {"session_id": "chat-a", "home": home})
            # Another profile's chat with the same session id sees nothing of this home's cards.
            kb._append_event(conn, mine, threads.CHAT_ORIGIN, {"session_id": "chat-a", "home": "/elsewhere"})
        assert [t for t, _ in threads.linked_tasks(conn, ["chat-a"], home)] == [mine]
        assert [t for t, _ in threads.linked_tasks(conn, ["chat-b"], home)] == [theirs]
        assert threads.linked_tasks(conn, ["chat-a"], "/elsewhere") == []
