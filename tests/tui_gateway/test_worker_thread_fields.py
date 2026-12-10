"""hermes-agent-1ag.15: worker title, current step, running call and one-line outcome on the roster rows and
the ``subagent.*`` events."""

import threading
import weakref
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from agent import step_narration
from tests.tui_gateway import test_subagent_snapshot

runtime = test_subagent_snapshot.runtime


class _Agent:
    def __init__(self, **kw):
        self.tool_start_callback = self.tool_complete_callback = self.tool_result_metadata_callback = None
        self.__dict__.update(kw)


# ── title ─────────────────────────────────────────────────────────────────────────────────────


@pytest.fixture
def titles_on(monkeypatch):
    from agent import title_generator as tg
    monkeypatch.setattr(tg, "_auto_title_enabled", lambda: True)
    monkeypatch.setattr(tg, "_model_title_upgrade_enabled", lambda: True)
    return tg


@pytest.fixture
def db(tmp_path):
    from hermes_state import SessionDB
    store = SessionDB(db_path=tmp_path / "state.db")
    store.create_session(session_id="w1", source="subagent", model="m")
    yield store
    store.close()


def test_worker_gets_the_main_chat_title_off_its_path(titles_on, db):
    seen = []
    with patch.object(titles_on, "generate_title", return_value="Long-press copy menu for messages") as gen:
        upgrade = titles_on.maybe_title_subagent(db, "w1", "Add a long-press copy menu to user bubbles",
                                                 main_runtime={"provider": "openrouter"},
                                                 title_callback=lambda t, s: seen.append((t, s)))
        assert upgrade is not None
        upgrade.join(5)
    assert gen.call_args.args[0] == "Add a long-press copy menu to user bubbles"
    assert db.get_session_title("w1") == "Long-press copy menu for messages"
    assert db.get_session_title_source("w1") == "llm"
    assert seen == [("Long-press copy menu for messages", "llm")]
    # A continued worker (next turn) keeps its title: no second model call.
    assert titles_on.maybe_title_subagent(db, "w1", "Now also add a share item") is None


def test_failed_title_leaves_the_placeholder_and_reports_nothing(titles_on, db):
    seen = []
    with patch.object(titles_on, "generate_title", return_value=None):
        upgrade = titles_on.maybe_title_subagent(db, "w1", "Add a long-press copy menu",
                                                 title_callback=lambda t, s: seen.append(t))
        upgrade.join(5)
    assert db.get_session_title("w1") == "Subagent: Add a long-press copy menu"
    assert db.get_session_title_source("w1") == "derived" and seen == []


def test_self_hosted_route_waits_for_the_turn(titles_on, db, monkeypatch):
    monkeypatch.setattr(titles_on, "title_upgrade_must_wait_for_turn", lambda runtime: True)
    with patch.object(titles_on, "generate_title", return_value="Copy menu"):
        upgrade = titles_on.maybe_title_subagent(db, "w1", "Add a copy menu")
    assert upgrade is not None and upgrade.ident is None  # finalize_turn starts it


def test_turn_start_wires_the_worker_title_callback(titles_on, db):
    from agent import turn_context
    from tools.delegate_tool_activity import activity_of, attach_worker_activity
    from tools.delegate_tool_registry import _active_subagents, _active_subagents_lock

    agent = _Agent(platform="subagent", session_id="w1", _session_db=db, _session_db_created=True,
                   model="m", provider="openrouter", base_url="", api_key="", api_mode="chat_completions",
                   _subagent_id="sa-title")
    attach_worker_activity(agent)
    with _active_subagents_lock:
        _active_subagents["sa-title"] = {"subagent_id": "sa-title", "agent": agent}
    try:
        with patch.object(titles_on, "generate_title", return_value="Copy menu for messages"):
            turn_context._maybe_title_session_at_turn_start(agent, [{"role": "user", "content": "Add a copy menu"}])
            titles_on.wait_for_title_upgrades(5)
        for _ in range(50):
            if activity_of(agent).title:
                break
            threading.Event().wait(0.05)
        assert activity_of(agent).title == "Copy menu for messages"
        assert _active_subagents["sa-title"]["title"] == "Copy menu for messages"
    finally:
        with _active_subagents_lock:
            _active_subagents.pop("sa-title", None)


