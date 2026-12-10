"""Local models answer in text (surface-guardrails-and-baseline tasks 1.2 and 1.3, docs/ui-surfaces.md §1
and §6): an agent built for a model that runs on the owner's network is offered no surface tool and no
surface guidance, whatever its viewers advertise; a turn that a fallback moved onto a local model has
its surface writes refused, gets the refusal as the tool result, and its row is marked text-only."""

import json
import threading
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from agent.system_prompt import build_system_prompt
from hermes_state import SessionDB
from tests.tui_gateway import test_ui_canvas as canvas_tests
from tests.ui_surfaces.conftest import load
from tui_gateway import server
from ui_surfaces import a2ui
from ui_surfaces.guidance import CANVAS_GUIDANCE, SURFACES_GUIDANCE, prompt_section
from ui_surfaces.service import LOCAL_MODEL_REFUSAL
from ui_surfaces.store import SurfaceStore

gw = canvas_tests.gw  # the fixture of the canvas tests
SURFACE_TOOLS = {"ui_render", "ui_ask", "canvas_edit"}
CARD = load("render/valid_follow_up_card.json")["tool_args"]
# The fixtures replayed here are catalog version 1 payloads, so this viewer draws version 1 (as the app did
# before catalog 1.1); test_ui_surfaces_catalog_versions.py covers version 1.1 viewers.
BOTH = {"schema": 1, "renderers": {"a2ui": {"versions": ["1.0"], "catalogs": [a2ui.HERMES_V1_CATALOG_ID]},
                                   "canvas": {"versions": ["1"]}}}
LM_STUDIO = {"provider": "lmstudio", "base_url": "http://127.0.0.1:1234/v1"}
TAILNET = {"provider": "custom", "requested_provider": "custom", "base_url": "http://100.88.7.6:1234/v1"}
CLOUD = {"provider": "openrouter", "base_url": "https://openrouter.ai/api/v1"}


@pytest.fixture(autouse=True)
def _no_config_overrides(monkeypatch):
    """The owner's config is never read: no ``local:`` key anywhere."""
    monkeypatch.setattr("hermes_cli.config.load_config_readonly", dict)


def _names(enabled, disabled=None) -> set:
    import model_tools
    return {tool["function"]["name"] for tool in model_tools.get_tool_definitions(
        enabled_toolsets=enabled, disabled_toolsets=disabled, quiet_mode=True, skip_tool_search_assembly=True)}


# ── 1.2: withheld at build ────────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("runtime", [LM_STUDIO, TAILNET], ids=["lm_studio", "tailscale_custom"])
def test_a_local_runtime_gets_no_surface_tools_whatever_the_viewer_advertised(gw, runtime):
    gw.advertise(surfaces=BOTH)
    named = server._surface_session_toolsets("ui-1", ["file", "terminal"], None, runtime=runtime)
    unrestricted = server._surface_session_toolsets("ui-1", None, None, runtime=runtime)

    assert named == (["file", "terminal"], None)
    for enabled, disabled in (named, unrestricted):
        names = _names(enabled, disabled)
        assert "terminal" in names and not (SURFACE_TOOLS & names)
        assert prompt_section(names) == ""


def test_the_same_viewer_with_a_cloud_runtime_gets_them_as_before(gw):
    gw.advertise(surfaces=BOTH)
    assert server._surface_session_toolsets("ui-1", ["file"], None, runtime=CLOUD) == (
        server._surface_session_toolsets("ui-1", ["file"], None)) == (["file", "ui_surfaces", "ui_canvas"], None)


