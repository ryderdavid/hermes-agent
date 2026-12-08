"""Route A of openspec gemini-chat-routes, tasks 3.1-3.3: how an Antigravity chat turn maps onto a Hermes turn
(GR5), how agy's permission requests reach the chat's own approval card (GR6), and how every route failure is one
named line with Retry and Change model (GR11). Only the fake ``agy`` (tests/fixtures/fake_agy_acp.py) runs; no
model call, and outgoing network connections are refused."""

from __future__ import annotations

import json
import socket
import threading
import time
from pathlib import Path

import pytest

from agent import antigravity_route as route
from agent import antigravity_worker as aw
from agent.antigravity_chat import IMAGE_NOT_SENT, RESEED_HEADER, ensure_chat_worker
from agent.antigravity_failures import CRASHED, QUOTA
from agent.transports.antigravity_acp_projector import AntigravityACPProjector, ProjectorCallbacks
from agent.transports.antigravity_acp_session import OUTPUT_LIMIT_WARNING, REFUSAL_TEXT
from tests.agent._antigravity_fixtures import make_agy, read_log, sent_methods
from tests.agent.test_antigravity_chat_session import _write_config

CHAT = "chat-turns-1"
RECORDED = Path(__file__).resolve().parents[1] / "fixtures" / "antigravity_acp" / "chat_turn_updates.json"


@pytest.fixture(autouse=True)
def _no_network(monkeypatch):
    attempts: list = []
    real = socket.socket.connect

    def refuse(self, address):
        if self.family in (socket.AF_INET, socket.AF_INET6):
            attempts.append(address)
            raise OSError("network blocked in the Antigravity chat tests")
        return real(self, address)
    monkeypatch.setattr(socket.socket, "connect", refuse)
    return attempts


@pytest.fixture(autouse=True)
def _clean():
    from tools import approval
    route.clear_cache()
    yield
    aw.close_all_workers("test_teardown")
    approval.unregister_gateway_notify(CHAT)
    approval.disable_session_yolo(CHAT)
    route.clear_cache()


@pytest.fixture
def chat(tmp_path, monkeypatch):
    """``chat(mode, **config)`` -> (agent, log): a chat agent on route A against the fake agy in ``mode``.
    ``agent._seen`` records status lines as ``(kind, text)``, stream and reasoning deltas, and tool events."""
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    monkeypatch.chdir(tmp_path)

    def build(mode="ok", *, extra=None, command=None, key=CHAT, **launch):
        import yaml
        from run_agent import AIAgent
        shim, log = make_agy(tmp_path, mode)
        _write_config(tmp_path, command or shim, extra)
        cfg = yaml.safe_load((tmp_path / "config.yaml").read_text())
        cfg["delegation"]["external_workers"]["antigravity"].update(launch)  # e.g. startup_timeout_seconds
        (tmp_path / "config.yaml").write_text(yaml.safe_dump(cfg))
        agent = AIAgent(model="gemini-4-neon", provider="antigravity", api_mode="antigravity_acp",
                        api_key="no-key-required", base_url="acp://agy", quiet_mode=True, skip_context_files=True,
                        skip_memory=True, enabled_toolsets=[], session_id=key)
        seen: dict = {"status": [], "text": [], "thought": [], "tools": []}
        agent.status_callback = lambda kind, message: seen["status"].append((kind, str(message)))
        agent._fire_stream_delta = seen["text"].append
        agent._fire_reasoning_delta = seen["thought"].append
        agent.tool_progress_callback = lambda event, name, *a, **k: seen["tools"].append((event, name))
        agent._seen = seen
        ensure_chat_worker(agent, key)
        return agent, log
    return build


def _prompts(log):
    return [e["frame"]["params"]["prompt"][0]["text"] for e in read_log(log)
            if e.get("event") == "recv" and e["frame"].get("method") == "session/prompt"]


def _spawns(log):
    return sum(1 for e in read_log(log) if e.get("event") == "spawn")


