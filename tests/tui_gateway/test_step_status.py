"""hermes-agent-1ag.1: one current-step line, interim text first, purposes only in the gaps."""

from tui_gateway import step_status


class Clock:
    def __init__(self):
        self.t = 50.0

    def __call__(self):
        return self.t


def test_interim_first_sentence_is_the_step():
    session, sent = {}, []
    assert step_status.on_interim(session, sent.append, "Reading the gateway log to find the 401.  Then I'll fix it.")
    assert sent == [{"kind": "step", "text": "Reading the gateway log to find the 401."}]


def test_purpose_waits_while_the_model_spoke_recently_then_fills_in():
    session, sent, clock = {}, [], Clock()
    step_status.on_interim(session, sent.append, "Checking the deploy.", clock)
    clock.t += 30
    assert not step_status.on_purpose(session, sent.append, "Running the test gate", clock)
    clock.t += 61
    assert step_status.on_purpose(session, sent.append, "Running the test gate", clock)
    assert [p["text"] for p in sent] == ["Checking the deploy.", "Running the test gate"]


def test_purpose_is_the_step_when_the_model_never_spoke_and_repeats_are_dropped():
    session, sent = {}, []
    step_status.on_purpose(session, sent.append, "Reading files")
    step_status.on_purpose(session, sent.append, "Reading files")
    step_status.on_purpose(session, sent.append, "Searching the web")
    assert [p["text"] for p in sent] == ["Reading files", "Searching the web"]


def test_long_text_is_cut_to_one_line():
    line = step_status.step_line("word " * 80)
    assert len(line) <= step_status.MAX_CHARS and line.endswith("…") and "\n" not in line


def test_end_turn_lets_the_same_step_be_sent_again():
    session, sent = {}, []
    step_status.on_purpose(session, sent.append, "Reading files")
    step_status.end_turn(session)
    step_status.on_purpose(session, sent.append, "Reading files")
    assert len(sent) == 2


def test_no_session_sends_nothing():
    sent = []
    assert not step_status.on_interim(None, sent.append, "x")
    assert not step_status.on_purpose(None, sent.append, "x")
    assert sent == []


def test_interim_step_skips_the_backstory_sentence():
    """hermes-agent-1ag.20: the status line names what runs now, not why the last try failed."""
    session, sent = {}, []
    step_status.on_interim(session, sent.append, "The print check said 2 pages. Re-checking the page count.")
    assert sent[-1] == {"kind": "step", "text": "Re-checking the page count."}
