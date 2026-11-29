"""``session.branch`` exact cutoff (``through_message_id``) against a real state.db.

A client branching from one reply names that reply's stored row id. The child keeps the visible
history through it and nothing later; the boundary is resolved in the parent's own display lineage
before any child row or runtime exists, so an unknown, foreign, non-assistant or malformed cutoff
never falls back to copying the whole conversation. A retry key is bound to its parent and cutoff.
"""

import threading
import time

import pytest

from hermes_state import SessionDB
from tui_gateway import server

CAPABILITY = "session.branch.through_message"


@pytest.fixture(autouse=True)
def _neuter_agent_prewarm_timer(monkeypatch):
    """No deferred agent pre-warm timer leaks into a later test (see test_tui_gateway_server.py)."""
    monkeypatch.setattr(server, "_schedule_agent_build", lambda *a, **k: None)
    yield


@pytest.fixture(autouse=True)
def _reap_leaked_notification_pollers():
    yield
    pollers = [(stop, thread) for stop, thread in list(server._notification_pollers) if thread.is_alive()]
    for stop, _thread in pollers:
        stop.set()
    deadline = time.time() + 3.0
    for _stop, thread in pollers:
        thread.join(timeout=max(0.0, deadline - time.time()))
    server._notification_pollers[:] = [(s, t) for s, t in server._notification_pollers if t.is_alive()]


class _FakeAgent:
    def __init__(self):
        self.model = "test-model"
        self.session_id = None


@pytest.fixture
def gateway(monkeypatch, tmp_path):
    """A live parent runtime whose stored transcript lives in a real SessionDB."""
    db = SessionDB(db_path=tmp_path / "state.db")
    monkeypatch.setattr(server, "_get_db", lambda: db)
    monkeypatch.setattr(server, "_claim_active_session_slot", lambda *a, **k: (None, None))
    monkeypatch.setattr(server, "_make_agent", lambda *a, **k: _FakeAgent())
    monkeypatch.setattr(server, "_set_session_context", lambda *a, **k: {})
    monkeypatch.setattr(server, "_clear_session_context", lambda *a, **k: None)
    monkeypatch.setattr(server, "_resolve_model", lambda: "test-model")
    monkeypatch.setattr(server, "_session_cwd", lambda s: str(tmp_path))
    monkeypatch.setattr(server, "_register_session_cwd", lambda *a, **k: None)
    monkeypatch.setattr(server, "_attach_worker", lambda *a, **k: None)
    server._idempotency_keys.clear()

    def add_parent(sid: str, key: str):
        server._sessions[sid] = {
            "session_key": key, "history": [], "history_lock": threading.Lock(), "running": False,
            "cols": 80, "profile_home": None, "source": "tui", "agent": _FakeAgent(),
            "created_at": 1.0, "last_active": 1.0, "cwd": str(tmp_path), "coordinator_mode": False,
        }

    try:
        yield db, add_parent
    finally:
        server._sessions.clear()
        server._idempotency_keys.clear()
        db.close()


def _branch(params: dict, rid: str = "b") -> dict:
    return server.handle_request({"id": rid, "method": "session.branch", "params": params})


def _stored_ids(db) -> set:
    return {row["id"] for row in db._read_all("SELECT id FROM sessions", ())}


def _transcript(db, key: str) -> list:
    return [(m["role"], m["content"]) for m in db.get_messages_as_conversation(key)]


def _seed_parent(db) -> dict:
    """Mid-history boundary between tool, hidden and duplicate-text rows."""
    db.create_session("parent-key", source="tui")
    ids = {"u1": db.append_message("parent-key", "user", "first question")}
    call = [{"id": "c1", "type": "function", "function": {"name": "read_file", "arguments": "{}"}}]
    ids["call"] = db.append_message("parent-key", "assistant", "", tool_calls=call)
    ids["tool"] = db.append_message("parent-key", "tool", "tool output", tool_call_id="c1")
    ids["hidden"] = db.append_message("parent-key", "user", "scaffold notice", display_kind="hidden")
    ids["a1"] = db.append_message("parent-key", "assistant", "same words")
    ids["u2"] = db.append_message("parent-key", "user", "later question")
    ids["a2"] = db.append_message("parent-key", "assistant", "same words")
    ids["u3"] = db.append_message("parent-key", "user", "last question")
    ids["a3"] = db.append_message("parent-key", "assistant", "last answer")
    return ids


def test_branch_through_a_middle_reply_keeps_exactly_that_prefix(gateway):
    db, add_parent = gateway
    ids = _seed_parent(db)
    add_parent("parent", "parent-key")
    before = _transcript(db, "parent-key")

    reply = _branch({"session_id": "parent", "through_message_id": ids["a1"], "name": "from a1"})

    result = reply["result"]
    assert result["through_message_id"] == ids["a1"]
    assert result["parent"] == "parent-key"
    # Tool rows and the textless tool-call turn are not visible history (same as a whole branch); the
    # duplicate "same words" reply after the boundary and every later turn stay behind.
    kept = [("user", "first question"), ("user", "scaffold notice"), ("assistant", "same words")]
    assert _transcript(db, result["stored_session_id"]) == kept
    assert result["message_count"] == 3
    assert [(m["role"], m["text"]) for m in result["messages"]][-1] == ("assistant", "same words")
    # The source is untouched, and the reply opens the new STORED child, not the parent.
    assert _transcript(db, "parent-key") == before
    assert result["stored_session_id"] != "parent-key"
    assert result["session_id"] in server._sessions and result["session_id"] != "parent"
    # The full session.info a live gateway sends advertises the cutoff too.
    assert CAPABILITY in result["info"]["capabilities"]