def test_make_agent_hands_the_resolved_runtime_to_the_fold(gw, monkeypatch):
    """The wiring: ``_make_agent`` builds an LM Studio agent without the tools, a cloud one with them."""
    gw.advertise(surfaces=BOTH)
    captured: list = []
    monkeypatch.setattr("run_agent.AIAgent", lambda **kwargs: captured.append(kwargs) or SimpleNamespace(**kwargs))
    monkeypatch.setattr(server, "_load_cfg", dict)
    monkeypatch.setattr(server, "_load_enabled_toolsets", lambda platform=None: ["file"])
    for runtime in (LM_STUDIO, CLOUD):
        monkeypatch.setattr(server, "_resolve_agent_model_runtime", lambda *_a, r=runtime: ("m", dict(r)))
        server._make_agent("ui-1", "chat")
    assert captured[0]["provider"] == "lmstudio" and captured[0]["enabled_toolsets"] == ["file"]
    assert captured[1]["provider"] == "openrouter"
    assert captured[1]["enabled_toolsets"] == ["file", "ui_surfaces", "ui_canvas"]


@pytest.fixture
def prompt_of(tmp_path, monkeypatch):
    """``prompt_of(runtime)``: the tools and system prompt of a real agent built for *runtime* in a session
    whose client advertised cards and the canvas."""
    from run_agent import AIAgent

    monkeypatch.setenv("OPENROUTER_API_KEY", "test-key")
    workdir = tmp_path / "work"
    workdir.mkdir()
    monkeypatch.chdir(workdir)
    db = SessionDB(db_path=tmp_path / "state.db")
    db.create_session("chat", source="desktop")
    monkeypatch.setattr(server, "_get_db", lambda: db)

    def prompt_of(runtime):
        client = canvas_tests._Transport()
        record = {"session_key": "chat", "history": [], "history_lock": threading.RLock(), "transport": client,
                  "agent": None, "running": False}
        monkeypatch.setattr(server, "_sessions", {"ui-1": record})
        server.dispatch({"id": 1, "method": "client.capabilities", "params": {"surfaces": BOTH}}, transport=client)
        enabled, disabled = server._surface_session_toolsets("ui-1", ["file", "delegation"], None, runtime=runtime)
        with patch("agent.process_bootstrap.OpenAI"):
            agent = AIAgent(
                api_key="test-key-1234567890", base_url="https://openrouter.ai/api/v1", model="test/model",
                quiet_mode=True, session_db=db, session_id="chat", skip_context_files=True, skip_memory=True,
                platform="desktop", enabled_toolsets=enabled, disabled_toolsets=disabled)
        return set(agent.valid_tool_names), build_system_prompt(agent)

    yield prompt_of
    db.close()


def test_an_lm_studio_agent_has_neither_the_tools_nor_the_guidance_in_its_prompt(prompt_of):
    tools, prompt = prompt_of(LM_STUDIO)
    assert not (SURFACE_TOOLS & tools)
    assert SURFACES_GUIDANCE not in prompt and CANVAS_GUIDANCE not in prompt
    for word in ("ui_render", "ui_ask", "canvas_edit", "## Cards and forms"):
        assert word not in prompt, word

    tools, prompt = prompt_of(CLOUD)
    assert SURFACE_TOOLS <= tools
    assert prompt.count(SURFACES_GUIDANCE) == 1 and prompt.count(CANVAS_GUIDANCE) == 1


# ── 1.3: refused at write after a fallback ────────────────────────────────────────────────────

def _reply(content, tool_calls=None):
    message = SimpleNamespace(content=content, tool_calls=tool_calls)
    return SimpleNamespace(
        choices=[SimpleNamespace(message=message, finish_reason="tool_calls" if tool_calls else "stop")],
        model="test/model", usage=SimpleNamespace(prompt_tokens=200, completion_tokens=20, total_tokens=220))


def _draw(call_id: str, name: str = "option_compare"):
    return SimpleNamespace(id=call_id, type="function", function=SimpleNamespace(
        name="ui_render", arguments=json.dumps({**CARD, "name": name})))


@pytest.fixture
def _no_network(monkeypatch):
    """No request leaves the process: a model call that slipped past the mock fails here instead of
    reaching a real provider or a real LM Studio on this machine."""
    import socket

    real_connect = socket.socket.connect

    def connect(self, address):
        if self.family in (socket.AF_INET, socket.AF_INET6):
            raise OSError("network disabled in this test")
        return real_connect(self, address)
    monkeypatch.setattr(socket.socket, "connect", connect)
    monkeypatch.setattr(socket, "create_connection", lambda *a, **k: (_ for _ in ()).throw(
        OSError("network disabled in this test")))


