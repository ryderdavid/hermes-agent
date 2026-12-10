"""Route A of openspec gemini-chat-routes, tasks 1.4 and 2.1-2.4: a chat agent on provider ``antigravity`` runs
its turns in one kept-open ACP session of the fake ``agy`` (tests/fixtures/fake_agy_acp.py), never spends metered
money (GR12), closes its session only for the GR3 reasons, keeps it through an interrupt agy honours (GR5), and
comes back by re-seed (or resume on a verified agy) after a close (GR4). No real ``agy``, no model call, and no
outgoing network connection."""

from __future__ import annotations

import json
import socket
import threading
import time

import pytest

from agent import antigravity_route as route
from agent import antigravity_worker as aw
from agent.antigravity_chat import (
    ACP_SESSION_KEY, FRESH_SESSION_NOTE, RESEED_HEADER, RESEED_LIMIT, close_chat_session, ensure_chat_worker,
    reseed_text,
)
from tests.agent._antigravity_fixtures import make_agy, read_log, sent_methods, spawn_event

CHAT = "chat-key-1"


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
    route.clear_cache()
    yield
    aw.close_all_workers("test_teardown")
    route.clear_cache()


def _write_config(home, command, extra: dict | None = None):
    import yaml
    cfg = {"model": {"default": "gemini-4-neon", "provider": "antigravity"},
           "delegation": {"external_workers": {"antigravity": {
               "command": str(command), "startup_timeout_seconds": 5, "cancel_timeout_seconds": 2}}},
           **(extra or {})}
    (home / "config.yaml").write_text(yaml.safe_dump(cfg), encoding="utf-8")


@pytest.fixture
def chat(tmp_path, monkeypatch):
    """``chat(mode, **config)`` -> (agent, log): a chat agent on route A against the fake agy in ``mode``."""
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    monkeypatch.chdir(tmp_path)

    def build(mode="ok", *, key=CHAT, session_db=None, extra=None, model="gemini-4-neon", version="1.5.21"):
        from run_agent import AIAgent
        shim, log = make_agy(tmp_path, mode, version=version)
        _write_config(tmp_path, shim, extra)
        agent = AIAgent(model=model, provider="antigravity", api_mode="antigravity_acp", api_key="no-key-required",
                        base_url="acp://agy", quiet_mode=True, skip_context_files=True, skip_memory=True,
                        enabled_toolsets=[], session_id=key, session_db=session_db)
        statuses: list = []
        agent.status_callback = lambda kind, message: statuses.append(str(message))
        agent._test_statuses = statuses
        ensure_chat_worker(agent, key)
        return agent, log
    return build


def _prompts(log):
    return [e["frame"]["params"]["prompt"][0]["text"] for e in read_log(log)
            if e.get("event") == "recv" and e["frame"].get("method") == "session/prompt"]


def _spawns(log):
    return sum(1 for e in read_log(log) if e.get("event") == "spawn")


# -- 1.4 _make_agent attaches a chat worker ---------------------------------------------------------------

def test_make_agent_attaches_a_chat_worker_and_the_turn_runs_in_agy(tmp_path, monkeypatch):
    from tui_gateway import server
    shim, log = make_agy(tmp_path, "ok")
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    monkeypatch.setenv("HERMES_IGNORE_RULES", "1")
    _write_config(tmp_path, shim)
    monkeypatch.setattr(server, "_hermes_home", tmp_path)
    monkeypatch.setattr(server, "_get_db", lambda: None)
    monkeypatch.setattr(server, "_load_fallback_model",
                        lambda: [{"provider": "openrouter", "model": "google/gemini-4-neon", "api_key": "or-key"}])
    agent = server._make_agent("sid", CHAT, context_cwd_is_launch_artifact=False)
    worker = agent._antigravity_worker
    assert agent.provider == "antigravity" and agent.api_mode == "antigravity_acp" and agent.client is None
    assert worker.is_chat and worker.subagent_id is None and worker.chat_session_key == CHAT
    assert worker.settings.sandbox is True and worker.executable == str(shim)  # the delegation launch settings
    assert worker.settings.idle_timeout_seconds == 1800  # the chat's own idle clock, not the thread one
    assert agent._fallback_chain == [] and agent._fallback_model is None  # no silent move to another model
    assert agent.compression_enabled is False
    result = agent.run_conversation("hello there")
    assert result["completed"] is True and result["final_response"] == "ok"
    assert _prompts(log) == ["hello there"]
    assert aw.chat_worker(CHAT) is worker and worker.session.state == "idle"  # kept open after the turn


