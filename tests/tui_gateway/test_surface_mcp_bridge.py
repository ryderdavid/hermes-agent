"""The surfaces MCP bridge for ACP agents (openspec surface-mcp-bridge, tasks 1.1-1.6).

Real dispatch, a real SessionDB, the real validator and store; the ACP peer is the fake ``agy``
(tests/fixtures/fake_agy_acp.py, mode ``mcp``), which starts the MCP servers ``session/new`` names. No model
call and no real agy: the only sockets are the bridge's own Unix socket and the relay's pipes.
"""

from __future__ import annotations

import json
import os
import socket
import subprocess
import threading
import time
from dataclasses import replace
from types import SimpleNamespace

import pytest

from agent.antigravity_worker import AntigravityWorker, close_all_workers, task_prompt
from agent.transports import surface_mcp_bridge as bridge_mod
from agent.transports.antigravity_acp_options import Requested
from agent.transports.surface_mcp_bridge import bridge_for, scope_for
from tests.agent._antigravity_fixtures import make_agy, read_log, settings_for
from tests.tui_gateway import test_ui_canvas as fixtures
from tests.ui_surfaces.conftest import honest, load
from tools.delegate_tool_child_run import _register_child
from tools.delegate_tool_registry import _unregister_subagent
from tools.worker_visuals import VisualTargets
from tui_gateway import server
from ui_surfaces import guidance, payload_form

gw = fixtures.gw
CARD = honest(load("render/valid_follow_up_card.json")["tool_args"])  # catalog 1.1: honest Metrics
INVALID = load("render/invalid_unknown_component.json")["tool_args"]
WORKER = "sa-0-agybridge"


@pytest.fixture(autouse=True)
def _isolated(monkeypatch):
    monkeypatch.setattr("hermes_cli.config.load_config_readonly", dict)  # no owner config: Direct JSON, no local key
    yield
    close_all_workers("test_teardown")


def _agent(**over):
    """A chat's own agent on route A: the runtime names it ``antigravity`` (agent/antigravity_route.py PROVIDER)."""
    return SimpleNamespace(**{"provider": "antigravity", "base_url": None, "requested_provider": "", **over})


def _chat_bridge(gw, agent=None):
    agent = agent or _agent()
    gw.sessions["ui-1"]["agent"] = agent
    made = bridge_for(agent)
    assert made is not None and made.scope.kind == "chat"
    return made


def _text(result: dict) -> dict:
    return json.loads(result["content"][0]["text"])


class _Relay:
    """agy's side: the relay command from ``session/new``, spoken to over its stdin and stdout."""

    def __init__(self, entry: dict, *, binding: bool = True) -> None:
        env = {**os.environ, **({e["name"]: e["value"] for e in entry["env"]} if binding else {})}
        if not binding:
            env.pop(bridge_mod.BINDING_ENV, None)
        self.proc = subprocess.Popen([entry["command"], *entry["args"]], stdin=subprocess.PIPE,
                                     stdout=subprocess.PIPE, text=True, env=env)
        self.next_id = 0

    def send(self, method: str, params: dict | None = None, *, notify: bool = False) -> int:
        self.next_id += 1
        msg = {"jsonrpc": "2.0", "method": method, "params": params or {}}
        if not notify:
            msg["id"] = self.next_id
        self.proc.stdin.write(json.dumps(msg) + "\n")
        self.proc.stdin.flush()
        return self.next_id

    def read(self) -> dict:
        return json.loads(self.proc.stdout.readline())

    def request(self, method: str, params: dict | None = None) -> dict:
        self.send(method, params)
        return self.read()

    def close(self) -> None:
        self.proc.kill()
        self.proc.wait(timeout=5)


# ── 1.1: native schemas, native errors ────────────────────────────────────────────────────────

