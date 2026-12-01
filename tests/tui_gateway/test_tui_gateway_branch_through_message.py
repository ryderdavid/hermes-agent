"""``session.branch`` exact cutoff (``through_message_id``) against a real state.db.

A client branching from one reply names that reply's stored row id. The child keeps the visible
history through it and nothing later; the boundary is resolved in the parent's own display lineage
before any child row or runtime exists, so an unknown, foreign, non-assistant or malformed cutoff
never falls back to copying the whole conversation. A retry key is bound to its parent, profile, login and cutoff, and names the one stored child it made
for a bounded in-process window: overlapping retries wait (or get a typed pending error), and a retry
after a socket drop, runtime reaping or a post-write runtime failure gets that child back.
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
    getattr(server, "_exact_branches", {}).clear()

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
        getattr(server, "_exact_branches", {}).clear()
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


# ── exact-branch retry window ────────────────────────────────────────
PENDING = 5014


class _Gate:
    """Holds the first ``_persist_branch`` call open until released, counting every call."""

    def __init__(self, monkeypatch):
        self.calls = 0
        self.entered = threading.Event()
        self.release = threading.Event()
        real = server._persist_branch

        def persist(*args, **kwargs):
            self.calls += 1
            self.entered.set()
            assert self.release.wait(10), "gate never released"
            return real(*args, **kwargs)

        monkeypatch.setattr(server, "_persist_branch", persist)


def _in_thread(params: dict, rid: str):
    box = {}
    thread = threading.Thread(target=lambda: box.setdefault("reply", _branch(params, rid)), daemon=True)
    thread.start()
    return thread, box


def test_overlapping_retry_waits_for_the_first_attempt_and_gets_its_child(gateway, monkeypatch):
    db, add_parent = gateway
    ids = _seed_parent(db)
    add_parent("parent", "parent-key")
    stored = _stored_ids(db)
    gate = _Gate(monkeypatch)
    waiting = threading.Event()
    real_claim = getattr(server, "_exact_branch_claim", None)

    def claim(*args, **kwargs):
        status = real_claim(*args, **kwargs)
        if status[0] == "wait":
            waiting.set()
        return status

    monkeypatch.setattr(server, "_exact_branch_claim", claim, raising=False)
    params = {"session_id": "parent", "through_message_id": ids["a1"], "idempotency_key": "k"}

    first, first_box = _in_thread(params, "first")
    assert gate.entered.wait(5)
    retry, retry_box = _in_thread(params, "retry")
    # The retry is parked on the first attempt's reservation, not writing a second child.
    assert waiting.wait(5), "the overlapping retry did not wait for the first attempt"
    assert gate.calls == 1
    gate.release.set()
    first.join(5)
    retry.join(5)

    a, b = first_box["reply"]["result"], retry_box["reply"]["result"]
    assert a["stored_session_id"] == b["stored_session_id"]
    assert b["through_message_id"] == ids["a1"]
    assert gate.calls == 1
    assert _stored_ids(db) - stored == {a["stored_session_id"]}


def test_overlapping_retry_past_the_wait_gets_a_typed_pending_error(gateway, monkeypatch):
    db, add_parent = gateway
    ids = _seed_parent(db)
    add_parent("parent", "parent-key")
    stored = _stored_ids(db)
    gate = _Gate(monkeypatch)
    monkeypatch.setattr(server, "_EXACT_BRANCH_WAIT_S", 0.0, raising=False)
    params = {"session_id": "parent", "through_message_id": ids["a1"], "idempotency_key": "k"}

    first, first_box = _in_thread(params, "first")
    assert gate.entered.wait(5)
    retry, retry_box = _in_thread(params, "retry")
    retry.join(5)
    try:
        assert not retry.is_alive(), "the overlapping retry started a second write"
        pending = retry_box["reply"]["error"]
        assert pending["code"] == PENDING
        assert pending["data"] == {"reason": "branch_pending", "retryable": True}
        assert gate.calls == 1
    finally:
        gate.release.set()
        first.join(5)
        retry.join(5)

    child = first_box["reply"]["result"]["stored_session_id"]
    again = _branch(params, "again")["result"]
    assert again["stored_session_id"] == child
    assert _stored_ids(db) - stored == {child}


@pytest.mark.parametrize("reap", ["session.close", "evicted"])
def test_retry_after_the_child_runtime_is_reaped_returns_the_stored_child(gateway, reap):
    db, add_parent = gateway
    ids = _seed_parent(db)
    add_parent("parent", "parent-key")
    params = {"session_id": "parent", "through_message_id": ids["a2"], "idempotency_key": "k"}
    first = _branch(params)["result"]
    stored = _stored_ids(db)

    # The phone's socket dropped and the gateway reaped the child's runtime before the retry arrived.
    if reap == "session.close":
        closed = server.handle_request({"id": "c", "method": "session.close",
                                        "params": {"session_id": first["session_id"]}})
        assert closed["result"]["closed"] is True, closed
    else:
        server._sessions.pop(first["session_id"])
    assert first["session_id"] not in server._sessions

    retry = _branch(params, "retry")["result"]
    assert retry["stored_session_id"] == first["stored_session_id"]
    assert retry["through_message_id"] == ids["a2"]
    assert retry["message_count"] == first["message_count"]
    assert [(m["role"], m["text"]) for m in retry["messages"]] == [
        (m["role"], m["text"]) for m in first["messages"]]
    assert _stored_ids(db) == stored


def test_a_runtime_failure_after_the_child_is_stored_never_duplicates_it(gateway, monkeypatch):
    db, add_parent = gateway
    ids = _seed_parent(db)
    add_parent("parent", "parent-key")
    stored = _stored_ids(db)

    def broken(*_args, **_kwargs):
        raise RuntimeError("runtime init failed")

    monkeypatch.setattr(server, "_build_branch_agent", broken)
    params = {"session_id": "parent", "through_message_id": ids["a1"], "idempotency_key": "k"}

    first = _branch(params)
    # The stored child exists, so the answer names it (clients open it by its stored id).
    child = first["result"]["stored_session_id"]
    assert _stored_ids(db) - stored == {child}
    assert _transcript(db, child)[-1] == ("assistant", "same words")
    retry = _branch(params, "retry")["result"]
    assert retry["stored_session_id"] == child
    assert _stored_ids(db) - stored == {child}


def test_a_definitive_refusal_releases_the_key(gateway):
    db, add_parent = gateway
    ids = _seed_parent(db)
    add_parent("parent", "parent-key")

    refused = _branch({"session_id": "parent", "through_message_id": ids["u2"], "idempotency_key": "k"})
    assert refused["error"]["code"] == 4008
    assert "k" not in getattr(server, "_exact_branches", {})

    ok = _branch({"session_id": "parent", "through_message_id": ids["a1"], "idempotency_key": "k"})
    assert ok["result"]["through_message_id"] == ids["a1"]


def _break_transcript_copy(db, *, compensation_works: bool):
    """Fail the child's transcript copy (and its compensation); returns the repair."""
    def fail(*_args, **_kwargs):
        raise RuntimeError("disk trouble")

    broken = ["append_messages_batch"] + ([] if compensation_works else ["discard_unadmitted_session"])
    for name in broken:
        setattr(db, name, fail)
    return lambda: [delattr(db, name) for name in broken]


