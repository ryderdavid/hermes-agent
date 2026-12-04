"""hermes-agent-1ag.14: ``subagent.transcript`` gives a worker's projected rows plus its running calls.

Real registry, real SessionDB rows and the real ``attach_worker_activity`` hooks: the stored rows project like
``session.history`` (tool rows with ``purpose``, ``purpose_done``, ``step``), a call whose result row is not
stored yet shows in ``live.tools``, a finished worker reads from this session's finished rows, and a foreign
or unknown worker answers ``available: false``.
"""

import weakref

import pytest

from agent import step_narration
from tests.tui_gateway import test_subagent_snapshot

runtime = test_subagent_snapshot.runtime


class _Agent:
    """Weak-referenceable stand-in (SimpleNamespace is not)."""

    def __init__(self, **kw):
        self.tool_start_callback = self.tool_complete_callback = self.tool_result_metadata_callback = None
        self.__dict__.update(kw)


@pytest.fixture
def store(tmp_path, runtime, monkeypatch):
    from hermes_state import SessionDB

    server = runtime[0]
    db = SessionDB(db_path=tmp_path / "state.db")
    db.create_session(session_id="conv", source="tui", model="m")
    db.create_session(session_id="child-s", source="subagent", model="m", parent_session_id="conv")
    monkeypatch.setattr(server, "_get_db", lambda: db)
    yield db
    db.close()


def _validate(result):
    from tui_gateway.contracts.profiles_vault_complete_foreign_subagents import SubagentTranscriptResult
    SubagentTranscriptResult.model_validate(result)


def test_running_worker_rows_and_live_calls(runtime, store):
    from tools.delegate_tool_activity import attach_worker_activity
    from tools.delegate_tool_child_run import _register_child
    from tools.delegate_tool_registry import _unregister_subagent

    _server, owner, transport, call = runtime
    owner["agent"] = parent = _Agent(session_id="conv", _session_db=store)
    child = _Agent(_subagent_id="sa-1", _delegate_depth=1, model="m", session_id="child-s", _session_db=store)
    child._delegate_parent_ref = weakref.ref(parent)
    activity = attach_worker_activity(child)
    _register_child(child, parent, "Add a copy menu", owner_session_id="ui-owner", owner_transport=transport,
                    owner_session_record=owner)
    try:
        step_narration.begin_turn(child)
        step_narration.note_interim(child, "Reading the bubble code.")
        step_narration.begin_batch(child, 2)
        args = {"path": "/repo/lib/bubble.dart"}
        child.tool_start_callback("c1", "read_file", args)
        child.tool_start_callback("c2", "web_search", {"query": "flutter long press"})
        store.append_message("child-s", "user", "Add a copy menu")
        store.append_message("child-s", "assistant", "Reading the bubble code.", tool_calls=[
            {"id": "c1", "type": "function", "function": {"name": "read_file", "arguments": '{"path": "/repo/lib/bubble.dart"}'}},
            {"id": "c2", "type": "function", "function": {"name": "web_search", "arguments": '{"query": "x"}'}}])
        store.append_message("child-s", "tool", "contents", tool_name="read_file", tool_call_id="c1",
                             display_metadata=child.tool_result_metadata_callback("c1", "read_file", args, "contents"))
        # The executor fires tool_complete_callback only after the row is stored: c1 is in both for a moment.
        activity.title = "Long-press copy menu for your messages"

        reply = call("subagent.transcript", subagent_id="sa-1")
        assert "error" not in reply, reply
        result = reply["result"]
        _validate(result)
        step = {"id": "1", "text": "Reading the bubble code.", "calls": 2}
        assert result["available"] and result["status"] == "running" and result["child_session_id"] == "child-s"
        assert result["title"] == "Long-press copy menu for your messages"
        [tool_row] = [m for m in result["messages"] if m["role"] == "tool"]
        assert tool_row["step"] == step and tool_row["purpose_done"] == "Read bubble.dart"
        assert result["live"]["step"] == step
        [live] = result["live"]["tools"]
        assert live["tool_id"] == "c2" and live["purpose"] == "Searching the web" and live["step"] == step

        child.tool_complete_callback("c1", "read_file", args, "contents")
        child.tool_complete_callback("c2", "web_search", {}, "r")
        assert call("subagent.transcript", subagent_id="sa-1")["result"]["live"]["tools"] == []
        # subagent.tail is unchanged (no live log here).
        assert call("subagent.tail", subagent_id="sa-1")["result"] == {
            "subagent_id": "sa-1", "available": False, "text": "", "truncated": False}
    finally:
        _unregister_subagent("sa-1")


def test_finished_worker_reads_from_this_sessions_finished_rows(runtime, store, monkeypatch):
    from tools import async_delegation

    _server, owner, _transport, call = runtime
    owner["agent"] = _Agent(session_id="conv", _session_db=store)
    store.append_message("child-s", "user", "Add a copy menu")
    store.append_message("child-s", "assistant", "Done. The menu copies the message.")
    assert store.set_auto_title("child-s", "Long-press copy menu", source="llm")
    rows = [{"subagent_id": "sa-done", "delegation_id": "d1", "task_index": 0, "goal": "Add a copy menu",
             "status": "timeout", "tool_count": 0, "duration_seconds": 1.0, "model": "m", "started_at": 1.0,
             "completed_at": 2.0, "child_session_id": "child-s"}]
    monkeypatch.setattr(async_delegation, "finished_workers_for_session", lambda *a, **k: [dict(r) for r in rows])

    result = call("subagent.transcript", subagent_id="sa-done")["result"]
    _validate(result)
    assert result["available"] and result["status"] == "failed" and result["title"] == "Long-press copy menu"
    assert [m["role"] for m in result["messages"]] == ["user", "assistant"]
    assert result["live"] == {"step": None, "tools": []}

    unknown = call("subagent.transcript", subagent_id="sa-nope")["result"]
    _validate(unknown)
    assert unknown == {"subagent_id": "sa-nope", "available": False, "status": None, "title": None,
                       "child_session_id": None, "messages": [], "live": {"step": None, "tools": []}}
    assert "error" in call("subagent.transcript", subagent_id="sa-done", session_id="missing")
    assert call("subagent.transcript")["error"]["code"] == 4000


def test_placeholder_title_is_not_a_title(runtime, store, monkeypatch):
    from tools import async_delegation

    _server, owner, _transport, call = runtime
    owner["agent"] = _Agent(session_id="conv", _session_db=store)
    assert store.set_auto_title("child-s", "Subagent: Add a copy menu", source="derived")
    monkeypatch.setattr(async_delegation, "finished_workers_for_session", lambda *a, **k: [
        {"subagent_id": "sa-done", "status": "completed", "child_session_id": "child-s"}])
    assert call("subagent.transcript", subagent_id="sa-done")["result"]["title"] is None


def test_capability_is_advertised():
    from tui_gateway.methods_threads import THREAD_CAPABILITIES
    assert "threads.transcript" in THREAD_CAPABILITIES