def test_auxiliary_tasks_never_resolve_to_antigravity(tmp_path, monkeypatch):
    from agent import auxiliary_client
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    shim, log = make_agy(tmp_path, "ok")
    _write_config(tmp_path, shim)
    for name in ("antigravity", "agy", "antigravity-acp"):
        assert auxiliary_client.resolve_provider_client(name, "gemini-4-neon") == (None, None)
    runtime = route.antigravity_runtime()
    routed = auxiliary_client._try_main_provider_route("antigravity", "gemini-4-neon", runtime["base_url"],
                                                       runtime["api_key"], runtime["api_mode"])
    assert routed is None and read_log(log) == []  # agy was never started for a side task


def test_a_title_uses_the_configured_auxiliary_model(tmp_path, monkeypatch):
    """The title of an Antigravity chat is made by ``auxiliary.title_generation``, never by agy."""
    from agent import auxiliary_client
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    shim, log = make_agy(tmp_path, "ok")
    _write_config(tmp_path, shim, {"auxiliary": {"title_generation": {
        "provider": "custom", "model": "aux-title-model", "base_url": "http://aux.invalid/v1", "api_key": "aux-k"}}})
    seen = []

    def fake_resolve(provider, model=None, **kwargs):
        seen.append(provider)
        if provider in ("antigravity", "agy"):
            return None, None
        return object(), model
    monkeypatch.setattr(auxiliary_client, "resolve_provider_client", fake_resolve)
    client, model = auxiliary_client.get_text_auxiliary_client(
        "title_generation", main_runtime={**route.antigravity_runtime(), "model": "gemini-4-neon"})
    assert client is not None and model == "aux-title-model"
    assert "antigravity" not in seen and read_log(log) == []


# -- 2.1 billing guard ------------------------------------------------------------------------------------

def test_agy_gets_no_google_or_gemini_credential(chat, monkeypatch):
    for key in ("GEMINI_API_KEY", "GOOGLE_API_KEY", "GOOGLE_CLOUD_PROJECT", "GOOGLE_GENAI_USE_VERTEXAI",
                "GOOGLE_APPLICATION_CREDENTIALS", "GEMINI_MODEL", "VERTEX_PROJECT", "GOOGLE_CLOUD_QUOTA_PROJECT"):
        monkeypatch.setenv(key, "planted-metered-credential")
    agent, log = chat()
    assert agent.run_conversation("hi")["completed"] is True
    env = spawn_event(log)["env"]
    leaked = [k for k in env if k.upper().startswith(("GEMINI", "GOOGLE_", "VERTEX_"))]
    assert leaked == [] and "planted-metered-credential" not in json.dumps(env)
    argv = spawn_event(log)["argv"]
    assert "planted-metered-credential" not in " ".join(argv)
    assert "authenticate" not in sent_methods(log)  # no sign-in, so no gemini-api-key method either


def test_an_api_key_sign_in_refuses_the_route_and_spends_nothing(chat, _no_network, monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "planted-metered-credential")
    agent, log = chat("api_key_signin", extra={"fallback_providers": [{"provider": "gemini", "model": "gemini-4-neon"}]})
    result = agent.run_conversation("hi")
    assert result["completed"] is False and route.API_KEY_SIGN_IN in result["error"]
    assert _prompts(log) == [] and "authenticate" not in sent_methods(log)
    assert agent.provider == "antigravity" and agent.api_mode == "antigravity_acp"  # no metered fallback
    assert _no_network == []  # no HTTP request anywhere
    assert route.inventory_row()["unavailable_reason"] == route.API_KEY_SIGN_IN


