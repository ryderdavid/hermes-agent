"""``assist.*`` RPC methods (OpenSpec ``assist-service``) through the real dispatcher, against a temp
home, a temp session store and a temp wiki. The provider inventory and the model call are fakes: no
network, no real config, no real vault."""

from __future__ import annotations

import json
import threading
from types import SimpleNamespace

import hermes_yaml as yaml
import pytest

from hermes_cli.assist import llm, models
from hermes_state import SessionDB
from tui_gateway import server

SUB = models.SUBSCRIPTION_PROVIDERS[0]
ROWS = [{"slug": SUB, "name": "Sub", "models": ["claude-sonnet-9[1m]", "claude-haiku-9[1m]"]},
        {"slug": "openrouter", "name": "OpenRouter", "models": ["vendor/tiny-flash"]}]
MAP = "---\nhermes-mindmap: 1\n---\n\n# Trip\n\n- Flights\n"


class FakeModel:
    """Stands in for ``call_llm``: answers by task, records every call."""

    def __init__(self):
        self.calls: list[dict] = []
        self.replies: dict[str, object] = {}

    def __call__(self, **kwargs):
        self.calls.append(kwargs)
        reply = self.replies.get(kwargs["task"], "")
        if isinstance(reply, Exception):
            raise reply
        text = reply if isinstance(reply, str) else json.dumps(reply)
        return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=text))])


@pytest.fixture
def env(tmp_path, monkeypatch):
    home = tmp_path / "hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setattr(server, "_hermes_home", home)
    server._drop_cfg_cache()
    db = SessionDB(db_path=tmp_path / "state.db")
    monkeypatch.setattr(server, "_get_db", lambda: db)
    monkeypatch.setattr(server, "_sessions", {})
    monkeypatch.setattr(models, "provider_rows", lambda: [dict(row) for row in ROWS])
    monkeypatch.setattr(models, "_aux_default", lambda provider: "claude-sonnet-9[1m]")
    models.forget_cache()
    model = FakeModel()
    monkeypatch.setattr(llm, "_default_call", model)
    wiki = tmp_path / "vault" / "Wiki"
    (tmp_path / "vault" / ".obsidian").mkdir(parents=True)
    wiki.mkdir()
    (wiki / "Router.md").write_text("# Router\n\nHold the button for ten seconds.\n")
    yield SimpleNamespace(home=home, db=db, model=model, wiki=wiki.resolve(), tmp=tmp_path)
    models.forget_cache()
    from hermes_state_registry import close_all
    close_all()


def _call(method, **params):
    return server.handle_request({"jsonrpc": "2.0", "id": 7, "method": method, "params": params})


def _chat(db, key="parent", turns=5, title="Boat trailer"):
    db.create_session(key, source="desktop", model="main-model")
    rows = []
    for n in range(turns):
        rows += [{"role": "user", "content": f"question {n} about the boat trailer"},
                 {"role": "assistant", "content": f"answer {n}: use the galvanised one"}]
    db.append_messages_batch(key, rows)
    db.set_session_title(key, title)
    return key


def _use_wiki(env):
    reply = _call("assist.settings.set", capture={"wiki_path": str(env.wiki), "mode": "suggest"})
    assert reply["result"]["capture"] == {"mode": "suggest", "wiki_path": str(env.wiki), "available": True}


# ── settings ──────────────────────────────────────────────────────────────────────────────────

def test_settings_default_then_round_trip(env):
    first = _call("assist.settings.get")["result"]
    assert first["route"]["quick_model"] is None and first["route"]["judge_model"] is None
    assert [c["provider"] for c in first["route"]["candidates"]] == [SUB, SUB, "openrouter"]
    assert first["enrich"] == {"eagerness": 2} and first["drift"] == {"available": True}
    assert first["capture"] == {"mode": "off", "wiki_path": "", "available": False}
    assert first["mindmap"] == {"folder": "Mind Maps", "available": False}

    # A client may send back the object it got with values edited (read-only fields are ignored).
    edited = json.loads(json.dumps(first))
    edited["route"]["quick_model"] = {"provider": "openrouter", "id": "vendor/tiny-flash", "label": "Tiny"}
    edited["enrich"]["eagerness"] = 3
    edited["capture"] = {"mode": "auto", "wiki_path": str(env.wiki), "available": False}
    edited["mindmap"]["folder"] = "Maps"
    after = _call("assist.settings.set", **edited)["result"]
    assert after["route"]["quick_model"] == {"provider": "openrouter", "id": "vendor/tiny-flash", "label": "Tiny"}
    assert after["enrich"] == {"eagerness": 3} and after["mindmap"] == {"folder": "Maps", "available": True}
    assert after["capture"] == {"mode": "auto", "wiki_path": str(env.wiki), "available": True}
    assert _call("assist.settings.get")["result"] == after
    stored = yaml.safe_load((env.home / "config.yaml").read_text())["assist"]
    assert stored["enrich"]["eagerness"] == 3 and stored["capture"]["wiki_path"] == str(env.wiki)

    cleared = _call("assist.settings.set", route={"quick_model": None})["result"]
    assert cleared["route"]["quick_model"] is None