def test_mcp_schemas_are_the_native_schemas(monkeypatch):
    """Schema drift: each MCP entry is generated from the native tool schema, input schema unchanged."""
    from tools.registry import registry
    import model_tools
    model_tools.get_tool_definitions(enabled_toolsets=["ui_surfaces", "ui_canvas"], quiet_mode=True)
    for entry in bridge_mod.tool_schemas(bridge_mod.CHAT_TOOLS):
        native = registry.get_schema(entry["name"])
        assert entry["inputSchema"] == native["parameters"], entry["name"]
        assert entry["description"].startswith(native["description"]), entry["name"]
        assert entry["inputSchema"] is not native["parameters"]  # a copy: the native schema stays as it is


def test_a_refused_call_returns_the_native_error_text_and_draws_nothing(gw):
    from tools.ui_render_tool import ui_render_tool
    gw.advertise()
    bridge = _chat_bridge(gw)
    try:
        bridged = bridge.call("ui_render", INVALID)
        tokens = server._set_session_context("chat", ui_session_id="ui-1")
        try:
            native = ui_render_tool(dict(INVALID))
        finally:
            server._clear_session_context(tokens)
    finally:
        bridge.close()
    assert bridged["isError"] is True
    assert bridged["content"][0]["text"] == native
    assert "error" in json.loads(native)
    assert not gw.store.list_for("chat") and not gw.events("ui.surface.snapshot")


# ── 1.2: bound to one session ─────────────────────────────────────────────────────────────────

def test_a_connection_without_the_binding_is_refused(gw):
    gw.advertise()
    bridge = _chat_bridge(gw)
    unbound, bound = _Relay(bridge.relay_server(), binding=False), _Relay(bridge.relay_server())
    raw = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        refused = unbound.request("tools/call", {"name": "ui_render", "arguments": CARD})
        assert refused["error"]["code"] == bridge_mod.UNBOUND_CODE
        assert unbound.request("tools/list")["error"]["code"] == bridge_mod.UNBOUND_CODE
        raw.connect(bridge.path)  # another process on the socket, guessing at the binding
        raw.sendall(b"not-the-secret\n" + json.dumps({"jsonrpc": "2.0", "id": 7, "method": "tools/call",
                                                      "params": {"name": "ui_render", "arguments": CARD}}).encode() + b"\n")
        assert json.loads(raw.makefile().readline())["error"]["code"] == bridge_mod.UNBOUND_CODE
        assert not gw.store.list_for("chat")

        drawn = bound.request("tools/call", {"name": "ui_render", "arguments": CARD})["result"]
        assert drawn["isError"] is False and _text(drawn)["revision"] == 1
    finally:
        raw.close()
        unbound.close()
        bound.close()
        bridge.close()
    entry = bridge.relay_server()
    assert all(bridge._secret not in json.dumps(t) for t in bridge_mod.tool_schemas(bridge.scope.tools))
    assert bridge._secret not in bridge_mod.instructions(bridge.scope, "direct_json")
    assert entry["env"] == [{"name": bridge_mod.BINDING_ENV, "value": bridge._secret}]


def test_a_bridge_reads_and_writes_only_its_own_sessions_surfaces(gw):
    gw.advertise()
    gw.advertise(transport=gw.other)
    other_agent = _agent()
    gw.sessions["ui-2"]["agent"] = other_agent
    theirs_bridge = bridge_for(other_agent)
    bridge = _chat_bridge(gw)
    try:
        theirs = _text(theirs_bridge.call("ui_render", CARD))  # ui-2's card of the same name
        mine = _text(bridge.call("ui_render", CARD))
    finally:
        bridge.close()
        theirs_bridge.close()
    assert theirs_bridge.scope.sid == "ui-2" and bridge.scope.sid == "ui-1"
    assert mine["surface_id"] != theirs["surface_id"] and mine["revision"] == theirs["revision"] == 1
    assert gw.store.find_by_name("other", CARD["name"]).revision == 1  # untouched by ui-1's call
    assert "error" in gw.call("ui.surface.get", surface_id=theirs["surface_id"])  # D17: not found from ui-1
    snapshots = [(sid, payload["surface"]["surface_id"]) for event, sid, payload in gw.emitted
                 if event == "ui.surface.snapshot"]
    assert snapshots == [("ui-2", theirs["surface_id"]), ("ui-1", mine["surface_id"])]


