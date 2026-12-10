"""``assist.branch`` and ``assist.merge_back``: what a new chat is told about the chat it left, and what a
branch concluded. Both ask the ``assist_write`` model once and fall back to plain text built from the
transcript when it does not answer."""

from __future__ import annotations

from typing import Any, Callable, Mapping, Optional

from . import llm, transcript
from .models import WRITE_TASK

MERGE_WORDS = 120
SUMMARY_LINE_CHARS = 140
CONTEXT_ACK = "Understood. I have the background from the earlier chat."

_BRANCH_SYSTEM = """A user is leaving one chat to start a new one about a different topic. Write what the new chat's assistant needs to know about the old chat. Reply with one JSON object and nothing else:

{"context": "150 to 300 tokens of plain prose: what the old chat was about, what was decided or found, names, numbers and constraints that could matter later. No preamble.", "line": "one line, at most 140 characters, saying what this branch is about, for a label", "title": "at most 6 words naming the new chat"}"""

_MERGE_SYSTEM = """A side chat branched off a main chat and is now finished. Write what the side chat concluded, for the user to post back into the main chat. Plain prose, at most 120 words, no preamble, no headings, no bullet list. State conclusions and decisions, not the back-and-forth."""


def _first_words_title(text: str) -> str:
    return transcript.words(" ".join(str(text or "").split()), 6).rstrip("…") or "New topic"


def branch_notes(parent_turns: list[dict[str, Any]], text: str, *, parent_title: str = "", title: str = "",
                 route: Optional[Mapping[str, str]] = None, can_write: bool = True,
                 deadline_s: float = llm.WRITE_DEADLINE_S, call: Optional[Callable[..., Any]] = None) -> dict[str, str]:
    """``{context_note, title, summary}``: the model-only note that opens the new chat, the chat's title,
    and one line about the branch. The note always holds the parent's last two exchanges; the prose
    summary is there when the model answered."""
    reply = None
    if can_write and parent_turns:
        user = (f"Old chat title: {transcript.clip(parent_title, 120) or '(untitled)'}\n\nOld chat:\n"
                f"{transcript.render(parent_turns, max_chars=12000, per_turn=1500)}\n\n"
                f"First message of the new chat:\n{transcript.clip(text, 1500)}")
        reply = llm.json_object(llm.ask(WRITE_TASK, route, _BRANCH_SYSTEM, user, deadline_s=deadline_s,
                                        max_tokens=700, call=call))
    reply = reply or {}
    context = transcript.clip(str(reply.get("context") or ""), 2400)
    name = " ".join(str(title or "").split())[:120] or _first_words_title(str(reply.get("title") or "") or text)
    where = f'"{transcript.clip(parent_title, 120)}"' if parent_title.strip() else "an earlier chat"
    line = transcript.clip(str(reply.get("line") or ""), SUMMARY_LINE_CHARS) or transcript.clip(
        f"Branched from {where}", SUMMARY_LINE_CHARS)
    parts = [f"[Background from {where}, the chat this one branched from. The user does not see this note. "
             "Use it only as background; the user's first message follows.]"]
    if context:
        parts.append(f"Summary of that chat:\n{context}")
    recent = transcript.render(transcript.last_exchanges(parent_turns, 2), max_chars=6000, per_turn=1500)
    if recent:
        parts.append(f"Its last turns:\n{recent}")
    return {"context_note": "\n\n".join(parts), "title": name, "summary": line}


def merge_back_text(branch_turns: list[dict[str, Any]], *, branch_title: str = "",
                    route: Optional[Mapping[str, str]] = None, can_write: bool = True,
                    deadline_s: float = llm.WRITE_DEADLINE_S, call: Optional[Callable[..., Any]] = None) -> str:
    """What the branch concluded, at most 120 words. Fallback: the branch's last answer, cut to fit."""
    if not branch_turns:
        return ""
    reply = None
    if can_write:
        user = (f"Side chat title: {transcript.clip(branch_title, 120) or '(untitled)'}\n\nSide chat:\n"
                f"{transcript.render(branch_turns, max_chars=14000, per_turn=2000)}")
        reply = llm.ask(WRITE_TASK, route, _MERGE_SYSTEM, user, deadline_s=deadline_s, max_tokens=400, call=call)
    if not reply:
        answers = [turn["text"] for turn in branch_turns if turn["role"] == "assistant"]
        reply = answers[-1] if answers else branch_turns[-1]["text"]
    return transcript.words(reply, MERGE_WORDS)