def test_duplicate_reply_text_is_addressed_by_identity_not_text(gateway):
    db, add_parent = gateway
    ids = _seed_parent(db)
    add_parent("parent", "parent-key")

    result = _branch({"session_id": "parent", "through_message_id": ids["a2"]})["result"]

    assert _transcript(db, result["stored_session_id"]) == [
        ("user", "first question"), ("user", "scaffold notice"), ("assistant", "same words"),
        ("user", "later question"), ("assistant", "same words")]


def test_boundary_in_a_compression_ancestor_is_addressable(gateway):
    """A reply on an older history page may live in a compression ancestor of the live row."""
    db, add_parent = gateway
    db.create_session("root-key", source="tui")
    db.append_message("root-key", "user", "old question")
    old = db.append_message("root-key", "assistant", "old answer")
    db.append_message("root-key", "user", "old follow-up")
    db.end_session("root-key", "compression")
    db.create_session("tip-key", source="tui", parent_session_id="root-key")
    db.append_message("tip-key", "user", "new question")
    db.append_message("tip-key", "assistant", "new answer")
    add_parent("parent", "tip-key")

    result = _branch({"session_id": "parent", "through_message_id": old})["result"]

    assert _transcript(db, result["stored_session_id"]) == [("user", "old question"), ("assistant", "old answer")]


@pytest.mark.parametrize("label", ["missing", "foreign", "user", "tool", "tool_call_only"])
def test_unusable_boundary_is_refused_before_any_child_exists(gateway, label):
    db, add_parent = gateway
    ids = _seed_parent(db)
    db.create_session("other-key", source="tui")
    ids["foreign"] = db.append_message("other-key", "assistant", "someone else's reply")
    ids["missing"] = ids["foreign"] + 1000
    ids["user"], ids["tool_call_only"] = ids["u2"], ids["call"]
    add_parent("parent", "parent-key")
    stored, live = _stored_ids(db), set(server._sessions)

    reply = _branch({"session_id": "parent", "through_message_id": ids[label], "idempotency_key": "k"})

    assert "error" in reply and "result" not in reply, reply
    assert reply["error"]["code"] == 4008
    assert _stored_ids(db) == stored
    assert set(server._sessions) == live
    assert "k" not in server._idempotency_keys


@pytest.mark.parametrize("params", [
    {"through_message_id": True}, {"through_message_id": 0}, {"through_message_id": -3},
    {"through_message_id": "5"}, {"through_message_id": 5.0}, {"through_message_id": 5, "count": 2},
])
def test_malformed_boundary_is_refused(gateway, params):
    db, add_parent = gateway
    _seed_parent(db)
    add_parent("parent", "parent-key")
    stored = _stored_ids(db)

    reply = _branch({"session_id": "parent", **params})

    assert reply["error"]["code"] == 4000, reply
    assert _stored_ids(db) == stored


def test_retry_returns_the_same_child_and_a_reused_key_cannot_reach_another_branch(gateway):
    db, add_parent = gateway
    ids = _seed_parent(db)
    add_parent("parent", "parent-key")
    db.create_session("other-key", source="tui")
    db.append_message("other-key", "user", "q")
    other = db.append_message("other-key", "assistant", "a")
    add_parent("other", "other-key")

    first = _branch({"session_id": "parent", "through_message_id": ids["a1"], "idempotency_key": "k"})["result"]
    db.append_message("parent-key", "user", "arrived after the first attempt")
    stored = _stored_ids(db)

    retry = _branch({"session_id": "parent", "through_message_id": ids["a1"], "idempotency_key": "k"})["result"]
    assert (retry["session_id"], retry["stored_session_id"]) == (first["session_id"], first["stored_session_id"])
    assert retry["through_message_id"] == ids["a1"]
    assert retry["message_count"] == first["message_count"]
    assert _stored_ids(db) == stored

    for params in ({"session_id": "parent", "through_message_id": ids["a2"]},
                   {"session_id": "parent"},
                   {"session_id": "other", "through_message_id": other}):
        refused = _branch({**params, "idempotency_key": "k"})
        assert refused["error"]["code"] == 4008, refused
        assert "different branch" in refused["error"]["message"]
    assert _stored_ids(db) == stored


def test_whole_branch_and_its_retry_are_unchanged(gateway):
    db, add_parent = gateway
    _seed_parent(db)
    add_parent("parent", "parent-key")

    result = _branch({"session_id": "parent", "idempotency_key": "whole"})["result"]

    assert "through_message_id" not in result
    assert _transcript(db, result["stored_session_id"])[-1] == ("assistant", "last answer")
    again = _branch({"session_id": "parent", "idempotency_key": "whole"})["result"]
    assert again["stored_session_id"] == result["stored_session_id"]


def test_session_info_advertises_the_cutoff_capability(gateway):
    _db, add_parent = gateway
    add_parent("parent", "parent-key")

    lazy = server._lazy_info_route(server._sessions["parent"], {"model": "m"})

    assert CAPABILITY in lazy["capabilities"]
    assert CAPABILITY in server.BRANCH_CAPABILITIES
