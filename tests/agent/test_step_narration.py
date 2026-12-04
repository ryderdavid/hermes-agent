"""hermes-agent-1ag.1: a watching user gets one nudge per long silence; headless runs never do."""

from types import SimpleNamespace

from agent import step_narration
from agent.plugin_live_notes import attach_to_tool_message, pop_plugin_notices


class Clock:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t


def _watched():
    return SimpleNamespace(interim_assistant_callback=lambda *a, **k: None)


def test_six_quiet_calls_queue_one_note_on_the_next_tool_result():
    agent, clock = _watched(), Clock()
    step_narration.begin_turn(agent, clock)
    queued = [step_narration.before_tool_result(agent, clock) for _ in range(8)]
    assert queued == [False] * 5 + [True, False, False]
    message = {"role": "tool", "tool_call_id": "c6", "content": "ok"}
    attach_to_tool_message(agent, message)
    assert message["content"].startswith("ok\n\n[note from Hermes: the user is watching")
    assert "one sentence" in message["content"]
    assert pop_plugin_notices(agent) == ""  # delivered once


def test_ninety_seconds_of_silence_nudges_even_after_one_call():
    agent, clock = _watched(), Clock()
    step_narration.begin_turn(agent, clock)
    clock.t += 95
    assert step_narration.before_tool_result(agent, clock) is True
    assert "1 min" in pop_plugin_notices(agent)


def test_interim_text_resets_the_silence():
    agent, clock = _watched(), Clock()
    step_narration.begin_turn(agent, clock)
    for _ in range(5):
        step_narration.before_tool_result(agent, clock)
    step_narration.note_interim(agent, clock)
    assert [step_narration.before_tool_result(agent, clock) for _ in range(5)] == [False] * 5
    assert step_narration.before_tool_result(agent, clock) is True


def test_a_new_turn_starts_a_fresh_count():
    agent, clock = _watched(), Clock()
    step_narration.begin_turn(agent, clock)
    for _ in range(6):
        step_narration.before_tool_result(agent, clock)
    pop_plugin_notices(agent)
    step_narration.begin_turn(agent, clock)
    assert [step_narration.before_tool_result(agent, clock) for _ in range(6)][-1] is True


def test_headless_runs_never_see_the_note():
    agent, clock = SimpleNamespace(interim_assistant_callback=None), Clock()
    step_narration.begin_turn(agent, clock)
    clock.t += 600
    assert not any(step_narration.before_tool_result(agent, clock) for _ in range(20))
    assert pop_plugin_notices(agent) == ""
