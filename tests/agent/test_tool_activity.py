"""Purpose-first tool activity labels (agent/tool_activity.py): deterministic categories, the bounded fast
refinement for ambiguous calls, and one stored label replayed by the history projection."""

from __future__ import annotations

import json
import threading
from types import SimpleNamespace

import pytest

from agent import tool_activity as ta
from tests.waiting import wait_until


def _reply(content: str):
    return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=content))])


@pytest.fixture
def fast_route(tmp_path, monkeypatch):
    """A pinned ``auxiliary.activity_summary`` route in the isolated home; the provider call is faked."""
    import os
    home = os.environ["HERMES_HOME"]
    with open(os.path.join(home, "config.yaml"), "w", encoding="utf-8") as fh:
        fh.write("auxiliary:\n  activity_summary:\n    provider: custom\n    model: fast-x\n"
                 "    base_url: http://127.0.0.1:9/v1\n    timeout: 3\n")
    calls: list[dict] = []
    replies: list = []

    def fake_call_llm(**kwargs):
        calls.append(kwargs)
        reply = replies.pop(0) if replies else TimeoutError("fast route timed out")
        if isinstance(reply, BaseException):
            raise reply
        return _reply(reply)

    monkeypatch.setattr("agent.auxiliary_client.call_llm", fake_call_llm)
    return SimpleNamespace(calls=calls, replies=replies)


@pytest.fixture
def db(tmp_path):
    from hermes_state import SessionDB
    store = SessionDB(tmp_path / "state.db")
    store.create_session(session_id="chat", source="desktop")
    yield store
    store.close()


# ── deterministic labels ───────────────────────────────────────────────────────────────────


@pytest.mark.parametrize(("name", "args", "expected"), [
    ("skill_view", {"name": "github-pr-workflow"}, {"action_category": "read_skill",
                                                    "purpose": "Reading the github-pr-workflow skill"}),
    ("vision_analyze", {"image_url": "/tmp/shot.png"}, {"action_category": "inspect_image",
                                                        "purpose": "Inspecting an image"}),
    ("terminal", {"command": "cd repo && gh issue list --search 'crash on resume'"},
     {"action_category": "search", "purpose": "Checking for an existing issue"}),
    ("terminal", {"command": "gh issue create --title 'Crash on resume' --body x"},
     {"action_category": "file_bug", "purpose": "Filing an issue"}),
    ("terminal", {"command": "make test"}, {"action_category": "command"}),
    ("browser_click", {"ref": "@e3"}, {"action_category": "browser", "purpose": "Using the browser"}),
    ("some_mcp_tool", {"q": 1}, {}),
])
def test_known_actions_get_deterministic_labels(name, args, expected):
    assert ta.activity_fields(name, args) == expected


def test_lookup_and_filing_never_share_a_label():
    lookup = ta.activity_fields("terminal", {"command": "gh issue list --state open"})
    filing = ta.activity_fields("terminal", {"command": "gh issue list || gh issue create -t x"})
    assert lookup["action_category"] == "search" and filing["action_category"] == "file_bug"
    # Labels describe the attempt; the authoritative row status reports success.
    assert filing["purpose"].startswith("Filing")


def test_only_unlabelled_multipurpose_calls_are_enriched():
    assert ta.needs_enrichment("terminal", {"command": "make test"})
    assert not ta.needs_enrichment("terminal", {"command": "gh issue create -t x"})
    assert not ta.needs_enrichment("skill_view", {"name": "x"})


# ── validation ─────────────────────────────────────────────────────────────────────────────


@pytest.mark.parametrize("purpose", [
    "Filed the bug report", "checking\nsomething", "Running " + "x" * 80, "Opening https://example.com",
    "Using sk-ant-api03-" + "A" * 40, 42,
])
def test_unusable_purposes_are_rejected(purpose):
    assert ta.clean_purpose(purpose) == ""


def test_invalid_category_keeps_the_deterministic_one():
    assert ta.validate_enrichment({"purpose": "running the test suite", "action_category": "rocket"}, "command") == {
        "purpose": "Running the test suite", "action_category": "command"}


# ── fast enrichment ────────────────────────────────────────────────────────────────────────


def test_batch_sends_only_redacted_truncated_input(fast_route):
    secret = "sk-ant-api03-" + "Z" * 60
    fast_route.replies.append(json.dumps({"items": [
        {"id": "0", "purpose": "Checking for an existing bug report", "action_category": "search"},
        {"id": "1", "purpose": "Filed it", "action_category": "file_bug"},
        {"id": "9", "purpose": "Inventing a call", "action_category": "other"},
    ]}))
    accepted = ta.enrich_batch([("c1", "terminal", {"command": f"ANTHROPIC_API_KEY={secret} ./tracker find crash"}),
                                ("c2", "execute_code", {"code": "x" * 5000})], {"provider": "custom"})
    assert accepted == {"c1": {"purpose": "Checking for an existing bug report", "action_category": "search"}}
    (call,) = fast_route.calls
    assert call["task"] == "activity_summary"
    sent = call["messages"][1]["content"]
    assert secret not in sent
    assert len(json.loads(sent)["items"][1]["input"]) <= 240


@pytest.mark.parametrize("reply", ["not json", json.dumps({"items": "nope"}), TimeoutError("slow")])
def test_invalid_or_unavailable_model_leaves_the_fallback(fast_route, reply):
    fast_route.replies.append(reply)
    assert ta.enrich_batch([("c1", "terminal", {"command": "make test"})], None) == {}