def test_settings_set_refusals(env, monkeypatch):
    assert _call("assist.settings.set", enrich={"eagerness": 7})["error"]["code"] == 4002
    assert _call("assist.settings.set")["error"]["code"] == 4002
    assert _call("assist.settings.set", enrich={"eagerness": 1}, surprise=True)["error"]["code"] == 4000
    from hermes_cli import config
    monkeypatch.setattr(config, "is_managed", lambda: True)
    assert _call("assist.settings.set", enrich={"eagerness": 1})["error"]["code"] == 4006
    assert not (env.home / "config.yaml").exists()


# ── triage ────────────────────────────────────────────────────────────────────────────────────

def test_triage_rules_answer_without_a_model_call(env):
    key = _chat(env.db, turns=2)
    result = _call("assist.triage", session_id=key, text="thanks!", want=["route", "drift"])["result"]
    assert (result["route"]["route"], result["route"]["source"]) == ("quick", "rule")
    assert (result["route"]["quick_model"]["provider"], result["route"]["quick_model"]["id"]) == (SUB, "claude-haiku-9[1m]")
    assert (result["drift"]["label"], result["drift"]["source"]) == ("continuation", "rule")
    assert env.model.calls == []


def test_triage_asks_the_judge_once_on_the_subscription_model(env):
    key = _chat(env.db)
    env.model.replies["assist_judge"] = {
        "route": {"route": "quick", "tier": "lookup", "confidence": 0.9, "reason": "a fact"},
        "drift": {"label": "new_topic", "confidence": 0.8, "title": "Tide tables", "short": False}}
    result = _call("assist.triage", session_id=key, text="how do tides work?", attachments=0, code_session=False)["result"]
    assert (result["route"]["route"], result["route"]["source"]) == ("quick", "judge")
    assert result["drift"] == {"label": "new_topic", "confidence": 0.8, "title": "Tide tables", "short": False,
                               "source": "judge"}
    assert len(env.model.calls) == 1
    call = env.model.calls[0]
    assert (call["provider"], call["model"]) == (SUB, "claude-haiku-9[1m]")
    assert "question 4 about the boat trailer" in call["messages"][1]["content"]


def test_triage_falls_back_when_the_judge_fails(env):
    key = _chat(env.db)
    env.model.replies["assist_judge"] = RuntimeError("down")
    result = _call("assist.triage", session_id=key, text="how do tides work?", want=["route", "drift"])["result"]
    assert (result["route"]["route"], result["route"]["source"]) == ("main", "fallback")
    assert (result["drift"]["label"], result["drift"]["source"]) == ("continuation", "fallback")
    assert _call("assist.triage", session_id="nope", text="x")["error"]["code"] == 4007
    assert _call("assist.triage", text="x")["error"]["code"] == 4006


# ── branch / merge back ───────────────────────────────────────────────────────────────────────

def _branch(env, session_id, **params):
    env.model.replies["assist_write"] = {"context": "They chose a galvanised trailer.", "line": "Winter storage",
                                         "title": "Winter boat storage"}
    return _call("assist.branch", session_id=session_id, text="where do I store it over winter?", **params)


def _check_child(env, parent, result):
    child = result["stored_session_id"]
    row = env.db.get_session(child)
    assert row["parent_session_id"] == parent
    config = row["model_config"] if isinstance(row["model_config"], dict) else json.loads(row["model_config"])
    assert config["_branched_from"] == parent
    assert env.db.get_session_title(child) == result["title"]
    model_history, display_history = env.db.get_resume_conversations(child)
    # Not a copy of the parent: one context note and its acknowledgement, for the model only.
    assert [m["role"] for m in model_history] == ["user", "assistant"]
    note = model_history[0]["content"]
    assert "They chose a galvanised trailer." in note and "question 4" in note and "question 3" in note
    assert "question 0" not in note
    assert server._history_to_messages(display_history) == []
    assert all(m.get("display_kind") == "hidden" for m in model_history)
    return child