def test_the_sign_in_guard_reads_agy_1_5_25s_tier_object():
    """The shapes agy 1.5.25 sent in the live smoke (2026-12-07; values made up): the subscription passes, only the
    tier's id or name can name an API key, and its upgrade link never counts."""
    from agent.transports.antigravity_acp_session import api_key_sign_in
    tier = {"name": "Google AI Test", "id": "g1-test-tier", "upgradeUri": "https://antigravity.google/g1-upgrade"}
    assert not api_key_sign_in({"antigravity": {"tier": tier}}, {"antigravity": {"tier": True}})
    assert not api_key_sign_in({"antigravity": {"tier": {**tier, "upgradeUri": "https://example.test/apikey-help"}}})
    assert api_key_sign_in({"antigravity": {"tier": {**tier, "id": "gemini-api-key"}}})
    assert api_key_sign_in({"antigravity": {"tier": {"name": "Gemini API key"}}})
    assert api_key_sign_in({"antigravity": {"authMethod": "gemini_api_key"}})


def test_not_signed_in_ends_the_turn_and_never_falls_back(chat, _no_network, monkeypatch):
    monkeypatch.setenv("OPENROUTER_API_KEY", "sk-or-planted")
    agent, log = chat("auth_required",
                      extra={"fallback_providers": [{"provider": "openrouter", "model": "google/gemini-4-neon"}]})
    result = agent.run_conversation("hi")
    assert result["completed"] is False and "not signed in" in result["error"]
    assert "authenticate" not in sent_methods(log) and _prompts(log) == []
    assert agent.provider == "antigravity" and _no_network == []
    assert route.inventory_row()["unavailable_reason"] == route.NOT_SIGNED_IN


def test_route_b_budget_fallback_lands_on_antigravity_through_this_provider(chat, _no_network, monkeypatch):
    """Route B's Fall back (agent/gemini_route._fall_back) moves a metered chat to Antigravity gemini-4-neon: it
    resolves through the antigravity provider and the next turn runs in agy, with no metered fallback left."""
    from agent import gemini_route
    from run_agent import AIAgent
    _agent, log = chat()  # writes the config naming the fake agy
    monkeypatch.setattr(gemini_route, "_load_config", lambda: {"providers": {"gemini": {
        "enabled": True, "key_ref": gemini_route.DEFAULT_KEY_REF,
        "budget": {"at_limit": "fallback", "fallback_model": {"provider": "antigravity", "model": "gemini-4-neon"}}}}})
    metered = AIAgent(model="gemini-4-neon", provider="gemini", api_mode="chat_completions",
                      api_key=gemini_route.ROUTE_KEY_PLACEHOLDER,
                      base_url="https://generativelanguage.googleapis.com/v1beta", quiet_mode=True,
                      skip_context_files=True, skip_memory=True, enabled_toolsets=[], session_id="metered-chat",
                      fallback_model=[{"provider": "openrouter", "model": "google/gemini-4-neon"}])
    failure = gemini_route._fall_back(metered, {"fallback_provider": "antigravity", "fallback_model": "gemini-4-neon"})
    assert failure is None
    assert metered.provider == "antigravity" and metered.api_mode == "antigravity_acp"
    assert metered._fallback_chain == [] and metered.compression_enabled is False
    result = metered.run_conversation("carry on")
    assert result["completed"] is True and result["final_response"] == "ok"
    assert metered._antigravity_worker.chat_session_key == "metered-chat" and _no_network == []
    assert _prompts(log) == ["carry on"]


# -- 2.2 chat holder, idle map, close reasons, cap --------------------------------------------------------

def test_second_turn_reaches_the_same_session(chat):
    agent, log = chat()
    first = agent.run_conversation("one")
    second = agent.run_conversation("two", conversation_history=first["messages"])
    assert second["completed"] is True
    assert first["external_runtime"]["acp_session_id"] == second["external_runtime"]["acp_session_id"]
    assert _spawns(log) == 1 and _prompts(log) == ["one", "two"]


def test_switching_between_antigravity_models_keeps_the_session(chat):
    agent, log = chat()
    first = agent.run_conversation("one")
    agent.model = "gemini-4-carbon"  # /model gemini-4-carbon on the same route
    second = agent.run_conversation("two", conversation_history=first["messages"])
    assert second["completed"] is True and _spawns(log) == 1
    sets = [e["frame"]["params"] for e in read_log(log) if e.get("event") == "recv"
            and e["frame"].get("method") == "session/set_config_option"]
    assert {"configId": "model", "value": "gemini-4-carbon"} in [
        {k: v for k, v in params.items() if k != "sessionId"} for params in sets]
    assert second["external_runtime"]["model"]["value"] == "gemini-4-carbon"