def test_no_fast_route_means_no_model_call(monkeypatch):
    called = []
    monkeypatch.setattr("agent.auxiliary_client.call_llm", lambda **kw: called.append(kw))
    # auto + no distinct fast model: the main model is never used for labels.
    assert not ta.fast_route_available({"provider": "auto", "model": "main"})
    tracker = ta.ToolActivityTracker(SimpleNamespace(provider="auto", model="main", _session_db=None, session_id="s"))
    assert tracker.start("c1", "terminal", {"command": "make test"}) == {"action_category": "command"}
    worker = tracker._batcher._worker  # the route is probed off the tool thread; let it finish
    if worker is not None:
        worker.join(5)
    assert called == []


def test_disabled_task_skips_enrichment(fast_route):
    import os
    with open(os.path.join(os.environ["HERMES_HOME"], "config.yaml"), "a", encoding="utf-8") as fh:
        fh.write("    enabled: false\n")
    assert not ta.fast_route_available({"provider": "custom"})


# ── producer lifecycle: live frames, stored row, history replay ───────────────────────────


def _store_call(db, call_id, command, result='{"output": "", "exit_code": 0}'):
    db.append_message("chat", "assistant", "", tool_calls=[{"id": call_id, "type": "function", "function": {
        "name": "terminal", "arguments": json.dumps({"command": command})}}])
    db.append_message("chat", "tool", result, tool_name="terminal", tool_call_id=call_id)


def _history(db):
    from gateway.session_controls import display_projection
    rows = db.get_messages_as_conversation("chat", include_compacted=True, include_row_ids=True)
    return [m for m in display_projection(rows, None) if m.get("role") == "tool"]


def test_enrichment_landing_mid_call_is_stored_at_completion_and_replayed(fast_route, db):
    fast_route.replies.append(json.dumps({"items": [
        {"id": "0", "purpose": "Checking for an existing bug report", "action_category": "search"}]}))
    published: list[tuple[str, dict]] = []
    landed = threading.Event()
    agent = SimpleNamespace(provider="custom", model="main", _session_db=db, session_id="chat")
    tracker = ta.tracker_for(agent, publish=lambda event, payload: (published.append((event, payload)), landed.set()))

    start = tracker.start("call_1", "terminal", {"command": "./tracker find 'crash on resume'"})
    assert start == {"action_category": "command"}  # the honest default, shown immediately
    assert landed.wait(5)
    assert published == [("tool.purpose", {"tool_id": "call_1", "name": "terminal",
                                           "purpose": "Checking for an existing bug report",
                                           "action_category": "search"})]

    _store_call(db, "call_1", "./tracker find 'crash on resume'")  # the executor's flush, then completion
    complete = tracker.complete("call_1", "terminal", {"command": "./tracker find 'crash on resume'"})
    assert complete == {"action_category": "search", "purpose": "Checking for an existing bug report"}

    (row,) = _history(db)
    assert (row["tool_call_id"], row["purpose"], row["action_category"]) == (
        "call_1", "Checking for an existing bug report", "search")
    assert len(fast_route.calls) == 1  # replay never recomputes


def test_enrichment_landing_after_completion_updates_the_stored_row(fast_route, db, monkeypatch):
    gate = threading.Event()
    fast_route.replies.append(json.dumps({"items": [
        {"id": "0", "purpose": "Running the release checks", "action_category": "command"}]}))
    real = ta.enrich_batch
    monkeypatch.setattr(ta, "enrich_batch", lambda items, rt: (gate.wait(5), real(items, rt))[1])
    agent = SimpleNamespace(provider="custom", model="main", _session_db=db, session_id="chat")
    tracker = ta.tracker_for(agent)
    tracker.start("call_2", "terminal", {"command": "make release-check"})
    _store_call(db, "call_2", "make release-check", result='{"output": "boom", "exit_code": 2}')
    assert tracker.complete("call_2", "terminal", {"command": "make release-check"}) == {"action_category": "command"}
    gate.set()
    wait_until(lambda: _history(db)[0].get("purpose") == "Running the release checks", timeout=5)
    (row,) = _history(db)
    assert row["action_category"] == "command"
    # The stored result (the failed receipt) is untouched by the label.
    stored = db.get_messages_as_conversation("chat")[-1]
    assert stored["content"] == '{"output": "boom", "exit_code": 2}'


def test_reused_call_id_does_not_inherit_an_earlier_label(fast_route, db):
    landed = threading.Event()
    fast_route.replies.append(json.dumps({"items": [
        {"id": "0", "purpose": "Running the test suite", "action_category": "command"}]}))
    agent = SimpleNamespace(provider="custom", model="main", _session_db=None, session_id="chat")
    tracker = ta.tracker_for(agent, publish=lambda *_: landed.set())
    tracker.start("dup", "terminal", {"command": "make test"})
    assert landed.wait(5)
    tracker.start("dup", "skill_view", {"name": "x"})
    assert tracker.complete("dup", "skill_view", {"name": "x"}) == {
        "action_category": "read_skill", "purpose": "Reading the x skill"}


def test_history_without_enrichment_keeps_legacy_shape(db):
    db.append_message("chat", "assistant", "", tool_calls=[{"id": "v1", "type": "function", "function": {
        "name": "vision_analyze", "arguments": json.dumps({"image_url": "/tmp/a.png"})}}])
    db.append_message("chat", "tool", '{"analysis": "a cat"}', tool_name="vision_analyze", tool_call_id="v1")
    (row,) = _history(db)
    assert row["name"] == "vision_analyze" and row["args"] == {"image_url": "/tmp/a.png"}
    assert (row["purpose"], row["action_category"]) == ("Inspecting an image", "inspect_image")