# ── events ────────────────────────────────────────────────────────────────────────────────────


def _relay_with_activity(events):
    from tools.delegate_tool_activity import attach_worker_activity
    from tools.delegate_tool_progress import _build_child_progress_callback

    child = _Agent(_subagent_id="sa-ev")
    activity = attach_worker_activity(child)
    ref = {"session_id": "child-s", "_activity": activity}
    parent = SimpleNamespace(tool_progress_callback=lambda *a, **kw: events.append((a, kw)))
    relay = _build_child_progress_callback(0, "Add a copy menu", parent, subagent_id="sa-ev", session_ref=ref)
    return child, activity, relay


def test_events_carry_title_step_running_purpose_and_result_line(monkeypatch):
    from tui_gateway import server
    from tui_gateway.contracts.events import SubagentEventPayload

    events = []
    child, activity, relay = _relay_with_activity(events)
    relay("subagent.start", preview="Add a copy menu")
    step_narration.begin_turn(child)
    step_narration.note_interim(child, "Reading the bubble code.")
    step_narration.begin_batch(child, 1)
    activity.title = "Copy menu for messages"
    args = {"path": "/repo/lib/bubble.dart"}
    relay("tool.started", "read_file", "bubble.dart", args)
    child.tool_start_callback("c1", "read_file", args)
    relay("subagent.complete", preview="Done.", status="completed", summary="Added the menu. Tests pass.",
          result_line="Added the menu.")

    by_type = {a[0]: kw for a, kw in events}
    assert "step" not in by_type["subagent.start"] and "title" not in by_type["subagent.start"]
    tool = by_type["subagent.tool"]
    assert tool["title"] == "Copy menu for messages"
    assert tool["step"] == {"id": "1", "text": "Reading the bubble code.", "calls": 1}
    assert tool["running_purpose"] == "Reading bubble.dart"
    done = by_type["subagent.complete"]
    assert done["title"] == "Copy menu for messages" and done["result_line"] == "Added the menu."
    assert done["step"] is None and done["running_purpose"] is None

    # The gateway's subagent.* frames carry them and satisfy the contract.
    frames = []
    monkeypatch.setattr(server, "_emit", lambda event_type, sid, payload: frames.append((event_type, payload)))
    monkeypatch.setattr(server, "_mirror_subagent_to_child", lambda *a, **k: None)
    for (event_type, name, preview, *_), kw in events:
        server._on_tool_progress("parent-sid", event_type, name, preview, None, **kw)
    payloads = dict(frames)
    for payload in payloads.values():
        SubagentEventPayload.model_validate(payload)
    assert payloads["subagent.tool"]["running_purpose"] == "Reading bubble.dart"
    assert payloads["subagent.tool"]["step"]["text"] == "Reading the bubble code."
    assert "step" not in payloads["subagent.complete"] and "running_purpose" not in payloads["subagent.complete"]
    assert payloads["subagent.complete"]["result_line"] == "Added the menu."


def test_a_forwarded_descendant_event_does_not_take_this_workers_fields():
    events = []
    _child, activity, relay = _relay_with_activity(events)
    activity.title = "Parent worker title"
    relay("subagent.start", preview="nested", subagent_id="sa-grandchild")
    [(_args, kw)] = events
    assert kw["subagent_id"] == "sa-grandchild" and "title" not in kw


def test_complete_event_carries_the_result_line():
    from tools.delegate_tool_child_run import _ChildRun

    sent = []
    run = _ChildRun.__new__(_ChildRun)
    run.child_progress_cb = lambda event, **kw: sent.append((event, kw))
    run.child, run.child_task_id, run.wall_start = SimpleNamespace(), "task", 0.0
    long_first = "Added a long-press menu " + "with copy " * 20 + "to user bubbles. Tests pass."
    run.emit_complete({}, {"summary": long_first, "status": "completed", "api_calls": 1}, 1.0)
    [(event, kw)] = sent
    assert event == "subagent.complete"
    assert kw["result_line"].endswith("…") and len(kw["result_line"]) <= 140


