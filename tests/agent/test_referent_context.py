"""The app's "[viewing …]" referent block never reaches automatic titles or list previews.

openspec contextual-visual-replies D5: the Android app appends a labelled block naming what was on screen
to the text it sends. Titles and previews must show the owner's exact words. The block grammar mirrors
the app's ``stripReferentContext`` (gen60 ``lib/core/artifacts/design_artifact.dart``); cases marked
"app" are the app's own test vectors.
"""

from __future__ import annotations

import pytest

from agent.referent_context import strip_referent_context, strip_truncated_referent_context
from agent.title_generator import build_title_input, derive_title, is_titleable_user_message
from hermes_state import SessionDB

ARTIFACT = "[viewing artifact]\nproject: hermes-q3\nartifact: slip-brief\nrevision: 2\nhead: no"
SURFACE = "[viewing surface]\nsurface: cmp-1\nrevision: 4"


def wire(words: str, block: str = ARTIFACT) -> str:
    return f"{words}\n\n{block}"  # attachReferentContext


@pytest.mark.parametrize("words", ["soften the headline", "thanks", "  spaced  words \n kept\t", "ünïcode ✓",
                                   "line one\n\nline two"])
@pytest.mark.parametrize("block", [ARTIFACT, SURFACE])
def test_exact_original_words_are_returned(words, block):
    assert strip_referent_context(wire(words, block)) == words


@pytest.mark.parametrize("text", [
    "I was [viewing artifact]\nproject: x\nthen it moved.\n\nok",           # app: mid-message
    "note\n\n[viewing artifact]\nowner: me\ncolour: red",                    # app: unknown fields
    "thanks\n[viewing artifact]\nproject: p\nrevision: 1",                   # app: no blank line
    wire("thanks") + "\nhead: yes",                                           # app: five lines
    "plain [viewing artifact]", "plain words", "",
])
def test_authored_text_is_kept(text):
    assert strip_referent_context(text) == text
    assert strip_truncated_referent_context(text) == text


@pytest.mark.parametrize("cut", range(len("thanks") + 4, len(wire("thanks"))))
def test_a_head_cut_anywhere_inside_the_block_is_removed(cut):
    assert strip_truncated_referent_context(wire("thanks")[:cut]) == "thanks"


def test_a_cut_head_of_authored_text_is_kept():
    text = "see the notes\n\n[viewing artifact]\nowner: me"
    assert strip_truncated_referent_context(text) == text
    assert strip_truncated_referent_context("ends with\n\n[x") == "ends with\n\n[x"


# --- titles -------------------------------------------------------------------------------------------

def test_titles_use_the_owner_words_only():
    message = wire("Draft the Q3 slip briefing")
    assert build_title_input(message) == "Draft the Q3 slip briefing"
    assert derive_title(message) == "Draft the Q3 slip briefing"
    assert "viewing" not in build_title_input(wire("thanks", SURFACE))
    assert is_titleable_user_message(wire("hi"))


# --- previews through the real SQL + shaping path -----------------------------------------------------

@pytest.fixture()
def db(tmp_path):
    session_db = SessionDB(db_path=tmp_path / "state.db")
    yield session_db
    session_db.close()


@pytest.mark.parametrize("words", ["thanks", "soften the headline please", "x" * 50, "y" * 61])
def test_session_preview_is_the_owner_words(db, words):
    db.create_session(session_id="s1", source="tui", model="m")
    db.append_message("s1", role="user", content=wire(words))
    db.append_message("s1", role="assistant", content="ok")
    preview = next(s for s in db.list_sessions_rich() if s["id"] == "s1")["preview"]
    expected = words if len(words) <= 60 else words[:60] + "..."
    assert preview == expected


def test_long_owner_words_preview_is_unchanged(db):
    words = "please soften the headline and keep the Q3 numbers exactly as they are"
    db.create_session(session_id="s1", source="tui", model="m")
    db.append_message("s1", role="user", content=wire(words))
    preview = next(s for s in db.list_sessions_rich() if s["id"] == "s1")["preview"]
    assert preview == words[:60] + "..."


def test_recent_user_message_previews_are_the_owner_words(db):
    db.create_session(session_id="s1", source="tui", model="m")
    db.append_message("s1", role="user", content="first question")
    db.append_message("s1", role="assistant", content="answer")
    db.append_message("s1", role="user", content=wire("thanks, looks good", SURFACE))
    db.append_message("s1", role="assistant", content="glad")
    previews = [m["preview"] for m in db.list_recent_user_messages("s1")]
    assert previews == ["thanks, looks good", "first question"]
