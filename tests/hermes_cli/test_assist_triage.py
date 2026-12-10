"""``assist.triage`` logic (OpenSpec ``assist-service``): the rule table, the judge's reply handling,
and the fallback on a late, failed or malformed judge."""

from __future__ import annotations

import threading
import time
from types import SimpleNamespace

import pytest

from hermes_cli.assist import llm, triage

QUICK = {"provider": "sub", "id": "fast-1", "label": "Fast 1 · Sub"}


def _reply(text):
    return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=text))])


def _turns(user_turns):
    out = []
    for n in range(user_turns):
        out += [{"role": "user", "text": f"question {n} about the garden plan", "row_id": 2 * n + 1},
                {"role": "assistant", "text": f"answer {n}", "row_id": 2 * n + 2}]
    return out


@pytest.mark.parametrize("text,kwargs,route,tier", [
    ("what is the capital of France?", {"attachments": 2}, "main", "moderate"),
    ("/model sonnet", {}, "main", "moderate"),
    ("why does this fail?\n```py\nprint(1)\n```", {}, "main", "moderate"),
    ("think hard about how to restructure the billing module", {}, "main", "deep"),
    ("x" * 1300, {}, "main", "deep"),
    ("thanks!", {}, "quick", "trivial"),
    ("quick question: what port does postgres use?", {}, "quick", "lookup"),
    ("fix the login test", {"code_session": True}, "main", "agentic"),
])
def test_route_rules(text, kwargs, route, tier):
    verdict = triage.rule_route(text, attachments=kwargs.get("attachments", 0),
                                code_session=kwargs.get("code_session", False), quick_model=QUICK)
    assert (verdict["route"], verdict["tier"], verdict["source"]) == (route, tier, "rule")
    assert verdict["confidence"] >= triage.LEAVE_MAIN_CONFIDENCE
    assert len(verdict["reason"]) <= 80
    assert verdict["quick_model"] == (QUICK if route == "quick" else None)


def test_route_rules_leave_unclear_prompts_to_the_judge():
    assert triage.rule_route("how do tides work?", attachments=0, code_session=False, quick_model=QUICK) is None
    # "quick" that asks for work is not a quick answer.
    assert triage.rule_route("quickly refactor the parser", attachments=0, code_session=False, quick_model=QUICK) is None


def test_no_quick_model_keeps_a_plain_chat_on_main_without_a_judge_call():
    calls = []
    result = triage.triage("how do tides work?", ["route"], quick_model=None,
                           call=lambda **kw: calls.append(kw) or _reply("{}"))
    assert result["route"]["route"] == "main" and result["route"]["source"] == "rule"
    assert calls == []


def test_first_four_turns_never_drift():
    for user_turns in range(triage.NO_DRIFT_USER_TURNS):
        verdict = triage.rule_drift("tell me about volcanoes instead", user_turns=user_turns)
        assert (verdict["label"], verdict["source"]) == ("continuation", "rule")
    assert triage.rule_drift("tell me about volcanoes instead", user_turns=triage.NO_DRIFT_USER_TURNS) is None


def test_one_judge_call_answers_every_open_key():
    calls = []

    def call(**kwargs):
        calls.append(kwargs)
        return _reply('Sure:\n```json\n{"route": {"route": "quick", "tier": "lookup", "confidence": 0.9, '
                      '"reason": "a simple fact"}, "drift": {"label": "new_topic", "confidence": 0.8, '
                      '"title": "Volcano types and how they erupt in detail", "short": true}}\n```')

    result = triage.triage("what kinds of volcano are there?", ["route", "drift"], turns=_turns(5),
                           quick_model=QUICK, judge_model=QUICK, call=call)
    assert len(calls) == 1
    assert (calls[0]["provider"], calls[0]["model"], calls[0]["task"]) == ("sub", "fast-1", "assist_judge")
    assert calls[0]["timeout"] < llm.JUDGE_DEADLINE_S
    assert result["route"] == {"route": "quick", "tier": "lookup", "confidence": 0.9, "reason": "a simple fact",
                               "source": "judge", "quick_model": QUICK}
    assert result["drift"]["label"] == "new_topic" and result["drift"]["short"] is True
    assert len(result["drift"]["title"].split()) <= 6
    assert isinstance(result["elapsed_ms"], int)


