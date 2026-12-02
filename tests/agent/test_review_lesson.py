"""The self-improvement card's lesson (agent/review_lesson.py), driven through the real background-review
worker: only applied changes are explained, one record is stored per review before clients hear of it, and
a reopened chat replays that record without another model call."""

from __future__ import annotations

import json
import os
from types import SimpleNamespace

import pytest

from agent import background_review as br
from agent.review_lesson import REVIEW_DISPLAY_KIND, review_summary_payload, validate_lesson

LESSON = {"headline": "Name your fork as the merge destination",
          "explanation": "Handoffs now name Ryder's fork and its target branch. Upstream is only for "
                         "changes that were explicitly approved for it."}


@pytest.fixture
def fast_route(monkeypatch):
    with open(os.path.join(os.environ["HERMES_HOME"], "config.yaml"), "w", encoding="utf-8") as fh:
        fh.write("auxiliary:\n  activity_summary:\n    provider: custom\n    model: fast-x\n"
                 "    base_url: http://127.0.0.1:9/v1\n    timeout: 3\n")
    calls: list[dict] = []
    replies: list = []

    def fake_call_llm(**kwargs):
        calls.append(kwargs)
        reply = replies.pop(0) if replies else TimeoutError("fast route timed out")
        if isinstance(reply, BaseException):
            raise reply
        return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=reply))])

    monkeypatch.setattr("agent.auxiliary_client.call_llm", fake_call_llm)
    return SimpleNamespace(calls=calls, replies=replies)


@pytest.fixture
def db(tmp_path):
    from hermes_state import SessionDB
    store = SessionDB(tmp_path / "state.db")
    store.create_session(session_id="chat", source="desktop")
    store.append_message("chat", "user", "Open the PR")
    store.append_message("chat", "assistant", "Opened it against upstream.")
    yield store
    store.close()


def _agent(db, delivered):
    return SimpleNamespace(
        _safe_print=lambda *_a, **_k: None, background_review_callback=delivered.append,
        memory_notifications="on", _session_db=db, session_id="chat", provider="custom", model="main",
        client=None, _emit_auxiliary_failure=lambda *_a: None)


def _call(tcid, tool, args):
    return {"role": "assistant", "content": "", "tool_calls": [
        {"id": tcid, "type": "function", "function": {"name": tool, "arguments": json.dumps(args)}}]}


def _result(tcid, payload):
    return {"role": "tool", "tool_call_id": tcid, "content": json.dumps(payload)}


PATCH_ARGS = {"action": "patch", "name": "github-pr-workflow", "old_string": "Target the upstream repo.",
              "new_string": "Name Ryder's fork and its target branch in every handoff."}
APPLIED_PATCH = [_call("r1", "skill_manage", PATCH_ARGS), _result("r1", {
    "success": True, "message": "Patched SKILL.md in skill 'github-pr-workflow' (1 replacement).",
    "_change": {"old": PATCH_ARGS["old_string"], "new": PATCH_ARGS["new_string"]}})]


def _run_review(monkeypatch, agent, review_messages, snapshot=()):
    def fake_fork(_agent, _snapshot, _prompt, _cfg, _run, st, *_a, **_k):
        st.review_messages = list(review_messages)
    monkeypatch.setattr(br, "_run_review_fork", fake_fork)
    br._run_review_in_thread(agent, list(snapshot), "<review prompt>")


def _stored(db):
    from gateway.session_controls import display_projection
    rows = db.get_messages_as_conversation("chat", include_compacted=True, include_row_ids=True)
    return display_projection(rows, None)


def test_applied_skill_change_gets_a_lesson_stored_before_delivery(monkeypatch, fast_route, db):
    fast_route.replies.append(json.dumps(LESSON))
    seen_at_delivery: list = []
    delivered: list = []
    agent = _agent(db, delivered)
    agent.background_review_callback = lambda message: (seen_at_delivery.append(_stored(db)), delivered.append(message))

    _run_review(monkeypatch, agent, APPLIED_PATCH)

    (message,) = delivered
    payload = review_summary_payload(message)
    assert payload["headline"] == LESSON["headline"] and payload["explanation"] == LESSON["explanation"]
    assert payload["text"] == str(message) and "github-pr-workflow" in payload["text"]  # legacy receipt
    assert payload["review_id"]
    # Stored first, then delivered, with the same identity and text.
    (row,) = [m for m in seen_at_delivery[0] if m.get("display_kind") == REVIEW_DISPLAY_KIND]
    assert row["display_metadata"] == payload and row["text"] == payload["text"]
    # The evidence was the applied before/after, not the whole chat.
    sent = json.loads(fast_route.calls[0]["messages"][1]["content"])
    assert sent == {"changes": [{"kind": "skill", "name": "github-pr-workflow", "action": "patch",
                                 "before": PATCH_ARGS["old_string"], "after": PATCH_ARGS["new_string"]}]}