def test_idle_close_after_the_timeout_ends_the_process(chat):
    agent, _log = chat()
    agent.run_conversation("one")
    worker = agent._antigravity_worker
    client = worker.session.client
    assert aw.expire_idle(time.monotonic() + 1700) == []  # within 30 minutes: kept
    assert aw.expire_idle(time.monotonic() + 1801) == [CHAT]
    assert worker.session.state == "terminal" and not client.is_alive()
    assert aw.chat_worker(CHAT) is None and aw.chat_ended_reason(CHAT) == "idle_expired"


def test_a_reconnect_leaves_the_session_and_its_idle_clock_alone(chat):
    agent, log = chat()
    agent.run_conversation("one")
    worker = agent._antigravity_worker
    since = aw._chat_idle_since[CHAT]
    time.sleep(0.05)
    # The viewer came back: the gateway rebuilds the chat's agent, which re-attaches the live worker.
    from run_agent import AIAgent
    rebuilt = AIAgent(model="gemini-4-neon", provider="antigravity", api_mode="antigravity_acp",
                      api_key="no-key-required", base_url="acp://agy", quiet_mode=True, skip_context_files=True,
                      skip_memory=True, enabled_toolsets=[], session_id=CHAT)
    assert ensure_chat_worker(rebuilt, CHAT) is worker
    assert aw._chat_idle_since[CHAT] == since and worker.session.state == "idle"
    assert rebuilt.run_conversation("two")["completed"] is True and _spawns(log) == 1


def test_chat_close_and_delete_close_the_session(chat, tmp_path, monkeypatch):
    from tui_gateway import server
    agent, _log = chat()
    agent.run_conversation("one")
    client = agent._antigravity_worker.session.client
    monkeypatch.setattr(server, "_teardown_session", lambda session, end_reason: None)
    server._teardown_popped_session({"session_key": CHAT, "_sid": "sid"}, end_reason="ws_disconnect")
    assert client.is_alive()  # a dropped viewer is not a closed chat
    server._teardown_popped_session({"session_key": CHAT, "_sid": "sid"}, end_reason="tui_close")
    assert not client.is_alive() and aw.chat_ended_reason(CHAT) == "chat_closed"
    agent.run_conversation("again")
    assert close_chat_session(CHAT, "chat_deleted") is True and aw.chat_ended_reason(CHAT) == "chat_deleted"


def test_switching_to_another_provider_closes_the_session(chat):
    agent, _log = chat()
    agent.run_conversation("one")
    client = agent._antigravity_worker.session.client
    agent.switch_model(new_model="claude-sonnet-5", new_provider="anthropic", api_key="sk-ant-test",
                       base_url="https://api.anthropic.com", api_mode="anthropic_messages")
    assert not client.is_alive() and aw.chat_ended_reason(CHAT) == "provider_switch"
    assert agent._antigravity_worker is None


def test_gateway_stop_closes_every_chat_session(chat):
    agent, _log = chat()
    agent.run_conversation("one")
    client = agent._antigravity_worker.session.client
    assert aw.close_all_workers("shutdown") >= 1
    assert not client.is_alive() and aw.chat_ended_reason(CHAT) == "shutdown"


class _Session:
    def __init__(self):
        self.state = "idle"
        self.closed = None

    def close(self, reason):
        self.closed, self.state = reason, "terminal"


def _held_chat(key, settings, *, idle_since=None):
    from agent.transports.antigravity_acp_options import Requested
    worker = aw.AntigravityWorker(settings=settings, executable="agy", agent_version="1.5.21", cwd="/tmp",
                                  model=Requested(None), effort=Requested(None), first_prompt="",
                                  owner_session_key=key, chat_session_key=key, chat_cap=3)
    aw.register_chat(worker)
    aw.acquire_slot(worker)
    worker.session = _Session()
    if idle_since is not None:
        aw._chat_idle_since[key] = idle_since
    return worker