# ── roster rows ───────────────────────────────────────────────────────────────────────────────


def test_list_rows_carry_the_new_fields(runtime, db, monkeypatch):
    from tools import async_delegation
    from tools.delegate_tool_activity import attach_worker_activity
    from tools.delegate_tool_child_run import _register_child
    from tools.delegate_tool_registry import _unregister_subagent

    server, owner, transport, call = runtime
    monkeypatch.setattr(server, "_get_db", lambda: db)
    owner["agent"] = parent = _Agent(session_id="conv", _session_db=db)
    child = _Agent(_subagent_id="sa-run", _delegate_depth=1, model="m", session_id="w-run")
    child._delegate_parent_ref = weakref.ref(parent)
    activity = attach_worker_activity(child)
    _register_child(child, parent, "Add a copy menu", owner_session_id="ui-owner", owner_transport=transport,
                    owner_session_record=owner)
    db.create_session(session_id="w-done", source="subagent", model="m")
    assert db.set_auto_title("w-done", "Fix the login button", source="llm")
    rows = [{"subagent_id": "sa-done", "delegation_id": "d1", "task_index": 0, "goal": "g", "status": "completed",
             "tool_count": 3, "duration_seconds": 1.0, "model": "m", "started_at": 1.0, "completed_at": 2.0,
             "child_session_id": "w-done", "result_line": "Fixed the login button."},
            {"subagent_id": "sa-old", "delegation_id": "d0", "task_index": 0, "goal": "g", "status": "completed",
             "tool_count": 0, "duration_seconds": None, "model": None, "started_at": 0.0, "completed_at": 0.5,
             "child_session_id": None}]
    monkeypatch.setattr(async_delegation, "finished_workers_for_session", lambda *a, **k: [dict(r) for r in rows])
    try:
        result = call("subagent.list")["result"]
        [row] = result["subagents"]
        assert "title" not in row and "step" not in row and "running_purpose" not in row
        step_narration.begin_turn(child)
        step_narration.begin_batch(child, 1)
        child.tool_start_callback("c1", "web_search", {"query": "x"})
        activity.on_title("Copy menu for messages")
        result = call("subagent.list")["result"]
        [row] = result["subagents"]
        assert row["title"] == "Copy menu for messages"
        assert {k: v for k, v in row["step"].items() if k != "at"} == {"id": "1", "text": None, "calls": 1}
        assert isinstance(row["step"]["at"], float)
        assert row["running_purpose"] == "Searching the web"
        done, old = result["finished"]
        assert done["title"] == "Fix the login button" and done["result_line"] == "Fixed the login button."
        assert "title" not in old and "result_line" not in old
        from tui_gateway.contracts.profiles_vault_complete_foreign_subagents import SubagentListResult
        SubagentListResult.model_validate(result)
    finally:
        _unregister_subagent("sa-run")


def test_finished_rows_compute_the_result_line(monkeypatch):
    from tools import async_delegation

    summary = "Added the copy menu. Tests pass and the screenshot matches."
    monkeypatch.setattr(async_delegation, "_ended_delegation_rows", lambda *a, **k: [
        ("d1", "completed", 1.0, 2.0, {"goal": "g"},
         {"subagent_id": "sa-1", "status": "completed", "summary": summary, "child_session_id": "w"}),
        ("d2", "failed", 1.0, 2.0, {"goal": "g"},
         {"subagent_id": "sa-2", "status": "failed", "summary": None, "error": "boom"})])
    done, failed = async_delegation.finished_workers_for_session("ui", "conv")
    assert done["result_line"] == "Added the copy menu."
    assert "result_line" not in failed


def test_running_step_carries_when_it_started(monkeypatch):
    """hermes-agent-1ag.20: ``step.at`` lets a client show the running call's purpose once the step's
    sentence is old, instead of a stale sentence."""
    from tools import delegate_tool_activity as dta
    from tui_gateway.tool_progress import _step_or_skip

    monkeypatch.setattr(dta.time, "time", lambda: 1_796_450_000.0)
    _child, activity, _relay = _relay_with_activity([])
    step_narration.begin_turn(_child)
    step_narration.note_interim(_child, "Waiting on the agy run.")
    step_narration.begin_batch(_child, 1)
    _child.tool_start_callback("c1", "process_manage", {"action": "wait"})
    step = activity.live_fields()["step"]
    assert step["at"] == 1_796_450_000.0 and step["text"] == "Waiting on the agy run."
    assert _step_or_skip(step)["at"] == 1_796_450_000.0
    assert "at" not in _step_or_skip({"id": "1", "calls": 1})


