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


def _spoken(clock):
    """A watched agent that opened the turn with a sentence, as the prompt asks."""
    agent = _watched()
    step_narration.begin_turn(agent, clock)
    step_narration.note_interim(agent, "Finding the three largest Dart files.", clock)
    return agent


def test_a_first_call_with_no_opening_sentence_asks_for_one_on_its_result():
    agent, clock = _watched(), Clock()
    step_narration.begin_turn(agent, clock)
    assert step_narration.before_tool_result(agent, clock) is True
    message = {"role": "tool", "tool_call_id": "c1", "content": "ok"}
    attach_to_tool_message(agent, message)
    assert "has seen nothing since their message" in message["content"]
    assert "what you are doing for them" in message["content"]
    # One note per silence: the next quiet calls wait for the usual rule.
    assert [step_narration.before_tool_result(agent, clock) for _ in range(4)] == [False] * 4


def test_an_opening_sentence_means_no_opening_note():
    clock = Clock()
    agent = _spoken(clock)
    assert step_narration.before_tool_result(agent, clock) is False
    assert pop_plugin_notices(agent) == ""


def test_six_quiet_calls_queue_one_note_on_the_next_tool_result():
    clock = Clock()
    agent = _spoken(clock)
    queued = [step_narration.before_tool_result(agent, clock) for _ in range(8)]
    assert queued == [False] * 5 + [True, False, False]
    message = {"role": "tool", "tool_call_id": "c6", "content": "ok"}
    attach_to_tool_message(agent, message)
    assert message["content"].startswith("ok\n\n[note from Hermes: the user is watching")
    assert "one sentence" in message["content"]
    assert pop_plugin_notices(agent) == ""  # delivered once


def test_ninety_seconds_of_silence_nudges_even_after_one_call():
    clock = Clock()
    agent = _spoken(clock)
    clock.t += 95
    assert step_narration.before_tool_result(agent, clock) is True
    assert "1 min" in pop_plugin_notices(agent)


def test_interim_text_resets_the_silence():
    clock = Clock()
    agent = _spoken(clock)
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
    # The new turn has not spoken yet, so its first call asks for an opening sentence again.
    assert step_narration.before_tool_result(agent, clock) is True
    assert "has seen nothing since their message" in pop_plugin_notices(agent)


def test_headless_runs_never_see_the_note():
    agent, clock = SimpleNamespace(interim_assistant_callback=None), Clock()
    step_narration.begin_turn(agent, clock)
    clock.t += 600
    assert not any(step_narration.before_tool_result(agent, clock) for _ in range(20))
    assert pop_plugin_notices(agent) == ""


# ── steps: one live card per step on the clients ───────────────────────────────────────────────


def test_a_sentence_opens_a_step_and_batches_without_one_join_it():
    agent = _watched()
    step_narration.begin_turn(agent)
    assert step_narration.current_step(agent) is None
    step_narration.note_interim(agent, "Comparing the app's request with the gateway. Then I'll fix it.")
    first = step_narration.begin_batch(agent, 2)
    assert first == {"id": "1", "text": "Comparing the app's request with the gateway.", "calls": 2}
    joined = step_narration.begin_batch(agent, 3)
    assert joined == {"id": "1", "text": "Comparing the app's request with the gateway.", "calls": 5}
    step_narration.note_interim(agent, "Running the widget tests now.")
    assert step_narration.begin_batch(agent, 1) == {"id": "2", "text": "Running the widget tests now.", "calls": 1}
    assert step_narration.current_step(agent)["id"] == "2"


def test_a_first_batch_with_no_sentence_is_a_step_without_text_and_turns_start_over():
    agent = _watched()
    step_narration.begin_turn(agent)
    assert step_narration.begin_batch(agent, 1) == {"id": "1", "text": None, "calls": 1}
    step_narration.begin_turn(agent)
    assert step_narration.current_step(agent) is None
    assert step_narration.begin_batch(agent, 2)["id"] == "1"


def test_step_line_is_the_first_sentence_on_one_line():
    assert step_narration.step_line("Reading the log.\n\nThen fixing it.") == "Reading the log."
    long = step_narration.step_line("word " * 80)
    assert len(long) <= step_narration.STEP_TEXT_MAX_CHARS and long.endswith("…")


def test_a_step_names_the_action_not_the_backstory_before_it():
    """hermes-agent-1ag.20: a worker's row read 'Run 1 wrote nothing because…' while it re-ran."""
    pick = step_narration.step_sentence
    assert pick("The first run stopped after one turn, so no file was written. Re-running once with that "
                "feedback.") == "Re-running once with that feedback."
    assert pick("Comparing the app's request with the gateway. Then I'll fix it.") == (
        "Comparing the app's request with the gateway.")
    assert pick("Starting the build. This should take a minute.") == "Starting the build."
    assert pick("Running the widget tests now.") == "Running the widget tests now."
    assert pick("") == ""


def test_a_backstory_first_message_opens_its_step_with_the_action():
    agent = _watched()
    step_narration.begin_turn(agent)
    step_narration.note_interim(agent, "Run 1 wrote nothing because headless mode denied a shell call. "
                                       "Re-running with write_file only.")
    assert step_narration.begin_batch(agent, 1)["text"] == "Re-running with write_file only."


def test_result_line_skips_media_lines():
    """hermes-agent-1ag.20: a thread row read 'MEDIA:/Users/ryder/.hermes/cache/…' as its outcome."""
    summary = "MEDIA:/Users/ryder/.hermes/cache/scratch/selfcards2/gemini-4-neon.html\n\nNeon printed on one page."
    assert step_narration.result_line(summary) == "Neon printed on one page."
    assert step_narration.result_line("MEDIA:/a.html") == ""