@pytest.fixture
def turn(tmp_path, monkeypatch, _no_network):
    """A session built on a cloud provider for a client that draws cards, with a local fallback."""
    from run_agent import AIAgent

    monkeypatch.setenv("OPENROUTER_API_KEY", "test-key")
    db = SessionDB(db_path=tmp_path / "state.db")
    db.create_session("chat", source="desktop")
    monkeypatch.setattr(server, "_get_db", lambda: db)
    phone = canvas_tests._Transport()
    record = {"session_key": "chat", "history": [], "history_lock": threading.RLock(), "transport": phone,
              "agent": None, "running": False}
    monkeypatch.setattr(server, "_sessions", {"ui-1": record})
    server.dispatch({"id": 1, "method": "client.capabilities", "params": {"surfaces": BOTH}}, transport=phone)
    enabled, disabled = server._surface_session_toolsets("ui-1", ["file"], None, runtime=CLOUD)
    with patch("agent.process_bootstrap.OpenAI"):
        agent = AIAgent(
            api_key="test-key-1234567890", base_url="https://openrouter.ai/api/v1", model="test/model",
            quiet_mode=True, session_db=db, session_id="chat", skip_context_files=True,
            skip_memory=True, platform="desktop", enabled_toolsets=enabled, disabled_toolsets=disabled,
            tool_progress_callback=lambda event, name=None, preview=None, args=None, **kw: server._on_tool_progress(
                "ui-1", event, name, preview, args, **kw))
    agent.client, agent.tool_delay, agent.save_trajectories = MagicMock(), 0, False
    record["agent"] = agent

    def run(prompt: str, *replies):
        agent.client.chat.completions.create.side_effect = list(replies)
        tokens = server._set_session_context("chat", ui_session_id="ui-1")
        try:
            history = db.get_messages_as_conversation("chat", repair_alternation=True)
            return agent.run_conversation(user_message=prompt, conversation_history=history, task_id="chat",
                                          persist_user_message=prompt)
        finally:
            server._clear_session_context(tokens)

    def fall_back():
        """The provider fails over to a local fallback in place, without rebuilding the tool list: the route
        attributes ``agent.route_binding.bind_route_entry`` swaps, onto a ``custom`` endpoint served over
        Tailscale (LM Studio on the Mac Studio seen from another machine). The client stays the mock: the
        binder's client rebuild and its probes of the local server are not what is under test."""
        agent._config_context_length = None
        agent.model, agent.provider, agent.requested_provider = "qwen3-8b", "custom", "custom"
        agent.base_url, agent._fallback_activated = TAILNET["base_url"], True
        agent._create_request_openai_client = lambda **_kw: agent.client

    yield SimpleNamespace(db=db, agent=agent, phone=phone, run=run, fall_back=fall_back, record=record)
    db.close()