# ── 1.3: offered to ACP chat sessions with a viewer, on a cloud model ────────────────────────

def test_offered_with_a_viewer_and_not_without_one(gw):
    agent = _agent()
    gw.sessions["ui-1"]["agent"] = agent
    assert scope_for(agent) is None  # nobody advertised surfaces
    gw.advertise()
    scope = scope_for(agent)
    assert scope.kind == "chat" and scope.sid == "ui-1" and scope.tools == ("ui_render", "ui_ask", "canvas_edit")
    assert scope_for(_agent()) is None  # an agent that is no live session's own


def test_a_local_model_gets_no_bridge_and_a_switch_onto_one_is_refused(gw):
    gw.advertise()
    local = _agent(provider="lmstudio", base_url="http://127.0.0.1:1234/v1")
    gw.sessions["ui-1"]["agent"] = local
    assert bridge_for(local) is None

    agent = _agent()
    bridge = _chat_bridge(gw, agent)
    try:
        agent.provider, agent.base_url = "lmstudio", "http://127.0.0.1:1234/v1"  # a fallback onto a local model
        refused = _text(bridge.call("ui_render", CARD))
    finally:
        bridge.close()
    assert refused["reason"] == "local_model"
    assert not gw.store.list_for("chat")


def _antigravity_agent(tmp_path, goal: str, *, subagent_id=None):
    from run_agent import AIAgent
    shim, log = make_agy(tmp_path, "mcp")
    agent = AIAgent(model=None, provider="antigravity-acp", api_mode="antigravity_acp", api_key="no-key-required",
                    base_url=None, quiet_mode=True, skip_context_files=True, skip_memory=True, enabled_toolsets=[])
    ws = tmp_path / "ws"
    ws.mkdir(exist_ok=True)
    agent._antigravity_worker = AntigravityWorker(
        settings=replace(settings_for(shim)), executable=str(shim), agent_version="1.5.21", cwd=str(ws),
        model=Requested(None), effort=Requested(None), first_prompt=task_prompt(goal, None),
        owner_home=os.environ.get("HERMES_HOME"), subagent_id=subagent_id, goal=goal)
    return agent, log


def _logged(log, event):
    return [e for e in read_log(log) if e.get("event") == event]


def test_an_antigravity_chat_session_lists_the_tools_and_draws_through_agy(gw, tmp_path):
    gw.advertise()
    card = json.dumps(CARD)
    agent, log = _antigravity_agent(tmp_path, f"MCPLIST:\nMCP: ui_render {card}")
    gw.sessions["ui-1"]["agent"] = agent
    result = agent.run_conversation("go")
    assert "MCPLIST -> ui_render,ui_ask,canvas_edit" in result["final_response"], result["final_response"]
    assert "MCP ui_render -> ok" in result["final_response"]
    (servers,) = _logged(log, "mcp_servers")
    assert [s["name"] for s in servers["servers"]] == [bridge_mod.CHAT_SERVER_NAME]  # a chat scope (GR7)
    (init,) = _logged(log, "mcp_initialized")
    assert guidance.SURFACES_GUIDANCE in init["result"]["instructions"]
    stored = gw.store.find_by_name("chat", CARD["name"])
    assert stored is not None and gw.events("ui.surface.snapshot")[-1]["surface"]["surface_id"] == stored.surface_id
    assert agent._antigravity_worker.surface_bridge is None  # closed with the session (no follow-up for a chat)


def test_without_a_viewer_session_new_gets_no_mcp_server(gw, tmp_path):
    agent, log = _antigravity_agent(tmp_path, "MCPLIST:")
    gw.sessions["ui-1"]["agent"] = agent
    result = agent.run_conversation("go")
    assert "MCPLIST -> " in result["final_response"] and "ui_render" not in result["final_response"]
    assert _logged(log, "mcp_servers") == [{"event": "mcp_servers", "servers": []}]