def test_reopen_replays_the_same_card_once_without_a_model_call(monkeypatch, fast_route, db):
    fast_route.replies.append(json.dumps(LESSON))
    delivered: list = []
    _run_review(monkeypatch, _agent(db, delivered), APPLIED_PATCH)
    first, second = _stored(db), _stored(db)
    cards = [m for m in first if m.get("display_kind") == REVIEW_DISPLAY_KIND]
    assert len(cards) == 1 and first == second
    assert [m["role"] for m in first] == ["user", "assistant", "assistant"]  # after the reviewed turn
    assert len(fast_route.calls) == 1


def test_same_text_reviews_stay_distinct(monkeypatch, fast_route, db):
    delivered: list = []
    for _ in range(2):
        _run_review(monkeypatch, _agent(db, delivered), APPLIED_PATCH)  # both time out: receipt only
    ids = [review_summary_payload(m)["review_id"] for m in delivered]
    assert str(delivered[0]) == str(delivered[1]) and len(set(ids)) == 2
    cards = [m for m in _stored(db) if m.get("display_kind") == REVIEW_DISPLAY_KIND]
    assert [c["display_metadata"]["review_id"] for c in cards] == ids


def test_timeout_leaves_one_truthful_receipt(monkeypatch, fast_route, db):
    delivered: list = []
    _run_review(monkeypatch, _agent(db, delivered), APPLIED_PATCH)
    (message,) = delivered
    payload = review_summary_payload(message)
    assert "headline" not in payload and "explanation" not in payload
    assert payload["text"] == str(message) and payload["receipt"]
    assert len(fast_route.calls) == 1


@pytest.mark.parametrize("messages", [
    # Rolled-back batch: success False.
    [_call("b1", "skill_manage", {"action": "patch", "name": "x", "operations": [PATCH_ARGS]}),
     _result("b1", {"success": False, "error": "operations[0] failed — batch aborted, all touched skills rolled back."})],
    # Staged for approval, not applied.
    [_call("s1", "memory", {"action": "add", "target": "memory", "content": "Prefer the fork"}),
     _result("s1", {"success": True, "staged": True, "message": "Staged for approval."})],
    # Batch whose ops did not apply.
    [_call("b2", "skill_manage", {"action": "patch", "name": "x", "operations": [PATCH_ARGS]}),
     _result("b2", {"success": True, "operations_applied": 0, "results": []})],
])
def test_unapplied_changes_never_claim_a_lesson(monkeypatch, fast_route, db, messages):
    fast_route.replies.append(json.dumps(LESSON))
    delivered: list = []
    _run_review(monkeypatch, _agent(db, delivered), messages)
    assert fast_route.calls == []
    assert all("headline" not in review_summary_payload(m) for m in delivered)


def test_empty_review_spends_no_model_call(monkeypatch, fast_route, db):
    delivered: list = []
    _run_review(monkeypatch, _agent(db, delivered), [{"role": "assistant", "content": "Nothing to save."}])
    assert delivered == [] and fast_route.calls == []
    assert not [m for m in _stored(db) if m.get("display_kind") == REVIEW_DISPLAY_KIND]


def test_inherited_results_are_not_evidence(monkeypatch, fast_route, db):
    delivered: list = []
    _run_review(monkeypatch, _agent(db, delivered), APPLIED_PATCH, snapshot=APPLIED_PATCH)
    assert delivered == [] and fast_route.calls == []


@pytest.mark.parametrize("parsed", [
    {"headline": "", "explanation": ""},
    {"headline": "Learned", "explanation": "One."},
    {"headline": "Use the fork", "explanation": "One. Two. Three."},
    {"headline": "See https://x.example", "explanation": "Fine."},
    "not a dict",
])
def test_unsupported_lessons_fall_back(parsed):
    assert validate_lesson(parsed) is None


def test_legacy_string_callbacks_keep_their_shape():
    assert review_summary_payload("💾 Self-improvement review: Memory updated") == {
        "text": "💾 Self-improvement review: Memory updated"}