def test_chat_cap_evicts_the_longest_idle_and_skips_busy_sessions(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    settings = route.chat_settings({}).launch
    now = time.monotonic()
    busy = _held_chat("a", settings)
    aw.begin_chat_turn(busy)  # in a turn: never closed for the cap, however long ago it started
    older = _held_chat("b", settings, idle_since=now - 600)
    newer = _held_chat("c", settings, idle_since=now - 60)
    fourth = _held_chat("d", settings)
    assert older.session.closed == "cap_evicted" and aw.chat_ended_reason("b") == "cap_evicted"
    assert busy.session.closed is None and newer.session.closed is None
    assert aw.live_chat_count() == 3 and aw.chat_worker("d") is fourth
    assert aw.live_worker_count() == 0  # counted apart from the thread cap


def test_every_slot_busy_refuses_and_queues_nothing(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    settings = route.chat_settings({}).launch
    for key in "abc":
        aw.begin_chat_turn(_held_chat(key, settings))
    with pytest.raises(aw.AntigravityWorkerError, match=aw.CHAT_SLOTS_BUSY):
        _held_chat("d", settings)
    assert aw.live_chat_count() == 3


# -- 2.3 interrupt ---------------------------------------------------------------------------------------

def _interrupt_after_first_chunk(agent, log, text):
    out = {}
    thread = threading.Thread(target=lambda: out.setdefault("r", agent.run_conversation(text)), daemon=True)
    thread.start()
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline and not _prompts(log)[len(out.get("_seen", [])):]:
        time.sleep(0.02)
    time.sleep(0.2)
    agent.interrupt("stop")
    thread.join(timeout=15)
    return out["r"]


def test_an_honoured_interrupt_keeps_the_session(chat):
    agent, log = chat("slow_cancel")
    result = _interrupt_after_first_chunk(agent, log, "count")
    worker = agent._antigravity_worker
    assert result["interrupted"] is True and result["external_status"] == "interrupted"
    assert worker.session.state == "idle" and worker.session.client.is_alive()
    assert aw.chat_worker(CHAT) is worker
    again = agent.run_conversation("after-cancel please", conversation_history=result["messages"])
    assert again["completed"] is True and _spawns(log) == 1  # the same ACP session
    assert again["external_runtime"]["acp_session_id"] == result["external_runtime"]["acp_session_id"]


def test_an_ignored_interrupt_kills_and_the_next_turn_starts_afresh(chat):
    agent, log = chat("ignore_cancel")
    result = _interrupt_after_first_chunk(agent, log, "count")
    worker = agent._antigravity_worker
    assert result["interrupted"] is True and worker.session.forced_termination is True
    assert worker.session.state == "terminal" and aw.chat_worker(CHAT) is None
    # The next turn re-seeds a new session (agy ignores cancels in this mode, so only its start is checked).
    nxt = ensure_chat_worker(agent)
    assert nxt is not worker and nxt.session is None


# -- 2.4 resume or re-seed ------------------------------------------------------------------------------

class _Db:
    def __init__(self, model_config=None):
        self.rows = {CHAT: {"model_config": json.dumps(model_config or {})}}

    def get_session(self, session_id):
        return self.rows.get(session_id)

    def patch_session_model_config(self, session_id, patch):
        config = json.loads(self.rows[session_id]["model_config"])
        config.update(patch)
        self.rows[session_id]["model_config"] = json.dumps(config)

    def __getattr__(self, name):  # every other SessionDB write the agent makes is a no-op here
        return lambda *a, **k: None


_HISTORY = [
    {"role": "user", "content": "Compare the two laptops"},
    {"role": "assistant", "content": "Here is the comparison.", "tool_calls": [{
        "id": "c1", "type": "function", "function": {"name": "ui_render", "arguments": json.dumps({
            "name": "compare", "title": "Laptops", "fallback_text": "Laptop A is lighter; laptop B is faster."})}},
        {"id": "c2", "type": "function", "function": {"name": "terminal", "arguments": json.dumps({"command": "ls -la"})}}]},
    {"role": "tool", "tool_call_id": "c2", "content": "total 0\nfile-a\nfile-b"},
    {"role": "assistant", "content": "Laptop B suits you."},
]


def test_a_fresh_session_is_reseeded_from_the_transcript(chat):
    db = _Db()
    agent, log = chat(session_db=db)
    result = agent.run_conversation("which one again?", conversation_history=list(_HISTORY))
    assert result["completed"] is True
    prompt = _prompts(log)[0]
    assert prompt.startswith(f"{RESEED_HEADER}:\nUser: Compare the two laptops\nAssistant: Here is the comparison.")
    assert "Card: Laptop A is lighter; laptop B is faster." in prompt  # a card as its fallback_text
    assert 'Tool call terminal: {"command": "ls -la"}' in prompt and "Tool result: total 0 file-a file-b" in prompt
    assert prompt.endswith("\n\nwhich one again?")
    assert FRESH_SESSION_NOTE in agent._test_statuses
    assert json.loads(db.rows[CHAT]["model_config"])[ACP_SESSION_KEY] == "00000000-0000-4000-8000-000000000001"
    agent.run_conversation("and the price?", conversation_history=result["messages"])
    assert _prompts(log)[1] == "and the price?"  # only a fresh session is re-seeded


def test_a_new_chat_has_no_seed_and_no_note(chat):
    agent, log = chat()
    agent.run_conversation("hello")
    assert _prompts(log) == ["hello"] and FRESH_SESSION_NOTE not in agent._test_statuses


def test_reseed_text_is_bounded_and_keeps_the_newest():
    history = [{"role": "user" if i % 2 == 0 else "assistant", "content": f"message {i} " + "x" * 900}
               for i in range(200)]
    text = reseed_text(history)
    assert len(text) <= RESEED_LIMIT and text.startswith(RESEED_HEADER)
    assert "message 199 " in text and "message 0 " not in text
    huge = reseed_text([{"role": "user", "content": "y" * 100_000 + "END"}])
    assert len(huge) <= RESEED_LIMIT and huge.endswith("END")
    assert reseed_text([]) is None


def test_a_chat_on_agy_1_5_25_resumes_its_session_after_a_restart(chat):
    """1.5.25 is verified (live smoke 2026-12-07): its chat resumes the stored ACP session instead of a re-seed."""
    db = _Db({ACP_SESSION_KEY: "sess-before-restart"})
    agent, log = chat(session_db=db, version="1.5.25")
    result = agent.run_conversation("continue", conversation_history=list(_HISTORY))
    sent = [e["frame"] for e in read_log(log) if e.get("event") == "recv"]
    assert [f["params"]["sessionId"] for f in sent if f.get("method") == "session/resume"] == ["sess-before-restart"]
    assert "session/new" not in [f.get("method") for f in sent] and _prompts(log) == ["continue"]
    assert result["completed"] is True and FRESH_SESSION_NOTE not in agent._test_statuses


def test_resume_only_on_a_verified_version_and_replays_nothing(chat, monkeypatch):
    db = _Db({ACP_SESSION_KEY: "sess-before-restart"})
    agent, log = chat(session_db=db)
    result = agent.run_conversation("continue", conversation_history=list(_HISTORY))
    assert "session/resume" not in sent_methods(log)  # 1.5.21 is not verified: re-seeded instead
    assert _prompts(log)[0].startswith(RESEED_HEADER)
    aw.close_all_workers("test")
    from agent.transports import antigravity_acp_session
    monkeypatch.setattr(antigravity_acp_session, "VERIFIED_RESUME_VERSIONS", frozenset({"1.5.21"}))
    seen = len(read_log(log))
    agent2, log2 = chat(session_db=db)  # the same fake agy (and log) after a gateway restart
    db.rows[CHAT]["model_config"] = json.dumps({ACP_SESSION_KEY: "sess-before-restart"})
    statuses_before = list(agent2._test_statuses)
    result = agent2.run_conversation("continue", conversation_history=list(_HISTORY))
    frames = [e["frame"] for e in read_log(log2)[seen:] if e.get("event") == "recv"]
    resume = next(f for f in frames if f.get("method") == "session/resume")
    assert resume["params"]["sessionId"] == "sess-before-restart"
    assert "session/new" not in [f.get("method") for f in frames]
    assert [f["params"]["prompt"][0]["text"] for f in frames if f.get("method") == "session/prompt"] == ["continue"]
    assert "replayed" not in json.dumps(result["messages"]) and result["final_response"] == "ok"
    assert FRESH_SESSION_NOTE not in agent2._test_statuses[len(statuses_before):]
