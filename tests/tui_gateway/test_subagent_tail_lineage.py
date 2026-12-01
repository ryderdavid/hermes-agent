"""hmy-sjz.5: ``subagent.tail`` follows the conversation (read-only) when the exact owner generation is gone.

A phone socket replaced between turn admission and ``delegate_task`` leaves the child with no captured
transport/record, and an async batch without an origin UI sid has none at all: ``subagent.list`` still
showed the child (lineage) while ``subagent.tail`` answered unavailable, so the app said "Nothing from this
thread yet". The tail now reads a child proven to be this conversation's in this profile's store; foreign
chats, foreign profiles and contradicting spawn parents stay unavailable, and Steer / Stop stay exact.
"""

import threading
import weakref
from types import SimpleNamespace

import pytest

from tests.tui_gateway.test_subagent_snapshot import runtime  # noqa: F401  (fixture)

_LOG = "00:00:01 tool     | -> terminal({})\n00:00:02 result   | terminal ok 0.1s: x\n"


class _Agent:
    """Weak-referenceable stand-in (SimpleNamespace is not)."""

    def __init__(self, **kw):
        self.__dict__.update(kw)


@pytest.fixture
def store(tmp_path):
    from hermes_state import SessionDB

    db = SessionDB(db_path=tmp_path / "state.db")
    db.create_session(session_id="conv", source="tui", model="m")
    yield db
    db.close()


def _child(sid, db, log, **kw):
    return _Agent(_subagent_id=sid, _delegate_depth=1, model="m", _session_db=db, _live_transcript_path=str(log),
                  steer=lambda text: True, hard_interrupt=lambda message: None, **kw)


def _tail(call, sid, **kw):
    reply = call("subagent.tail", subagent_id=sid, **kw)
    assert "error" not in reply, reply
    return reply["result"]


def test_socket_replaced_before_dispatch_tail_follows_but_controls_stay_exact(runtime, store, tmp_path):
    from tools.delegate_tool_child_run import _register_child
    from tools.delegate_tool_registry import _capture_gateway_steer_authority, _unregister_subagent
    from tui_gateway.server import _current_runtime_session_record
    from tui_gateway.transport import bind_transport, reset_transport

    server, owner, old, call = runtime
    owner["history_lock"] = threading.Lock()
    owner["agent"] = parent = _Agent(session_id="conv", _session_db=store)
    log = tmp_path / "task-0.log"
    log.write_text(_LOG)
    new = type("Transport", (), {"write": lambda self, frame: True})()
    t_tok, s_tok = bind_transport(old), _current_runtime_session_record.set(owner)
    try:
        owner["transport"] = server._detached_ws_transport
        with server._session_resume_lock, owner["history_lock"]:
            assert server._reattach_refusal(1, "ui-owner", owner) is None
            server._rebind_live_transport("ui-owner", owner, new)
        transport, record = _capture_gateway_steer_authority("ui-owner")
        assert transport is None and record is None  # the turn's bound socket no longer owns the session
        child = _child("c", store, log)
        child._delegate_parent_ref = weakref.ref(parent)
        _register_child(child, parent, "g", owner_session_id="ui-owner", owner_transport=transport,
                        owner_session_record=record)
    finally:
        _current_runtime_session_record.reset(s_tok)
        reset_transport(t_tok)
    try:
        tail = _tail(call, "c", via=new)
        assert tail["available"] and tail["text"] == _LOG and not tail["truncated"]
        assert call("subagent.steer", via=new, subagent_id="c", text="x")["result"]["status"] == "rejected"
        assert not call("subagent.interrupt", via=new, subagent_id="c")["result"]["found"]
        # The replaced socket has no session authority at all.
        assert "error" in call("subagent.tail", via=old, subagent_id="c")
    finally:
        _unregister_subagent("c")


def test_rebuilt_parent_or_missing_origin_sid_reads_tail_by_same_store_lineage(runtime, store, tmp_path):
    from tools.delegate_tool_child_run import _register_child
    from tools.delegate_tool_registry import _unregister_subagent

    server, owner, transport, call = runtime
    log = tmp_path / "task-0.log"
    log.write_text(_LOG)
    old_parent = _Agent(session_id="conv", _session_db=store)
    # Async batch with no origin UI sid: no RPC authority was ever captured.
    _register_child(_child("c", store, log), old_parent, "g", owner_session_id=None, owner_transport=None,
                    owner_session_record=None)
    try:
        owner["agent"] = _Agent(session_id="conv", _session_db=store)  # rebuilt parent, same conversation
        assert _tail(call, "c")["text"] == _LOG
        # A reminted UI sid with a rebuilt record over the same conversation reads it too.
        server._sessions = {"ui-new": {"session_key": "conv", "history": [], "transport": transport,
                                       "agent": _Agent(session_id="conv", _session_db=store)}}
        assert _tail(call, "c", session_id="ui-new")["available"]
        assert call("subagent.steer", session_id="ui-new", subagent_id="c", text="x")["result"]["status"] == "rejected"
    finally:
        _unregister_subagent("c")


def test_tail_denies_foreign_chat_foreign_profile_and_unprovable_children(runtime, store, tmp_path):
    from hermes_state import SessionDB
    from tools.delegate_tool_child_run import _register_child
    from tools.delegate_tool_registry import _unregister_subagent

    server, owner, transport, call = runtime
    log = tmp_path / "task-0.log"
    log.write_text(_LOG)
    other_home = tmp_path / "other-profile"
    other_home.mkdir()
    foreign_db = SessionDB(db_path=other_home / "state.db")
    foreign_db.create_session(session_id="conv", source="tui", model="m")  # same id, another profile's store
    store.create_session(session_id="other-chat", source="tui", model="m")
    owner["agent"] = _Agent(session_id="conv", _session_db=store)
    other_chat = _Agent(session_id="other-chat", _session_db=store)
    ids = []
    try:
        cases = {
            "foreign-chat": (_child("foreign-chat", store, log), _Agent(session_id="other-chat", _session_db=store)),
            "foreign-profile": (_child("foreign-profile", foreign_db, log),
                                _Agent(session_id="conv", _session_db=foreign_db)),
            "no-store": (_child("no-store", None, log), _Agent(session_id="conv", _session_db=store)),
        }
        for sid, (child, parent) in cases.items():
            _register_child(child, parent, "g", owner_session_id=None, owner_transport=None,
                            owner_session_record=None)
            ids.append(sid)
        # Stored owner id says this chat, but its live spawn parent is another chat: ambiguous, fail closed.
        forged = _child("forged", store, log, _parent_session_id="conv")
        forged._delegate_parent_ref = weakref.ref(other_chat)
        _register_child(forged, other_chat, "g", owner_session_id=None, owner_transport=None,
                        owner_session_record=None)
        ids.append("forged")
        for sid in ids + ["missing"]:
            assert _tail(call, sid) == {"subagent_id": sid, "available": False, "text": "", "truncated": False}, sid
        # Controls never widened for any of them.
        for sid in ids:
            assert call("subagent.steer", subagent_id=sid, text="x")["result"]["status"] == "rejected"
            assert not call("subagent.interrupt", subagent_id=sid)["result"]["found"]
        # A session with no live agent cannot prove lineage.
        owner.pop("agent")
        assert not _tail(call, "forged")["available"]
    finally:
        for sid in ids:
            _unregister_subagent(sid)
        foreign_db.close()