def test_a_fallback_to_a_local_model_refuses_ui_render_and_marks_the_turn_text_only(turn):
    # On the cloud provider the card is drawn as before, and its row carries no mark.
    turn.run("Compare the options", _reply("Side by side.", [_draw("call_cloud")]), _reply("B is cheapest."))
    drawn = SurfaceStore(turn.db).find_by_name("chat", "option_compare")
    assert drawn is not None and drawn.revision == 1
    assert turn.agent.model == "test/model"  # the cloud turn ran on the mock, no failover of its own

    turn.fall_back()
    assert turn.agent.provider == "custom" and "ui_render" in turn.agent.valid_tool_names  # tools stay listed

    # The next model call asks for a card. The tool runs through the registry exactly as the agent's tool
    # executor would, inside the session's turn; then the result row is stored and ``tool.completed`` fires.
    # (A mocked model turn after an in-place provider switch is not reliable here: see the report.)
    import model_tools
    from tools.approval_context import reset_current_observability_context, set_current_observability_context
    tokens = server._set_session_context("chat", ui_session_id="ui-1")
    ids = set_current_observability_context(tool_call_id="call_local")
    try:
        result = model_tools.handle_function_call("ui_render", {**CARD, "name": "hosting_plans"}, task_id="chat",
                                                 tool_call_id="call_local")
    finally:
        reset_current_observability_context(ids)
        server._clear_session_context(tokens)
    turn.db.append_message("chat", "assistant", "Let me draw it.", tool_calls=[
        {"id": "call_local", "type": "function", "function": {"name": "ui_render", "arguments": "{}"}}])
    turn.db.append_message("chat", "tool", result, tool_name="ui_render", tool_call_id="call_local")
    server._on_tool_progress("ui-1", "tool.completed", "ui_render", None, None, result=result)

    # No surface: nothing stored, no snapshot sent.
    assert SurfaceStore(turn.db).find_by_name("chat", "hosting_plans") is None
    snapshots = [f for f in turn.phone.frames if f.get("method") == "event"
                 and f["params"]["type"] == "ui.surface.snapshot"]
    assert len(snapshots) == 1  # the cloud card's only

    # The model is handed the refusal as the tool result.
    told = json.loads(result)
    assert told.get("reason") == "local_model" and LOCAL_MODEL_REFUSAL in told["error"]

    # The refused call's row is marked text-only; the cloud card's rows are not.
    rows = {row.get("tool_call_id"): row for row in turn.db.get_messages("chat") if row["role"] == "tool"}
    assert rows["call_local"]["display_metadata"] == {"text_only": True}
    assert rows["call_local"].get("display_kind") is None  # an ordinary tool row, not a surface
    assert "text_only" not in (rows["call_cloud"]["display_metadata"] or {})
    assert not turn.record.get(server._TEXT_ONLY_PENDING)


def test_a_local_turn_cannot_ask_or_edit_the_canvas_either(gw, monkeypatch):
    from tools.approval_context import reset_current_observability_context, set_current_observability_context
    from tools.ui_ask_tool import ui_ask_tool

    gw.advertise(surfaces=BOTH)
    gw.sessions["ui-1"]["agent"] = SimpleNamespace(**LM_STUDIO, requested_provider="lmstudio")

    result = gw.edit()
    assert result["reason"] == "local_model" and gw.store.find_by_name("chat", "plan") is None

    tokens = server._set_session_context("chat", ui_session_id="ui-1")
    ids = set_current_observability_context(tool_call_id="call_ask")
    try:
        asked = json.loads(ui_ask_tool({**CARD, "name": "pick_one"}))
    finally:
        reset_current_observability_context(ids)
        server._clear_session_context(tokens)
    assert asked["reason"] == "local_model" and gw.store.find_by_name("chat", "pick_one") is None

    # Both rows are marked once stored.
    for call_id, tool, outcome in (("call_1", "canvas_edit", result), ("call_ask", "ui_ask", asked)):
        gw.db.append_message("chat", "assistant", "", tool_calls=[
            {"id": call_id, "type": "function", "function": {"name": tool, "arguments": "{}"}}])
        gw.db.append_message("chat", "tool", json.dumps(outcome), tool_name=tool, tool_call_id=call_id)
        server._on_tool_progress("ui-1", "tool.completed", tool, None, None, result=json.dumps(outcome))
    marked = {row["tool_call_id"]: row["display_metadata"] for row in gw.db.get_messages("chat") if row["role"] == "tool"}
    assert marked == {"call_1": {"text_only": True}, "call_ask": {"text_only": True}}


def test_a_cloud_turn_draws_as_before(gw):
    gw.advertise(surfaces=BOTH)
    gw.sessions["ui-1"]["agent"] = SimpleNamespace(**CLOUD, requested_provider="openrouter")
    result = gw.edit()
    assert "error" not in result and gw.store.find_by_name("chat", "plan") is not None
    row = next(row for row in gw.db.get_messages("chat") if row["role"] == "tool")
    assert "text_only" not in (row["display_metadata"] or {})