def test_branch_from_a_stored_chat_makes_a_child_with_a_hidden_context_note(env):
    parent = _chat(env.db)
    result = _branch(env, parent)["result"]
    assert result == {"stored_session_id": result["stored_session_id"], "title": "Winter boat storage",
                      "summary": "Winter storage"}
    _check_child(env, parent, result)
    assert env.model.calls[0]["task"] == "assist_write"
    assert (env.model.calls[0]["provider"], env.model.calls[0]["model"]) == (SUB, "claude-sonnet-9[1m]")
    # The child lists like any branch: with its title, without the note as its preview.
    listed = {s["id"]: s for s in env.db.list_sessions_rich(limit=20)}
    assert listed[result["stored_session_id"]]["preview"] == ""


def test_branch_from_a_live_session_and_idempotent_retry(env, monkeypatch):
    parent = _chat(env.db)
    live = {"session_key": parent, "history": [], "history_lock": threading.RLock(), "cwd": str(env.tmp),
            "explicit_cwd": True, "source": "desktop", "profile_home": None, "auth_user_id": None}
    monkeypatch.setattr(server, "_sessions", {"ui-1": live})
    first = _branch(env, "ui-1", title="My own title", idempotency_key="k1")["result"]
    assert first["title"] == "My own title"
    _check_child(env, parent, first)
    calls = len(env.model.calls)
    assert _branch(env, "ui-1", title="My own title", idempotency_key="k1")["result"] == first
    assert len(env.model.calls) == calls
    assert _branch(env, parent, idempotency_key="k1")["error"]["code"] == 4008  # the key names another parent
    children = [s for s in env.db.list_sessions_rich(limit=20) if s.get("parent_session_id") == parent]
    assert len(children) == 1


def test_branch_still_works_when_the_writer_is_silent(env):
    parent = _chat(env.db)
    env.model.replies["assist_write"] = RuntimeError("down")
    result = _call("assist.branch", session_id=parent, text="where do I store it over winter?")["result"]
    assert result["title"] == "where do I store it over" and result["summary"] == 'Branched from "Boat trailer"'
    note = env.db.get_resume_conversations(result["stored_session_id"])[0][0]["content"]
    assert "question 4" in note and "Summary of that chat" not in note


def test_branch_needs_a_chat_with_turns(env):
    env.db.create_session("empty", source="desktop")
    assert _call("assist.branch", session_id="empty", text="x")["error"]["code"] == 4008
    assert _call("assist.branch", session_id="missing", text="x")["error"]["code"] == 4007


def test_merge_back_summarises_the_branch(env):
    branch = _chat(env.db, key="branch", title="Winter storage")
    env.model.replies["assist_write"] = "Store it indoors, " + "really " * 300
    text = _call("assist.merge_back", session_id=branch, parent_session_id="parent")["result"]["text"]
    assert text.startswith("Store it indoors") and len(text.rstrip("…").split()) <= 120
    env.model.replies["assist_write"] = ""
    assert _call("assist.merge_back", session_id=branch)["result"]["text"] == "answer 4: use the galvanised one"


# ── capture, save, search ─────────────────────────────────────────────────────────────────────

def test_capture_reads_only_rows_after_since_row_id(env):
    key = _chat(env.db, turns=3)
    row_ids = [m["_row_id"] for m in env.db.get_resume_conversations(key)[1]]
    env.model.replies["assist_write"] = {"items": [{"title": "Trailer choice", "kind": "decision",
                                                    "body_md": "Use the galvanised trailer.", "tags": ["Boat"],
                                                    "confidence": 0.9}], "round_summary": "Chose a trailer."}
    result = _call("assist.capture", session_id=key, since_row_id=row_ids[3])["result"]
    assert result["round_summary"] == "Chose a trailer."
    assert [(i["title"], i["kind"], i["tags"]) for i in result["items"]] == [("Trailer choice", "decision", ["boat"])]
    sent = env.model.calls[-1]["messages"][1]["content"]
    assert "question 2" in sent and "question 1" not in sent and "question 0" not in sent
    # Nothing new since the last row: the empty answer, and no model call.
    calls = len(env.model.calls)
    assert _call("assist.capture", session_id=key, since_row_id=row_ids[-1])["result"] == {"items": [], "round_summary": ""}
    assert len(env.model.calls) == calls