def _warnings(agent):
    return [text for kind, text in agent._seen["status"] if kind == "warn"]


def _assert_row(result, code, message):
    """A GR11 row: the line the chat shows, Retry and Change model, and the descriptor the app draws it from."""
    from agent.error_surface import build_error_surface_from_result
    from tui_gateway.contracts.events import ErrorSurface
    assert result["completed"] is False and result["error"] == message
    assert result["failure_reason"] == code
    surface = build_error_surface_from_result(result, provider="antigravity", model="gemini-4-neon")
    assert surface["code"] == code and surface["message"] == message
    assert surface["actions"] == ["retry", "change_model"] and surface["retryable"] is True
    ErrorSurface.model_validate(surface)  # the message.complete contract accepts it


# -- 3.1 turn mapping (GR5) -------------------------------------------------------------------------------

def test_the_projector_maps_the_recorded_turn():
    updates = json.loads(RECORDED.read_text(encoding="utf-8"))["updates"]
    seen: dict = {"text": [], "thought": [], "started": [], "done": [], "plan": []}
    projector = AntigravityACPProjector(ProjectorCallbacks(
        on_text_delta=seen["text"].append, on_thought_delta=seen["thought"].append,
        on_tool_started=lambda cid, name, args, title: seen["started"].append((cid, name, title)),
        on_tool_completed=lambda cid, name, args, result, err, dur: seen["done"].append((cid, result, err)),
        on_plan=seen["plan"].append))
    for update in updates:
        projector.feed(update)
    final = projector.finish()
    assert final == "Two files: a.txt and b.txt." and seen["text"] == ["Two files: ", "a.txt and b.txt."]
    assert "".join(seen["thought"]) == "Looking at the folder first."
    assert seen["started"] == [("agy_steps-1", "antigravity.other", "update_steps"),
                               ("agy_call-ls", "antigravity.execute", "ls")]
    assert seen["done"][1] == ("agy_call-ls", "a.txt\nb.txt", False)  # whole result, no deltas
    assert seen["plan"] == ["plan: [in_progress] List the files; [pending] Answer",
                            "plan: [completed] List the files; [in_progress] Answer"]
    roles = [m["role"] for m in projector.messages]
    assert roles == ["assistant", "tool", "assistant", "tool", "assistant"]
    assert projector.messages[0]["reasoning"] == "Looking at the folder first."
    arguments = projector.messages[2]["tool_calls"][0]["function"]["arguments"]
    assert json.loads(arguments) == {"title": "ls", "command": "ls"}


def test_a_chat_turn_streams_reply_reasoning_tool_rows_and_plan(chat):
    agent, _log = chat()
    result = agent.run_conversation("replay-recorded")
    assert result["completed"] is True and result["final_response"] == "Two files: a.txt and b.txt."
    assert agent._seen["text"] == ["Two files: ", "a.txt and b.txt."]
    assert "".join(agent._seen["thought"]) == "Looking at the folder first."
    assert ("tool.started", "antigravity.execute") in agent._seen["tools"]
    assert ("tool.completed", "antigravity.execute") in agent._seen["tools"]
    assert ("_plan", None) in agent._seen["tools"]  # the progress note with steps
    tool_rows = [m for m in result["messages"] if m.get("role") == "tool"]
    assert [m["content"] for m in tool_rows][-1] == "a.txt\nb.txt"
    assert _warnings(agent) == [] and agent._antigravity_worker.session.state == "idle"


def test_max_tokens_completes_the_turn_with_the_output_limit_warning(chat):
    agent, _log = chat()
    result = agent.run_conversation("replay-recorded stop-max-tokens")
    assert result["completed"] is True and result["final_response"] == "Two files: a.txt and b.txt."
    assert _warnings(agent) == [OUTPUT_LIMIT_WARNING]
    assert OUTPUT_LIMIT_WARNING in result["model_runs"][0]["warnings"]
    assert agent._antigravity_worker.session.state == "idle"


