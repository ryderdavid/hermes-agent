"""The assist wire contract against the shapes the Android client is coded to
(``docs/assist-protocol.md`` in hermes-compose; OpenSpec ``assist-service``). Each literal below is that
document's example with real values filled in: it must validate as written, and a field the document
does not have must be refused."""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from tui_gateway.contracts import METHODS
from tui_gateway.contracts.events import MessageCompletePayload
from tui_gateway.contracts.prompt_voice import PromptSubmitParams

MODEL = {"provider": "p", "id": "m", "label": "M"}
SETTINGS = {
    "route": {"quick_model": MODEL, "judge_model": None,
              "candidates": [{**MODEL, "subscription": True, "speed": "fast", "available": True}]},
    "enrich": {"eagerness": 2},
    "capture": {"mode": "suggest", "wiki_path": "/wiki", "available": True},
    "drift": {"available": True},
    "mindmap": {"folder": "Mind Maps", "available": True},
}
ITEM = {"id": "cap_1", "title": "T", "kind": "decision", "body_md": "B", "tags": ["a"], "confidence": 0.8}

DOCUMENTED = [
    ("assist.settings.get", {}, SETTINGS),
    ("assist.settings.set", {"enrich": {"eagerness": 3}}, SETTINGS),
    ("assist.settings.set", SETTINGS, SETTINGS),  # the object it got, sent back
    ("assist.triage",
     {"session_id": "s", "text": "hi", "want": ["route", "drift"], "attachments": 0, "code_session": False},
     {"route": {"route": "quick", "tier": "lookup", "confidence": 0.9, "reason": "a simple fact", "source": "judge",
                "quick_model": MODEL},
      "drift": {"label": "new_topic", "confidence": 0.8, "title": "Tide tables", "short": False, "source": "judge"},
      "elapsed_ms": 412}),
    ("assist.triage", {"session_id": "s", "text": "hi", "want": ["route"]},
     {"route": {"route": "main", "tier": "moderate", "confidence": 0.0, "reason": "no verdict in time",
                "source": "fallback", "quick_model": None}, "elapsed_ms": 2500}),
    ("assist.branch", {"session_id": "s", "text": "hi", "title": "T"},
     {"stored_session_id": "20261210_101010_abc123", "title": "T", "summary": "About T"}),
    ("assist.merge_back", {"session_id": "s", "parent_session_id": "p"}, {"text": "It concluded X."}),
    ("assist.capture", {"session_id": "s", "since_row_id": 12}, {"items": [ITEM], "round_summary": "R"}),
    ("assist.capture", {"session_id": "s"}, {"items": [], "round_summary": ""}),
    ("assist.capture.save", {"session_id": "s", "items": [ITEM]},
     {"saved": [{"path": "_raw/2026-12-10-t.md", "title": "T"}], "refused": []}),
    ("assist.wiki.search", {"query": "q", "limit": 8}, {"hits": [{"path": "A.md", "title": "A", "snippet": "…"}]}),
    ("assist.notes.list", {"kind": "mindmap"},
     {"notes": [{"name": "Trip", "title": "Trip", "modified_at": 1796900000.0, "hash": "ab" * 32, "nodes": 4}]}),
    ("assist.notes.get", {"kind": "mindmap", "name": "Trip"}, {"name": "Trip", "content": "c", "hash": "ab" * 32}),
    ("assist.notes.put", {"kind": "mindmap", "name": "Trip", "content": "c", "base_hash": "ab" * 32},
     {"name": "Trip", "hash": "cd" * 32}),
    ("assist.notes.put", {"kind": "mindmap", "name": "Trip", "content": "c"}, {"name": "Trip", "hash": "cd" * 32}),
    ("assist.notes.delete", {"kind": "mindmap", "name": "Trip"}, {}),
    ("assist.mindmap.expand", {"root": "Trip", "path": ["Flights"], "siblings": ["Hotel"], "children": ["Morning"],
                               "session_id": "s"}, {"children": [{"text": "Visas", "note": "Check early."}, {"text": "Bags"}]}),
    ("assist.mindmap.expand", {"root": "Trip", "path": [], "siblings": [], "children": []}, {"children": []}),
    ("assist.mindmap.from_chat", {"session_id": "s"}, {"title": "Trip", "markdown": "# Trip\n"}),
]


@pytest.mark.parametrize("name,params,result", DOCUMENTED, ids=[f"{n}-{i}" for i, (n, _p, _r) in enumerate(DOCUMENTED)])
def test_documented_shapes_validate(name, params, result):
    contract = METHODS[name]
    contract.params.model_validate(params)
    contract.result.model_validate(result)
    contract.params.model_validate({**params, "profile": "work"})  # every method may be routed to a profile


def test_every_documented_method_is_declared():
    declared = {name for name in METHODS if name.startswith("assist.")}
    assert declared == {name for name, _p, _r in DOCUMENTED}


@pytest.mark.parametrize("name,params", [
    ("assist.triage", {"session_id": "s", "text": "hi", "model": "x"}),
    ("assist.branch", {"session_id": "s", "copy_history": True}),
    ("assist.notes.put", {"kind": "mindmap", "name": "n", "content": "c", "force": True}),
])
def test_unknown_params_are_refused(name, params):
    with pytest.raises(ValidationError):
        METHODS[name].params.model_validate(params)


def test_results_are_closed():
    with pytest.raises(ValidationError):
        METHODS["assist.branch"].result.model_validate(
            {"stored_session_id": "x", "title": "T", "summary": "S", "messages": []})
    with pytest.raises(ValidationError):
        METHODS["assist.triage"].result.model_validate({"route": {"route": "elsewhere"}, "elapsed_ms": 1})


def test_prompt_submit_takes_a_route_and_message_complete_says_who_answered():
    for route in ("quick", "delegate"):
        PromptSubmitParams.model_validate({"session_id": "s", "text": "hi", "route": route})
    PromptSubmitParams.model_validate({"session_id": "s", "text": "hi"})
    who = {"provider": "p", "id": "m", "label": "M", "route": "quick"}
    assert MessageCompletePayload.model_validate({"text": "ok", "status": "complete", "answered_by": who}).answered_by
    MessageCompletePayload.model_validate({"text": "ok", "status": "complete"})
    with pytest.raises(ValidationError):
        MessageCompletePayload.model_validate({"text": "ok", "answered_by": {"provider": "p"}})