# ── model runs (hermes-agent-1ag.27) ──────────────────────────────────────────────────────────

_RUN = {"kind": "model_cli.run", "run_id": "a1b2c3d4e5f6", "cli": "codex", "requested": "gpt-6.2-sol",
        "ok": True, "served": ["gpt-5.6-luna"], "served_source": "api_response", "served_reported": True,
        "mismatch": True, "warnings": ["codex records that ['gpt-5.6-luna'] served this run, not gpt-6.2-sol"]}


def test_a_model_cli_report_in_a_tool_result_rides_the_workers_events(monkeypatch):
    import json
    from tui_gateway import server
    from tui_gateway.contracts.events import SubagentEventPayload

    events = []
    child, activity, relay = _relay_with_activity(events)
    args = {"command": "python model_cli.py run --cli codex ..."}
    child.tool_start_callback("c1", "terminal", args)
    child.tool_result_metadata_callback("c1", "terminal", args,
                                        json.dumps({"output": json.dumps(_RUN, indent=2), "exit_code": 0}))
    child.tool_complete_callback("c1", "terminal", args, "")
    relay("tool.started", "read_file", "card.html", {"path": "/tmp/card.html"})
    relay("subagent.complete", preview="Done.", status="completed", summary="Ran it.")
    by_type = {a[0]: kw for a, kw in events}
    [run] = by_type["subagent.tool"]["model_runs"]
    assert run["requested"] == "gpt-6.2-sol" and run["served"] == ["gpt-5.6-luna"] and run["mismatch"] is True
    assert by_type["subagent.complete"]["model_runs"] == [run]
    assert activity.live_fields(running=False)["model_runs"] == [run]

    frames = []
    monkeypatch.setattr(server, "_emit", lambda event_type, sid, payload: frames.append((event_type, payload)))
    monkeypatch.setattr(server, "_mirror_subagent_to_child", lambda *a, **k: None)
    for (event_type, name, preview, *_), kw in events:
        server._on_tool_progress("parent-sid", event_type, name, preview, None, **kw)
    payloads = dict(frames)
    SubagentEventPayload.model_validate(payloads["subagent.tool"])
    assert payloads["subagent.tool"]["model_runs"][0]["source"] == "api_response"
    assert payloads["subagent.complete"]["model_runs"][0]["mismatch"] is True


def test_result_entry_and_finished_rows_keep_the_model_runs(monkeypatch):
    import json
    from agent.model_runs import runs_in_messages
    from tools import async_delegation
    from tools.delegate_tool_child_run import _ChildRun

    runs = runs_in_messages([{"role": "tool", "content": json.dumps({"output": json.dumps(_RUN)})}])
    sent = []
    run = _ChildRun.__new__(_ChildRun)
    run.child_progress_cb = lambda event, **kw: sent.append((event, kw))
    run.child, run.child_task_id, run.wall_start = SimpleNamespace(), "task", 0.0
    run.emit_complete({}, {"summary": "Ran it.", "status": "completed", "api_calls": 1, "model_runs": runs}, 1.0)
    [(_event, kw)] = sent
    assert kw["model_runs"] == runs

    monkeypatch.setattr(async_delegation, "_ended_delegation_rows", lambda *a, **k: [
        ("d1", "completed", 1.0, 2.0, {"goal": "g"},
         {"subagent_id": "sa-1", "status": "completed", "summary": "Ran it.", "model_runs": runs}),
        ("d2", "completed", 1.0, 2.0, {"goal": "g"}, {"subagent_id": "sa-2", "status": "completed"})])
    done, plain = async_delegation.finished_workers_for_session("ui", "conv")
    assert done["model_runs"] == runs and "model_runs" not in plain