def test_a_refusal_ends_the_turn_as_an_error_and_keeps_the_session(chat):
    agent, log = chat()
    result = agent.run_conversation("stop-refusal")
    _assert_row(result, "antigravity_refused", REFUSAL_TEXT)
    assert result["final_response"] == "ok"  # what agy wrote before declining stays
    assert agent._antigravity_worker.session.state == "idle"
    again = agent.run_conversation("hello", conversation_history=result["messages"])
    assert again["completed"] is True and _spawns(log) == 1


def test_a_kept_sessions_next_turn_streams_into_that_turn(chat):
    """The second turn's reply is that turn's own (the session's update hook follows each turn's projector)."""
    agent, log = chat()
    first = agent.run_conversation("one")
    agent._seen["text"].clear()
    second = agent.run_conversation("replay-recorded", conversation_history=first["messages"])
    assert second["final_response"] == "Two files: a.txt and b.txt." and _spawns(log) == 1
    assert agent._seen["text"] == ["Two files: ", "a.txt and b.txt."]


def test_agy_switching_models_is_a_warning_naming_both(chat):
    agent, _log = chat()
    result = agent.run_conversation("switch-model please")
    assert result["completed"] is True
    assert _warnings(agent) == ["Antigravity switched the model from gemini-4-neon to gemini-4-hydrogen"]
    assert agent.model == "gemini-4-neon"  # the chat's own pick is unchanged


def test_selection_echoes_are_not_switches(chat):
    agent, _log = chat()
    agent.run_conversation("one")
    agent.model = "gemini-4-carbon"
    agent.run_conversation("two")
    assert _warnings(agent) == []


def test_an_attached_image_is_not_sent_and_the_turn_says_so(chat, tmp_path):
    agent, log = chat()
    image = tmp_path / "cat.png"
    image.write_bytes(b"\x89PNG")
    # The gateway's image reference (tui_gateway/session_history.py::_build_image_ref_message).
    ref = (f"[The user attached an image: {image.name}]\n"
           f"[Examine it with the vision_analyze tool using image_url: {image}]")
    result = agent.run_conversation(f"{ref}\n\nwhat is this?")
    assert result["completed"] is True
    prompt = _prompts(log)[0]
    assert "vision_analyze" not in prompt and str(image) not in prompt
    assert "[The user attached an image (cat.png); it was not sent: Antigravity chats take text only.]" in prompt
    assert prompt.endswith("what is this?") and _warnings(agent) == [IMAGE_NOT_SENT]


def test_an_image_part_is_dropped_and_the_text_parts_go(chat):
    from agent.antigravity_chat import chat_prompt_text
    agent, _log = chat()
    text = chat_prompt_text(agent, [{"type": "text", "text": "describe"},
                                    {"type": "image_url", "image_url": {"url": "data:image/png;base64,AAAA"}}])
    assert text.startswith("describe\n[The user attached an image (1 attachment)") and "base64" not in text
    assert _warnings(agent) == [IMAGE_NOT_SENT]
    assert chat_prompt_text(agent, "plain text") == "plain text" and _warnings(agent) == [IMAGE_NOT_SENT]


# -- 3.2 approvals (GR6) ----------------------------------------------------------------------------------

def _set_frames(log):
    return [{k: v for k, v in e["frame"]["params"].items() if k != "sessionId"} for e in read_log(log)
            if e.get("event") == "recv" and e["frame"].get("method") == "session/set_config_option"]


def test_a_chat_sets_agy_to_its_default_mode(chat):
    agent, log = chat()
    assert agent.run_conversation("hi")["completed"] is True
    assert {"configId": "mode", "value": "default"} in _set_frames(log)
    assert all(f["value"] not in ("accept-edits", "auto") for f in _set_frames(log))
    assert agent._antigravity_worker.session.mode == "default"


def test_another_mode_after_selection_refuses_to_start(chat):
    agent, log = chat("mode_locked")
    result = agent.run_conversation("hi")
    assert result["failure_reason"] == "antigravity_mode" and "'accept-edits'" in result["error"]
    assert result["route_error"]["actions"] == ["retry", "change_model"]
    assert _prompts(log) == [] and aw.chat_worker(CHAT) is None  # never started, nothing prompted