def test_a_partial_write_that_survives_is_never_written_again_under_its_key(gateway):
    db, add_parent = gateway
    ids = _seed_parent(db)
    add_parent("parent", "parent-key")
    stored = _stored_ids(db)
    repair = _break_transcript_copy(db, compensation_works=False)
    params = {"session_id": "parent", "through_message_id": ids["a1"], "idempotency_key": "k"}

    first = _branch(params)
    assert first["error"]["code"] == 5008
    leftover = _stored_ids(db) - stored
    assert len(leftover) == 1
    repair()  # storage recovered; the key still names the partial attempt
    retry = _branch(params, "retry")
    assert retry["error"]["code"] == 5008
    assert _stored_ids(db) - stored == leftover


def test_a_failed_write_that_was_rolled_back_lets_the_same_key_branch(gateway):
    db, add_parent = gateway
    ids = _seed_parent(db)
    add_parent("parent", "parent-key")
    stored = _stored_ids(db)
    repair = _break_transcript_copy(db, compensation_works=True)
    params = {"session_id": "parent", "through_message_id": ids["a1"], "idempotency_key": "k"}

    assert _branch(params)["error"]["code"] == 5008
    assert _stored_ids(db) == stored  # compensated: no child row was left behind
    repair()
    retry = _branch(params, "retry")["result"]
    assert _stored_ids(db) - stored == {retry["stored_session_id"]}