# ── 1.9: every ACP agent, not only Antigravity (MB8) ──────────────────────────────────────────

@pytest.fixture
def acme(monkeypatch):
    """A fixture ACP agent that is not Antigravity: ``acme-acp``, an out-of-tree external-process provider whose
    profile returns the generic :class:`~agent.acp_client.ACPClient`. Nothing names it in the bridge code."""
    import providers
    from agent.acp_client import ACPClient
    from providers.base import ProviderProfile

    class _AcmeProfile(ProviderProfile):
        def create_client(self, **kwargs):
            return ACPClient(**kwargs)

    profile = _AcmeProfile(name="acme-acp", display_name="Acme ACP", base_url="acp://acme",
                           auth_type="external_process", process_command="acme", process_args=("acp",))
    real = providers.get_provider_profile
    monkeypatch.setattr(providers, "get_provider_profile",
                        lambda name, *a, **k: profile if str(name or "").lower() == "acme-acp" else real(name, *a, **k))
    return profile


def _acme_agent(tmp_path):
    from run_agent import AIAgent
    shim, log = make_agy(tmp_path, "mcp", name="acme")  # a stand-in ACP server: speaks ACP, starts MCP servers
    agent = AIAgent(model="acp", provider="acme-acp", base_url="acp://acme", api_key="acme-acp", acp_command=str(shim),
                    acp_args=["acp"], quiet_mode=True, skip_context_files=True, skip_memory=True,
                    enabled_toolsets=["ui_surfaces", "ui_canvas"])
    return agent, log


def _prompts(log) -> list[str]:
    return [e["frame"]["params"]["prompt"][0]["text"] for e in read_log(log)
            if e.get("event") == "recv" and e["frame"].get("method") == "session/prompt"]


def test_another_acp_agent_on_a_cloud_model_lists_the_tools_and_draws(gw, tmp_path, acme):
    gw.advertise()
    agent, log = _acme_agent(tmp_path)
    gw.sessions["ui-1"]["agent"] = agent
    result = agent.run_conversation(f"MCPLIST:\nMCP: ui_render {json.dumps(CARD)}")
    assert "MCPLIST -> ui_render,ui_ask,canvas_edit" in result["final_response"], result["final_response"]
    assert "MCP ui_render -> ok" in result["final_response"]
    (servers,) = _logged(log, "mcp_servers")
    assert [s["name"] for s in servers["servers"]] == [bridge_mod.CHAT_SERVER_NAME]  # a chat scope (GR7)
    (prompt,) = _prompts(log)
    assert '"name": "ui_render"' not in prompt  # carried by the bridge, not forwarded in the prompt as well
    stored = gw.store.find_by_name("chat", CARD["name"])
    assert stored is not None and gw.events("ui.surface.snapshot")[-1]["surface"]["surface_id"] == stored.surface_id


def test_another_acp_agent_on_a_local_model_gets_no_tools(gw, tmp_path, acme, monkeypatch):
    monkeypatch.setattr("hermes_cli.config.load_config_readonly",
                        lambda: {"providers": {"acme-acp": {"local": True}}})  # its model runs on the owner's network
    gw.advertise()
    agent, log = _acme_agent(tmp_path)
    gw.sessions["ui-1"]["agent"] = agent
    assert bridge_for(agent) is None
    result = agent.run_conversation("MCPLIST:")
    assert result["final_response"].strip() == "MCPLIST ->"  # no MCP server, so no tools listed
    assert _logged(log, "mcp_servers") == [{"event": "mcp_servers", "servers": []}]
    assert not gw.store.list_for("chat")


def test_another_acp_agent_without_a_viewer_gets_no_bridge(gw, tmp_path, acme):
    agent, log = _acme_agent(tmp_path)
    gw.sessions["ui-1"]["agent"] = agent
    agent.run_conversation("MCPLIST:")
    assert _logged(log, "mcp_servers") == [{"event": "mcp_servers", "servers": []}]