def test_a_thread_session_does_not_touch_the_mode(tmp_path, monkeypatch):
    from agent.transports.antigravity_acp_options import Requested
    from tests.agent._antigravity_fixtures import new_session
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    session, log = new_session(tmp_path, "mode_locked")
    try:
        session.start()
        session.select(Requested("gemini-4-neon"), Requested(None))
    finally:
        session.close()
    assert all(f["configId"] != "mode" for f in _set_frames(log)) and session.mode is None


def _card_answering(choice):
    """Register the chat's approval notifier; each card is recorded and answered with ``choice``."""
    from tools import approval
    cards: list = []

    def notify(data):
        cards.append(dict(data))
        threading.Thread(target=lambda: (time.sleep(0.05), approval.resolve_gateway_approval(CHAT, choice)),
                         daemon=True).start()
    approval.register_gateway_notify(CHAT, notify)
    return cards


def _permission_answers(log):
    """What Hermes answered agy's permission requests with (the optionId of each reply)."""
    return [((e["frame"].get("result") or {}).get("outcome") or {}).get("optionId") for e in read_log(log)
            if e.get("event") == "recv" and "method" not in e["frame"]
            and str(e["frame"].get("id", "")).startswith("perm")]


def test_an_edit_request_raises_the_chats_card_and_deny_reaches_agy_rejected(chat, tmp_path):
    cards = _card_answering("deny")
    agent, log = chat("chat")
    target = tmp_path / "notes.txt"
    result = agent.run_conversation(f"EDIT: {target} hello")
    assert result["completed"] is True and f"EDIT {target} -> denied" in result["final_response"]
    assert not target.exists()  # deny left the file unchanged
    (card,) = cards
    assert card["choices"] == ["once", "deny"] and "subagent_id" not in card  # the chat's own card, not a thread's
    assert card["allow_session"] is False and card["allow_permanent"] is False
    assert "(edit)" in card["description"] and str(target) in card["command"]
    assert _permission_answers(log) == ["reject"]


def test_allow_once_lets_the_edit_happen(chat, tmp_path):
    cards = _card_answering("always")  # a wider answer still allows this one request only
    agent, log = chat("chat")
    target = tmp_path / "notes.txt"
    result = agent.run_conversation(f"EDIT: {target} hello")
    assert f"EDIT {target} -> written" in result["final_response"] and target.read_text() == "hello"
    assert len(cards) == 1 and _permission_answers(log) == ["allow"]


def test_with_no_one_to_answer_the_request_is_denied(chat, tmp_path):
    # Delegation's auto-approval is a thread setting; it never answers a chat's request.
    agent, log = chat("chat", subagent_approval="auto", subagent_auto_approve=True)
    import yaml
    cfg = yaml.safe_load((tmp_path / "config.yaml").read_text())
    worker_cfg = cfg["delegation"]["external_workers"]["antigravity"]
    cfg["delegation"].update(subagent_approval=worker_cfg.pop("subagent_approval"),
                             subagent_auto_approve=worker_cfg.pop("subagent_auto_approve"))
    (tmp_path / "config.yaml").write_text(yaml.safe_dump(cfg))
    target = tmp_path / "notes.txt"
    result = agent.run_conversation(f"EDIT: {target} hello")
    assert f"EDIT {target} -> denied" in result["final_response"] and not target.exists()
    assert _permission_answers(log) == ["reject"]


def test_where_the_chat_would_auto_approve_the_request_is_answered_once(chat, tmp_path):
    from tools import approval
    cards = _card_answering("deny")
    approval.enable_session_yolo(CHAT)  # the chat's own /yolo
    agent, log = chat("chat")
    target = tmp_path / "notes.txt"
    result = agent.run_conversation(f"EDIT: {target} hello")
    assert f"EDIT {target} -> written" in result["final_response"]
    assert cards == [] and _permission_answers(log) == ["allow"]