def test_a_key_is_bound_to_the_login_that_made_it(gateway):
    db, add_parent = gateway
    ids = _seed_parent(db)
    add_parent("parent", "parent-key")
    params = {"session_id": "parent", "through_message_id": ids["a1"], "idempotency_key": "k"}
    _branch(params)
    stored = _stored_ids(db)

    server._sessions["parent"]["auth_user_id"] = "another-login"
    refused = _branch(params, "foreign")
    assert refused["error"]["code"] == 4008
    assert "different branch" in refused["error"]["message"]
    assert _stored_ids(db) == stored


def test_a_retry_after_the_parent_compressed_returns_the_same_child(gateway):
    db, add_parent = gateway
    ids = _seed_parent(db)
    add_parent("parent", "parent-key")
    params = {"session_id": "parent", "through_message_id": ids["a1"], "idempotency_key": "k"}
    first = _branch(params)["result"]
    server._sessions.pop(first["session_id"])

    # Compression rotates the live parent's stored key; the cutoff row now lives in an ancestor.
    db.end_session("parent-key", "compression")
    db.create_session("tip-key", source="tui", parent_session_id="parent-key")
    db.append_message("tip-key", "user", "after compression")
    server._sessions["parent"]["session_key"] = "tip-key"
    stored = _stored_ids(db)

    retry = _branch(params, "retry")["result"]
    assert retry["stored_session_id"] == first["stored_session_id"]
    assert _stored_ids(db) == stored


def test_the_unflushed_live_tail_never_enters_an_exact_branch(gateway):
    db, add_parent = gateway
    ids = _seed_parent(db)
    add_parent("parent", "parent-key")
    # The running turn's newest rows are in memory but not yet flushed to state.db.
    server._sessions["parent"]["history"] = [
        {"role": "user", "content": "unflushed question"},
        {"role": "assistant", "content": "unflushed answer"}]

    result = _branch({"session_id": "parent", "through_message_id": ids["a3"]})["result"]

    kept = _transcript(db, result["stored_session_id"])
    assert kept[-1] == ("assistant", "last answer")
    assert ("assistant", "unflushed answer") not in kept


def test_records_are_bounded_and_expire(gateway, monkeypatch):
    db, add_parent = gateway
    ids = _seed_parent(db)
    add_parent("parent", "parent-key")
    monkeypatch.setattr(server, "_EXACT_BRANCH_MAX_RECORDS", 2)
    for n, row in enumerate(("a1", "a2", "a3")):
        _branch({"session_id": "parent", "through_message_id": ids[row], "idempotency_key": f"k{n}"})
    assert set(server._exact_branches) == {"k1", "k2"}

    # Past the window a key is forgotten: the documented bound, not a restart-durable promise.
    # A negative TTL puts every settled record past the window without waiting on the clock.
    monkeypatch.setattr(server, "_EXACT_BRANCH_TTL_S", -1.0)
    first = server._exact_branches["k2"]["outcome"]["stored_session_id"]
    again = _branch({"session_id": "parent", "through_message_id": ids["a3"], "idempotency_key": "k2"})
    assert again["result"]["stored_session_id"] != first


def test_count_branch_and_its_retry_are_unchanged(gateway):
    db, add_parent = gateway
    _seed_parent(db)
    add_parent("parent", "parent-key")

    result = _branch({"session_id": "parent", "count": 2, "idempotency_key": "count"})["result"]

    assert result["message_count"] == 2
    assert "through_message_id" not in result
    again = _branch({"session_id": "parent", "count": 2, "idempotency_key": "count"})["result"]
    assert again["stored_session_id"] == result["stored_session_id"]
    assert "count" not in getattr(server, "_exact_branches", {})
