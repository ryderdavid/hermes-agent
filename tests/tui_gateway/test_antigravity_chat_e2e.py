"""Route A end to end (openspec gemini-chat-routes task 7.1): a chat picks Antigravity, runs two turns in one ACP
session, draws a card through the surfaces bridge, a tap on it reaches the same session, an interrupt keeps the
session, the session closes when idle, and after a gateway restart the chat comes back by re-seed.

Real dispatch, a real SessionDB, the real surface store and bridge; the ACP peer is the fake ``agy``
(tests/fixtures/fake_agy_acp.py, mode ``chat``). No real agy, no model call, and outgoing network connections are
refused: the only sockets are the bridge's Unix socket and the relay's pipes.
"""

from __future__ import annotations

import json
import socket
import threading
import time

import pytest

from agent import antigravity_route as route
from agent import antigravity_worker as aw
from agent.antigravity_chat import ACP_SESSION_KEY, FRESH_SESSION_NOTE, RESEED_HEADER
from tests.agent._antigravity_fixtures import make_agy, read_log
from tests.tui_gateway import test_ui_canvas as fixtures
from tests.ui_surfaces.conftest import honest, load
from tui_gateway import server

gw = fixtures.gw
CARD = honest(load("render/valid_follow_up_card.json")["tool_args"])
KEY = "chat"  # the gw fixture's ui-1 session key


@pytest.fixture(autouse=True)
def _no_network(monkeypatch):
    attempts: list = []
    real = socket.socket.connect

    def refuse(self, address):
        if self.family in (socket.AF_INET, socket.AF_INET6):
            attempts.append(address)
            raise OSError("network blocked in the Antigravity end-to-end test")
        return real(self, address)
    monkeypatch.setattr(socket.socket, "connect", refuse)
    return attempts


@pytest.fixture(autouse=True)
def _clean():
    route.clear_cache()
    yield
    aw.close_all_workers("test_teardown")
    route.clear_cache()


@pytest.fixture
def home(tmp_path, monkeypatch):
    import yaml
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    shim, log = make_agy(tmp_path, "chat")
    (tmp_path / "config.yaml").write_text(yaml.safe_dump({"delegation": {"external_workers": {"antigravity": {
        "command": str(shim), "startup_timeout_seconds": 5, "cancel_timeout_seconds": 2}}}}), encoding="utf-8")
    return log


def _prompts(log) -> list[str]:
    return [e["frame"]["params"]["prompt"][0]["text"] for e in read_log(log)
            if e.get("event") == "recv" and e["frame"].get("method") == "session/prompt"]


def _spawns(log) -> int:
    return sum(1 for e in read_log(log) if e.get("event") == "spawn")


def _new_chat_agent(gw, *, provider="anthropic", model="claude-sonnet-5"):
    from run_agent import AIAgent
    agent = AIAgent(model=model, provider=provider, api_key="sk-ant-test-not-used",
                    base_url="https://api.anthropic.com", api_mode="anthropic_messages", quiet_mode=True, skip_context_files=True, skip_memory=True,
                    enabled_toolsets=[], session_id=KEY, session_db=gw.db)
    statuses: list = []
    agent.status_callback = lambda kind, message: statuses.append(str(message))
    agent._test_statuses = statuses
    gw.sessions["ui-1"]["agent"] = agent  # the live session's own agent: the bridge gives it the chat scope
    return agent


def _pick_antigravity(agent):
    """``/model gemini-4-neon --provider antigravity`` as the model picker sends it."""
    from hermes_cli.model_switch import switch_model
    picked = switch_model(raw_input="gemini-4-neon", current_provider=agent.provider, current_model=agent.model,
                          current_base_url=agent.base_url, current_api_key="", is_global=False,
                          explicit_provider="antigravity")
    assert picked.success, picked.error_message
    agent.switch_model(new_model=picked.new_model, new_provider=picked.target_provider, api_key=picked.api_key,
                       base_url=picked.base_url, api_mode=picked.api_mode)
    assert agent.provider == "antigravity" and agent.api_mode == "antigravity_acp"


def _run_interrupted(agent, log, text, history):
    out: dict = {}
    seen = len(_prompts(log))
    thread = threading.Thread(target=lambda: out.setdefault(
        "r", agent.run_conversation(text, conversation_history=history)), daemon=True)
    thread.start()
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline and len(_prompts(log)) == seen:
        time.sleep(0.02)
    time.sleep(0.2)
    agent.interrupt("stop")
    thread.join(timeout=15)
    return out["r"]