def test_a_thread_of_another_acp_agent_gets_its_grant(gw):
    """The worker scope reads the thread's own id and grant, not the Antigravity runtime."""
    child = _agent(provider="acme-acp", base_url="acp://acme", _subagent_id="sa-0-acme",
                   _visual_targets=VisualTargets(canvas="plan"))
    scope = scope_for(child)
    assert (scope.kind, scope.subagent_id, scope.tools) == ("worker", "sa-0-acme", ("canvas_edit",))


# ── 1.4: a thread with a visual grant ─────────────────────────────────────────────────────────

@pytest.fixture
def thread(gw, tmp_path):
    """An Antigravity thread of ``ui-1`` holding a grant for card ``preview``, running, in the real registry."""
    import model_tools
    model_tools.get_tool_definitions(enabled_toolsets=["ui_surfaces", "ui_canvas"], quiet_mode=True)
    gw.advertise()
    gw.db.create_session("child", source="subagent", parent_session_id="chat")
    goal = 'MCPLIST:\nMCP: ui_render {"name": "preview", "title": "Gemini preview", "fallback_text": "Ready", ' \
           '"a2ui": "root = Text(\\"Ready\\")"}'
    child, log = _antigravity_agent(tmp_path, goal, subagent_id=WORKER)
    child._subagent_id, child._delegate_depth = WORKER, 1
    child._visual_targets = VisualTargets(card="preview")
    _register_child(child, SimpleNamespace(session_id="chat"), "Draw a preview", owner_session_id="ui-1",
                    owner_transport=gw.phone, owner_session_record=gw.sessions["ui-1"])
    yield SimpleNamespace(agent=child, log=log)
    _unregister_subagent(WORKER, agent=child)


def test_a_thread_card_lands_in_the_originating_chat(gw, thread):
    result = thread.agent.run_conversation("go")
    assert "MCPLIST -> ui_render" in result["final_response"] and "ui_ask" not in result["final_response"]
    assert "MCP ui_render -> ok" in result["final_response"], result["final_response"]
    card = gw.store.find_by_name("chat", "preview")
    assert card is not None and card.revision == 1
    assert not gw.store.list_for("child")
    assert {sid for event, sid, _ in gw.emitted if event == "ui.surface.snapshot"} == {"ui-1"}


def test_a_thread_bridge_keeps_to_its_grant_and_needs_base_revision(gw, thread):
    bridge = bridge_for(thread.agent)
    assert bridge.scope.kind == "worker" and bridge.scope.tools == ("ui_render",)
    card = {"name": "preview", "title": "Gemini preview", "fallback_text": "Ready", "a2ui": 'root = Text("Ready")'}
    try:
        assert _text(bridge.call("ui_render", card))["revision"] == 1
        assert _text(bridge.call("ui_render", card))["reason"] == "stale_revision"
        assert _text(bridge.call("ui_render", {**card, "base_revision": 1}))["revision"] == 2
        assert "error" in _text(bridge.call("ui_render", {**card, "name": "elsewhere"}))
        assert "Unknown tool" in _text(bridge.call("ui_ask", card))["error"]
        text = bridge_mod.instructions(bridge.scope, "direct_json")
        assert "the card named preview" in text and "base_revision" in text
    finally:
        bridge.close()


def test_a_thread_on_a_local_model_gets_no_bridge_and_a_switch_onto_one_is_refused(gw, thread):
    """MB7 for a worker scope (hermes-agent-dc5.24): the thread's own provider decides, not the chat's."""
    card = {"name": "preview", "title": "Gemini preview", "fallback_text": "Ready", "a2ui": 'root = Text("Ready")'}
    agent = thread.agent
    bridge = bridge_for(agent)
    try:
        agent.provider, agent.base_url = "lmstudio", "http://127.0.0.1:1234/v1"  # a fallback onto a local model
        refused = _text(bridge.call("ui_render", card))
    finally:
        bridge.close()
    assert refused["reason"] == "local_model"
    assert bridge_for(agent) is None
    assert gw.store.find_by_name("chat", "preview") is None