def test_capture_save_writes_into_the_wiki_inbox_only(env):
    key = _chat(env.db)
    items = [{"id": "cap_1", "title": "Trailer choice", "kind": "decision", "body_md": "Use the galvanised trailer.",
              "tags": ["boat"], "confidence": 0.9}]
    assert _call("assist.capture.save", session_id=key, items=items)["error"]["code"] == 4004  # no wiki yet
    _use_wiki(env)
    before = {p.relative_to(env.wiki).as_posix() for p in env.wiki.rglob("*")}
    result = _call("assist.capture.save", session_id=key, items=items)["result"]
    assert result["refused"] == [] and [n["title"] for n in result["saved"]] == ["Trailer choice"]
    path = result["saved"][0]["path"]
    assert path.startswith("_raw/") and path.endswith("-trailer-choice.md")
    text = (env.wiki / path).read_text()
    assert f'source_session_id: "{key}"' in text and 'source_session_title: "Boat trailer"' in text
    again = _call("assist.capture.save", session_id=key, items=items)["result"]["saved"][0]["path"]
    assert again != path and (env.wiki / path).read_text() == text
    after = {p.relative_to(env.wiki).as_posix() for p in env.wiki.rglob("*")}
    assert after - before == {"_raw", path, again}


def test_wiki_search(env):
    assert _call("assist.wiki.search", query="router")["error"]["code"] == 4004
    _use_wiki(env)
    assert _call("assist.wiki.search", query="router button", limit=8)["result"] == {"hits": [
        {"path": "Router.md", "title": "Router", "snippet": "# Router Hold the button for ten seconds."}]}
    assert _call("assist.wiki.search", query="zeppelin")["result"] == {"hits": []}


# ── mind maps ─────────────────────────────────────────────────────────────────────────────────

def test_notes_put_get_list_conflict_delete(env):
    assert _call("assist.notes.list", kind="mindmap")["error"]["code"] == 4004
    _use_wiki(env)
    assert _call("assist.notes.list", kind="mindmap")["result"] == {"notes": []}
    made = _call("assist.notes.put", kind="mindmap", name="Trip", content=MAP)["result"]
    got = _call("assist.notes.get", kind="mindmap", name="Trip")["result"]
    assert got == {"name": "Trip", "content": MAP, "hash": made["hash"]}
    newer = MAP + "- Hotel\n"
    second = _call("assist.notes.put", kind="mindmap", name="Trip", content=newer, base_hash=made["hash"])["result"]
    stale = _call("assist.notes.put", kind="mindmap", name="Trip", content=MAP + "- Car\n", base_hash=made["hash"])
    assert stale["error"]["code"] == 4090
    assert stale["error"]["data"] == {"content": newer, "hash": second["hash"]}
    assert (env.wiki / "Mind Maps" / "Trip.md").read_text() == newer
    listed = _call("assist.notes.list", kind="mindmap")["result"]["notes"]
    assert [(n["name"], n["title"], n["hash"], n["nodes"]) for n in listed] == [("Trip", "Trip", second["hash"], 3)]
    assert _call("assist.notes.get", kind="journal", name="Trip")["error"]["code"] == 4002
    assert _call("assist.notes.get", kind="mindmap", name="../Router")["error"]["code"] == 4002
    assert _call("assist.notes.get", kind="mindmap", name="Missing")["error"]["code"] == 4004
    assert _call("assist.notes.delete", kind="mindmap", name="Trip")["result"] == {}
    assert (env.tmp / "vault" / ".trash" / "Trip.md").read_text() == newer
    assert _call("assist.notes.list", kind="mindmap")["result"] == {"notes": []}


def test_mindmap_expand_and_from_chat(env):
    key = _chat(env.db)
    env.model.replies["assist_write"] = {"children": [{"text": "Hotel"}, {"text": "Visas", "note": "Check early."},
                                                      {"text": "Insurance"}, {"text": "Packing"}]}
    result = _call("assist.mindmap.expand", root="Trip", path=["Flights"], siblings=["Hotel"], children=[],
                   session_id=key)["result"]
    assert result == {"children": [{"text": "Visas", "note": "Check early."}, {"text": "Insurance"}, {"text": "Packing"}]}
    assert "boat trailer" in env.model.calls[-1]["messages"][1]["content"]
    env.model.replies["assist_write"] = {"title": "Boat trailer", "nodes": [{"text": "Material", "children": [
        {"text": "Galvanised"}]}]}
    made = _call("assist.mindmap.from_chat", session_id=key)["result"]
    assert made == {"title": "Boat trailer",
                    "markdown": "---\nhermes-mindmap: 1\n---\n\n# Boat trailer\n\n- Material\n  - Galvanised\n"}
    env.model.replies["assist_write"] = RuntimeError("down")
    assert _call("assist.mindmap.expand", root="Trip")["result"] == {"children": []}


def test_assist_methods_run_off_the_reader_thread():
    assert {"assist.triage", "assist.branch", "assist.capture", "assist.settings.get",
            "assist.mindmap.expand"} <= set(server._LONG_HANDLERS)