def test_only_wanted_keys_are_answered():
    result = triage.triage("thanks!", ["route"], turns=_turns(6), quick_model=QUICK)
    assert set(result) == {"route", "elapsed_ms"}


@pytest.mark.parametrize("verdict,code_session,expected", [
    ({"route": "quick", "confidence": 0.69, "tier": "lookup"}, False, "main"),     # under the bar
    ({"route": "quick", "confidence": 0.7, "tier": "lookup"}, False, "quick"),
    ({"route": "delegate", "confidence": 0.95, "tier": "agentic"}, False, "main"),  # not a code chat
    ({"route": "delegate", "confidence": 0.95, "tier": "agentic"}, True, "delegate"),
])
def test_judge_leaves_main_only_when_sure_and_possible(verdict, code_session, expected):
    out = triage.judge_route(verdict, code_session=code_session, quick_model=QUICK)
    assert (out["route"], out["source"]) == (expected, "judge")
    assert out["quick_model"] == (QUICK if expected == "quick" else None)


def test_judge_quick_without_a_quick_model_stays_on_main():
    out = triage.judge_route({"route": "quick", "confidence": 0.99}, code_session=True, quick_model=None)
    assert out["route"] == "main"


@pytest.mark.parametrize("reply", ["not json at all", '{"route": {"route": "teleport"}, "drift": {"label": 3}}',
                                   '["route"]', ""])
def test_malformed_judge_reply_is_the_fallback(reply):
    result = triage.triage("how do tides work?", ["route", "drift"], turns=_turns(5), quick_model=QUICK,
                           call=lambda **kw: _reply(reply))
    assert (result["route"]["route"], result["route"]["source"]) == ("main", "fallback")
    assert (result["drift"]["label"], result["drift"]["source"]) == ("continuation", "fallback")


def test_judge_error_is_the_fallback():
    def call(**kwargs):
        raise RuntimeError("provider down")
    result = triage.triage("how do tides work?", ["route", "drift"], turns=_turns(5), quick_model=QUICK, call=call)
    assert result["route"]["source"] == result["drift"]["source"] == "fallback"


def test_half_a_verdict_falls_back_only_for_the_missing_key():
    result = triage.triage("how do tides work?", ["route", "drift"], turns=_turns(5), quick_model=QUICK,
                           call=lambda **kw: _reply('{"drift": {"label": "tangent", "confidence": 0.6}}'))
    assert result["route"]["source"] == "fallback"
    assert (result["drift"]["label"], result["drift"]["source"]) == ("tangent", "judge")


def test_a_judge_that_never_answers_gives_the_fallback_at_the_deadline():
    release = threading.Event()

    def call(**kwargs):
        release.wait(30)
        return _reply('{"route": {"route": "quick", "confidence": 1}}')

    started = time.monotonic()
    try:
        result = triage.triage("how do tides work?", ["route", "drift"], turns=_turns(5), quick_model=QUICK,
                               deadline_s=0.2, call=call)
    finally:
        release.set()
    assert time.monotonic() - started < 5
    assert (result["route"]["route"], result["route"]["source"]) == ("main", "fallback")
    assert (result["drift"]["label"], result["drift"]["source"]) == ("continuation", "fallback")


def test_no_judge_available_is_the_fallback_without_a_call():
    calls = []
    result = triage.triage("how do tides work?", ["route", "drift"], turns=_turns(5), quick_model=QUICK,
                           can_judge=False, call=lambda **kw: calls.append(kw))
    assert calls == [] and result["route"]["source"] == "fallback"


def test_judge_prompt_offers_delegate_only_in_a_code_session():
    plain, _ = triage.judge_prompts("x", ["route"], [], title="", code_session=False)
    code, _ = triage.judge_prompts("x", ["route"], [], title="", code_session=True)
    assert '"delegate"' not in plain and '"delegate"' in code