# -- 3.3 failures (GR11) ----------------------------------------------------------------------------------

def test_agy_not_installed(chat, tmp_path, _no_network):
    agent, _log = chat(command=tmp_path / "no-such-agy")
    result = agent.run_conversation("hi")
    _assert_row(result, "antigravity_not_installed", route.NOT_INSTALLED)
    assert agent.provider == "antigravity" and _no_network == []


def test_not_signed_in(chat):
    agent, log = chat("auth_required")
    result = agent.run_conversation("hi")
    _assert_row(result, "antigravity_not_signed_in", route.NOT_SIGNED_IN)
    assert "authenticate" not in sent_methods(log)


def test_an_api_key_sign_in(chat):
    agent, _log = chat("api_key_signin")
    _assert_row(agent.run_conversation("hi"), "antigravity_api_key_sign_in", route.API_KEY_SIGN_IN)


def test_quota_from_a_turn_error_keeps_the_session(chat):
    agent, log = chat()
    result = agent.run_conversation("quota-error")
    _assert_row(result, "antigravity_quota", f"{QUOTA}; agy says it resets at 2026-12-08T10:00:00Z.")
    worker = agent._antigravity_worker
    assert worker.session.state == "idle" and worker.session.client.is_alive() and aw.chat_worker(CHAT) is worker
    again = agent.run_conversation("hello", conversation_history=result["messages"])
    assert again["completed"] is True and _spawns(log) == 1  # Retry reaches the same session


def test_quota_from_an_agy_log_line(chat):
    agent, _log = chat()
    result = agent.run_conversation("quota-log")
    _assert_row(result, "antigravity_quota", f"{QUOTA}; agy says it resets in 3h12m.")
    assert agent._antigravity_worker.session.state == "idle"


def test_another_turn_error_is_named_and_closes_the_session(chat):
    agent, _log = chat()
    result = agent.run_conversation("plain-error")
    assert result["failure_reason"] == "antigravity_turn_failed" and "Internal error" in result["error"]
    assert result["route_error"]["actions"] == ["retry", "change_model"]
    assert aw.chat_worker(CHAT) is None


def test_a_crash_says_so_keeps_the_model_and_retry_reseeds(chat):
    agent, log = chat("crash_mid_turn")
    result = agent.run_conversation("hi")
    _assert_row(result, "antigravity_crashed", CRASHED)
    assert result["final_response"] == "partial" and agent.model == "gemini-4-neon" and agent.provider == "antigravity"
    assert "sk-test-planted-secret" not in json.dumps(result)
    retry = agent.run_conversation("hi", conversation_history=[{"role": "user", "content": "earlier question"},
                                                               {"role": "assistant", "content": "earlier answer"}])
    assert retry["failure_reason"] == "antigravity_crashed" and _spawns(log) == 2
    assert _prompts(log)[1].startswith(f"{RESEED_HEADER}:\nUser: earlier question")


def test_a_startup_timeout(chat):
    agent, _log = chat("hang_startup", startup_timeout_seconds=1)
    _assert_row(agent.run_conversation("hi"), "antigravity_startup_timeout", "Antigravity did not start in 1 s")


def test_all_chat_slots_busy(chat, tmp_path):
    from agent.transports.antigravity_acp_options import Requested
    agent, log = chat()
    settings = route.chat_settings({}).launch
    for key in "abc":
        busy = aw.AntigravityWorker(settings=settings, executable="agy", agent_version="1.5.21", cwd=str(tmp_path),
                                    model=Requested(None), effort=Requested(None), first_prompt="",
                                    owner_session_key=key, chat_session_key=key)
        aw.register_chat(busy)
        aw.acquire_slot(busy)
        aw.begin_chat_turn(busy)  # each in a turn: none can be evicted
    result = agent.run_conversation("hi")
    _assert_row(result, "antigravity_slots_busy", aw.CHAT_SLOTS_BUSY)
    assert _spawns(log) == 0  # nothing queued, no process started