def test_a_thread_without_a_grant_gets_no_bridge(gw, tmp_path):
    gw.advertise()
    child, _log = _antigravity_agent(tmp_path, "x", subagent_id="sa-0-nogrant")
    assert scope_for(child) is None


# ── 1.5: guidance in the MCP instructions ─────────────────────────────────────────────────────

def test_instructions_match_the_offered_tools_and_the_payload_form(gw, monkeypatch):
    gw.advertise(surfaces={"schema": 1, "renderers": {"a2ui": {"versions": ["1.0"],
                                                              "catalogs": [fixtures.a2ui.HERMES_CATALOG_ID]}}})
    bridge = _chat_bridge(gw)
    try:
        init = bridge.handle({"id": 1, "method": "initialize", "params": {"protocolVersion": "2025-06-18"}})
        tools = [t["name"] for t in bridge.handle({"id": 2, "method": "tools/list"})["result"]["tools"]]
    finally:
        bridge.close()
    text = init["result"]["instructions"]
    assert tools == ["ui_render", "ui_ask"]
    assert text.endswith(guidance.prompt_section(("ui_render", "ui_ask"), payload_form=payload_form.EXPRESS))
    assert guidance.EXPRESS_GUIDANCE in text and guidance.CANVAS_GUIDANCE not in text
    assert f"at most {int(bridge_mod.MAX_ASK_SECONDS)} seconds" in text

    # A live chat runs as ``antigravity`` and a thread as ``antigravity-acp``: an entry under any of
    # Antigravity's names pins both (hermes-agent-dc5.38).
    for key in ("antigravity", "antigravity-acp", "agy"):
        monkeypatch.setattr("hermes_cli.config.load_config_readonly",
                            lambda key=key: {"ui_surfaces": {"payload_forms": {key: "direct_json"}}})
        for provider in ("antigravity", "antigravity-acp"):
            pinned = _chat_bridge(gw, _agent(provider=provider))
            try:
                text = bridge_mod.instructions(pinned.scope, pinned.payload_form)
                assert guidance.DIRECT_JSON_GUIDANCE in text, (key, provider)
            finally:
                pinned.close()


def test_instructions_carry_the_vega_lite_section_when_the_agent_was_built_with_it(gw):
    """The chat agent's ``_surface_vega_lite`` (a viewer drew renderer vega_lite at build time) selects the
    Vega-Lite section, as in the native system prompt (hermes-agent-dc5.38)."""
    gw.advertise()
    texts = {}
    for mark in (False, True):
        bridge = _chat_bridge(gw, _agent(_surface_vega_lite=mark))
        try:
            texts[mark] = bridge.handle({"id": 1, "method": "initialize", "params": {}})["result"]["instructions"]
            assert texts[mark].endswith(guidance.prompt_section(bridge.scope.card_tools, payload_form=bridge.payload_form,
                                                                vega_lite=mark))
        finally:
            bridge.close()
    assert guidance.VEGA_LITE_GUIDANCE in texts[True] and guidance.VEGA_LITE_GUIDANCE not in texts[False]


# ── 1.6: snapshot at once, answers, taps and timeouts ─────────────────────────────────────────

def test_the_snapshot_is_sent_before_agy_gets_the_result(gw, monkeypatch):
    gw.advertise()
    order: list = []
    real_emit = server._emit
    monkeypatch.setattr(server, "_emit", lambda event, sid, payload=None: (order.append(event), real_emit(event, sid, payload)))
    bridge = _chat_bridge(gw)
    relay = _Relay(bridge.relay_server())
    try:
        reply = relay.request("tools/call", {"name": "ui_render", "arguments": CARD})
        order.append("result")
    finally:
        relay.close()
        bridge.close()
    assert _text(reply["result"])["revision"] == 1
    assert order.index("ui.surface.snapshot") < order.index("result")


