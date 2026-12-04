"""hermes-agent-1ag.1: finished tool rows read in the past tense."""

import pytest

from agent.tool_activity import activity_fields, projected_activity
from agent.tool_purpose_tense import past_tense, past_verb, with_done


@pytest.mark.parametrize(("purpose", "done"), [
    ("Reading gateway.log", "Read gateway.log"),
    ("Searching the web", "Searched the web"),
    ("Writing notes.md", "Wrote notes.md"),
    ("Editing chat_screen.dart", "Edited chat_screen.dart"),
    ("Updating memory", "Updated memory"),
    ("Browsing saved skills", "Browsed saved skills"),
    ("Inspecting an image", "Inspected an image"),
    ("Checking for an existing issue", "Checked for an existing issue"),
    ("Filing an issue", "Filed an issue"),
    ("Running the board widget tests", "Ran the board widget tests"),
    ("Using the browser", "Used the browser"),
    ("Comparing the two replies", "Compared the two replies"),
    ("Copying the build", "Copied the build"),
    ("Playing the clip", "Played the clip"),
    ("Agreeing on a format", "Agreed on a format"),
    ("Stopping the server", "Stopped the server"),
    ("Building the APK", "Built the APK"),
    ("Finding callers", "Found callers"),
])
def test_first_word_goes_to_the_past(purpose, done):
    assert past_tense(purpose) == done


def test_words_it_cannot_place_stay_as_they_are():
    assert past_verb("Sing") == "Sing"
    assert past_verb("ing") == "ing"
    assert past_tense("") == ""


def test_with_done_adds_the_finished_form_only_with_a_purpose():
    assert with_done({"purpose": "Reading a file", "action_category": "read"}) == {
        "purpose": "Reading a file", "action_category": "read", "purpose_done": "Read a file"}
    assert with_done({"action_category": "command"}) == {"action_category": "command"}


def test_live_and_history_labels_carry_the_finished_form():
    assert activity_fields("read_file", {"path": "/x/gateway.log"})["purpose_done"] == "Read gateway.log"
    stored = {"tool_activity": {"purpose": "Checking the deploy script", "action_category": "read"}}
    projected = projected_activity("terminal", {"command": "make"}, stored)
    assert projected["purpose"] == "Checking the deploy script"
    assert projected["purpose_done"] == "Checked the deploy script"
