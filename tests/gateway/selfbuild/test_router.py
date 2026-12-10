"""Routing a request to the app or the gateway, and naming it."""

import pytest

from gateway.selfbuild import router


@pytest.mark.parametrize("request_text,target", [
    ("the model picker flickers when the list reloads", "app"),
    ("the send button is cut off on the Fold cover screen", "app"),
    ("notification tap opens the wrong chat", "app"),
    ("cron jobs run twice after a gateway restart", "gateway"),
    ("the dashboard logs page is blank", "gateway"),
    ("model routing picks the wrong provider for tools", "gateway"),
])
def test_keywords_decide(request_text, target):
    decision = router.classify(request_text)
    assert (decision.target, decision.by) == (target, "keywords")


def test_hint_beats_keywords():
    decision = router.classify("the dashboard button is cut off", hint="app")
    assert (decision.target, decision.by) == ("app", "hint")


def test_recent_chat_breaks_a_silent_request():
    context = "user: the composer overlaps the keyboard on the Fold\nassistant: I see the layout issue"
    assert router.classify("fix this issue I found", context=context).target == "app"


def test_unclear_request_asks_the_model_then_the_owner():
    assert router.classify("fix this issue I found").target is None
    asked = []

    def llm(prompt):
        asked.append(prompt)
        return 'Sure: {"target": "gateway", "kind": "feature", "title": "Remember the last model"}'

    decision = router.classify("make it remember things better", llm=llm)
    assert (decision.target, decision.kind, decision.title, decision.by) == (
        "gateway", "feature", "Remember the last model", "model")
    assert asked and "make it remember things better" in asked[0]


@pytest.mark.parametrize("reply", ["no idea", '{"target": "unknown"}', "{broken", None])
def test_a_useless_model_reply_leaves_the_target_open(reply):
    decision = router.classify("make it better somehow", llm=lambda prompt: reply)
    assert decision.target is None and decision.by == "none"


def test_a_failing_model_call_leaves_the_target_open():
    def llm(prompt):
        raise RuntimeError("no provider")
    assert router.classify("make it better somehow", llm=llm).target is None


@pytest.mark.parametrize("request_text,kind", [
    ("the picker crashes on rotate", "bug"),
    ("add a setting to hide the status bar", "feature"),
    ("what if the drawer showed pinned chats", "idea"),
    ("add retry because sending fails on bad wifi", "bug"),
])
def test_kind(request_text, kind):
    assert router.classify_kind(request_text) == kind


def test_title_is_one_short_capitalized_line():
    assert router.make_title("the picker flickers. It happens on reload.\nmore") == "The picker flickers"
    long = router.make_title("word " * 60)
    assert len(long) <= router.TITLE_MAX and long.endswith("…")
    assert router.make_title("") == "Self-build request"