def test_an_antigravity_chat_end_to_end(gw, home, monkeypatch, _no_network):
    log = home
    gw.advertise()  # the phone draws surfaces
    submitted: list = []
    monkeypatch.setitem(server._methods, "prompt.submit", lambda rid, params: submitted.append(params) or {
        "jsonrpc": "2.0", "id": rid, "result": {"status": "streaming"}})

    # 1. Pick Antigravity in a chat that ran on Claude: its first prompt carries the chat's recent messages.
    agent = _new_chat_agent(gw)
    earlier = [{"role": "user", "content": "Help me pick a laptop"},
               {"role": "assistant", "content": "Tell me your budget."}]
    _pick_antigravity(agent)

    # 2. Two turns in one ACP session; the first draws a card through the bridge.
    first = agent.run_conversation(f"MCP: ui_render {json.dumps(CARD)}", conversation_history=earlier)
    assert first["completed"] is True and "MCP ui_render -> ok" in first["final_response"], first["final_response"]
    assert _prompts(log)[0].startswith(f"{RESEED_HEADER}:\nUser: Help me pick a laptop")
    stored = gw.store.find_by_name(KEY, CARD["name"])
    assert stored is not None and gw.events("ui.surface.snapshot")[-1]["surface"]["surface_id"] == stored.surface_id
    session_id = first["external_runtime"]["acp_session_id"]
    second = agent.run_conversation("Which is lighter?", conversation_history=first["messages"])
    assert second["completed"] is True and second["final_response"] == "ok"
    assert second["external_runtime"]["acp_session_id"] == session_id and _spawns(log) == 1
    worker = agent._antigravity_worker
    assert worker.surface_bridge is not None  # parked with the session, so the card's tap can still reach it

    # 3. A tap on the card two "minutes" later is the hidden turn to this chat's agent: the same ACP session.
    tapped = gw.call("ui.surface.action", surface_id=stored.surface_id, revision=1, action="pick_option",
                     request_id="req-1", context={"option": ["B"]})
    assert tapped["result"]["kind"] == "follow_up"
    (tap,) = submitted
    assert tap["session_id"] == "ui-1" and tap["display_kind"] == "hidden" and "[surface action]" in tap["text"]
    after_tap = agent.run_conversation(tap["text"], conversation_history=second["messages"])
    assert after_tap["completed"] is True and _spawns(log) == 1
    assert "[surface action]" in _prompts(log)[-1] and after_tap["external_runtime"]["acp_session_id"] == session_id

    # 4. Stop during a turn that agy ends in time: the session stays open and the next message reaches it.
    stopped = _run_interrupted(agent, log, "WAIT_CANCEL", after_tap["messages"])
    assert stopped["interrupted"] is True and worker.session.state == "idle" and worker.session.client.is_alive()
    nxt = agent.run_conversation("Still there?", conversation_history=after_tap["messages"])
    assert nxt["completed"] is True and _spawns(log) == 1 and nxt["external_runtime"]["acp_session_id"] == session_id

    # 5. Thirty minutes without a turn: the session closes and its agy process ends.
    client = worker.session.client
    assert aw.expire_idle(time.monotonic() + 1801) == [KEY]
    assert not client.is_alive() and aw.chat_worker(KEY) is None and aw.chat_ended_reason(KEY) == "idle_expired"

    # 6. The gateway restarts: the chat comes back on a fresh ACP session re-seeded from its stored transcript.
    aw.close_all_workers("shutdown")
    stored_row = json.loads(gw.db.get_session(KEY)["model_config"])
    assert stored_row[ACP_SESSION_KEY] == session_id  # kept for a verified resume; 1.5.21 is not verified
    restarted = _new_chat_agent(gw, provider="antigravity", model="gemini-4-neon")
    restarted.switch_model(new_model="gemini-4-neon", new_provider="antigravity", api_key="no-key-required",
                           base_url="acp://agy", api_mode="antigravity_acp")
    back = restarted.run_conversation("Remind me which one?", conversation_history=nxt["messages"])
    assert back["completed"] is True and _spawns(log) == 2
    reseed = _prompts(log)[-1]
    assert reseed.startswith(f"{RESEED_HEADER}:\nUser: Help me pick a laptop") and "User: Still there?" in reseed
    assert reseed.endswith("\n\nRemind me which one?") and "session/resume" not in json.dumps(read_log(log))
    assert FRESH_SESSION_NOTE in restarted._test_statuses
    assert _no_network == []
