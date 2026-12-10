"""Branch and merge-back text (OpenSpec ``assist-service``): what a branch is told about its parent, and
the plain fallbacks when the writer model does not answer."""

from __future__ import annotations

from types import SimpleNamespace

from hermes_cli.assist import branching, transcript

ROUTE = {"provider": "sub", "id": "writer", "label": "Writer"}


def _reply(text):
    return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=text))])


def _turns(n=4):
    out = []
    for i in range(n):
        out += [{"role": "user", "text": f"question {i} about the boat trailer", "row_id": None},
                {"role": "assistant", "text": f"answer {i}: use the galvanised one", "row_id": None}]
    return out


def test_visible_turns_drop_tool_hidden_and_model_only_rows():
    messages = [
        {"role": "user", "content": "hello", "_row_id": 1},
        {"role": "assistant", "content": "", "tool_calls": [{}], "_row_id": 2},
        {"role": "tool", "content": "result", "_row_id": 3},
        {"role": "user", "content": "[surface action]", "display_kind": "hidden", "_row_id": 4},
        {"role": "user", "content": "summary", "display_metadata": {"model_only": True}, "_row_id": 5},
        {"role": "assistant", "content": [{"type": "text", "text": "hi there"}], "_row_id": 6},
    ]
    assert transcript.visible_turns(messages) == [
        {"role": "user", "text": "hello", "row_id": 1}, {"role": "assistant", "text": "hi there", "row_id": 6}]
    assert transcript.visible_turns(messages, after_row_id=1) == [{"role": "assistant", "text": "hi there", "row_id": 6}]


def test_branch_note_has_the_summary_and_the_last_two_exchanges():
    calls = []

    def call(**kwargs):
        calls.append(kwargs)
        return _reply('{"context": "They compared boat trailers and chose galvanised steel.", '
                      '"line": "Winter storage for the boat", "title": "Winter boat storage"}')

    notes = branching.branch_notes(_turns(), "where should I store it over winter?", parent_title="Boat trailer",
                                   route=ROUTE, call=call)
    assert calls[0]["task"] == "assist_write" and (calls[0]["provider"], calls[0]["model"]) == ("sub", "writer")
    note = notes["context_note"]
    assert "They compared boat trailers and chose galvanised steel." in note
    assert "question 3" in note and "question 2" in note and "question 1" not in note
    assert "does not see this note" in note
    assert notes["title"] == "Winter boat storage" and notes["summary"] == "Winter storage for the boat"


def test_branch_falls_back_to_the_last_turns_when_the_writer_is_silent():
    def call(**kwargs):
        raise TimeoutError
    notes = branching.branch_notes(_turns(), "where should I store it over winter, exactly?",
                                   parent_title="Boat trailer", route=ROUTE, call=call)
    assert "Summary of that chat" not in notes["context_note"]
    assert "question 3" in notes["context_note"]
    assert notes["title"] == "where should I store it over"
    assert notes["summary"] == 'Branched from "Boat trailer"'


def test_a_given_title_wins():
    notes = branching.branch_notes(_turns(), "x", title="  My   title ", can_write=False)
    assert notes["title"] == "My title"


def test_merge_back_is_at_most_120_words():
    long = " ".join(f"word{i}" for i in range(400))
    text = branching.merge_back_text(_turns(), route=ROUTE, call=lambda **kw: _reply(long))
    assert len(text.rstrip("…").split()) <= branching.MERGE_WORDS


def test_merge_back_falls_back_to_the_last_answer():
    text = branching.merge_back_text(_turns(), route=ROUTE, call=lambda **kw: _reply(""))
    assert text == "answer 3: use the galvanised one"
    assert branching.merge_back_text([], route=ROUTE) == ""