def _ask_in_background(relay, args):
    out: dict = {}

    def run():
        out["reply"] = relay.request("tools/call", {"name": "ui_ask", "arguments": args})
    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    return thread, out


def _wait_for(predicate, timeout=10.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(0.02)
    raise AssertionError("timed out")


def test_an_answer_returns_to_the_waiting_call(gw):
    gw.advertise()
    bridge = _chat_bridge(gw)
    relay = _Relay(bridge.relay_server())
    try:
        waiting, out = _ask_in_background(relay, {**CARD, "name": "pick_one"})
        _wait_for(lambda: gw.store.find_by_name("chat", "pick_one") is not None)
        form = gw.store.find_by_name("chat", "pick_one")
        answer = gw.call("ui.surface.action", surface_id=form.surface_id, revision=form.revision,
                         action="pick_option", request_id="req-1", context={"option": ["B"]})
        waiting.join(10)
    finally:
        relay.close()
        bridge.close()
    assert answer["result"]["kind"] == "answer"
    got = _text(out["reply"]["result"])
    assert (got["answered"], got["action"], got["context"]) == (True, "pick_option", {"option": ["B"]})


def test_a_form_times_out_under_agys_call_timeout(gw, monkeypatch):
    from ui_surfaces import asks
    seen: list = []
    real_wait = asks.wait
    monkeypatch.setattr(asks, "wait", lambda ask, seconds, **kw: (seen.append(seconds), real_wait(ask, 0.2, **kw))[1])
    gw.advertise()
    bridge = _chat_bridge(gw)
    try:
        default = _text(bridge.call("ui_ask", {**CARD, "name": "pick_one"}))
        longest = _text(bridge.call("ui_ask", {**CARD, "name": "pick_two", "timeout_seconds": 3600}))
    finally:
        bridge.close()
    assert bridge_mod.MAX_ASK_SECONDS < bridge_mod.AGY_MCP_CALL_TIMEOUT_SECONDS
    assert seen == [bridge_mod.MAX_ASK_SECONDS, bridge_mod.MAX_ASK_SECONDS]
    assert (default["answered"], default["reason"]) == (False, "timeout")
    assert (longest["answered"], longest["reason"]) == (False, "timeout")


def test_agy_cancelling_the_call_ends_the_form(gw):
    gw.advertise()
    bridge = _chat_bridge(gw)
    relay = _Relay(bridge.relay_server())
    try:
        waiting, out = _ask_in_background(relay, {**CARD, "name": "pick_one"})
        _wait_for(lambda: gw.store.find_by_name("chat", "pick_one") is not None)
        relay.send("notifications/cancelled", {"requestId": 1}, notify=True)
        waiting.join(10)
    finally:
        relay.close()
        bridge.close()
    assert (_text(out["reply"]["result"])["answered"], _text(out["reply"]["result"])["reason"]) == (False, "interrupted")


def test_a_tap_on_a_bridge_card_is_a_hidden_turn_to_the_sessions_acp_agent(gw, monkeypatch):
    """The card is the chat session's own, so a tap goes to that session's agent: the ACP agent, whose next
    ``session/prompt`` is the labelled block (agent/antigravity_runtime.py, same live ACP session)."""
    calls: list = []
    monkeypatch.setitem(server._methods, "prompt.submit",
                        lambda rid, params: calls.append(params) or {"jsonrpc": "2.0", "id": rid,
                                                                      "result": {"status": "streaming"}})
    gw.advertise()
    bridge = _chat_bridge(gw)
    try:
        card = _text(bridge.call("ui_render", CARD))
    finally:
        bridge.close()
    tapped = gw.call("ui.surface.action", surface_id=card["surface_id"], revision=1, action="pick_option",
                     request_id="req-1", context={"option": ["B"]})
    assert tapped["result"]["kind"] == "follow_up"
    (submitted,) = calls
    assert submitted["session_id"] == "ui-1" and submitted["display_kind"] == "hidden"
    assert "[surface action]" in submitted["text"]
