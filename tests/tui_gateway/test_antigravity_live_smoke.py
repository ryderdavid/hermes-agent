"""Route A live smoke with the REAL ``agy`` on the Mac (openspec gemini-chat-routes task 2.5).

Never runs by default: it is marked ``live`` (deselected by ``addopts``) and also needs
``HERMES_AGY_LIVE_SMOKE=1`` and an ``agy`` on PATH (or ``HERMES_AGY_LIVE_PATH``). It uses the owner's Antigravity
subscription (not metered) and sends six short prompts through Hermes' own route-A code path:

1. the no-prompt model probe (picker refresh);
2. two turns in one ACP session (the second recalls a word from the first);
3. one harmless Hermes tool call over the MCP bridge (``skills_list``), approved once by a stand-in viewer;
4. an interrupt during a turn, then a turn on the same session;
5. a gateway restart, with resume allowed for this agy version: does ``session/resume`` restore the chat?

Every ACP frame is written to ``HERMES_AGY_SMOKE_OUT`` (a JSON-lines file; default: the test's tmp folder) for the
record (agy's own log of the chat session, which names the account, goes beside it as ``.agy-log``). Run: ``HERMES_AGY_LIVE_SMOKE=1 scripts/run_tests.sh -m live tests/tui_gateway/test_antigravity_live_smoke.py``.
"""

from __future__ import annotations

import json
import os
import shutil
import threading
import time
from pathlib import Path

import pytest

from agent import antigravity_route as route
from agent import antigravity_worker as aw
from agent.transports import antigravity_acp as acp
from agent.transports import antigravity_acp_session as acp_session
from tests.tui_gateway import test_ui_canvas as fixtures
from tests.waiting import wait_until

gw = fixtures.gw
KEY = "chat"  # the gw fixture's ui-1 session key
AGY = os.environ.get("HERMES_AGY_LIVE_PATH") or shutil.which("agy") or ""
WORD = "PELICAN"
DRY = bool(os.environ.get("HERMES_AGY_SMOKE_DRY"))  # a rehearsal against the fake agy (its replies are fixed)

pytestmark = [
    pytest.mark.live,
    pytest.mark.skipif(os.environ.get("HERMES_AGY_LIVE_SMOKE") != "1" or not AGY,
                       reason="live agy smoke: set HERMES_AGY_LIVE_SMOKE=1 with agy installed"),
]


@pytest.fixture(autouse=True)
def _clean():
    route.clear_cache()
    yield
    aw.close_all_workers("test_teardown")
    route.clear_cache()


@pytest.fixture
def frames(tmp_path, monkeypatch):
    """Every ACP frame both ways, and every ``agy acp`` spawn, recorded to a JSON-lines file."""
    out = Path(os.environ.get("HERMES_AGY_SMOKE_OUT") or tmp_path / "frames.jsonl")
    out.parent.mkdir(parents=True, exist_ok=True)
    lock = threading.Lock()
    log: list[dict] = []

    def note(event: str, frame) -> None:
        entry = {"t": round(time.time(), 3), "event": event, "frame": frame}
        with lock:
            log.append(entry)
            with out.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(entry) + "\n")

    real_init, real_send, real_dispatch = acp.AntigravityACPClient.__init__, acp.AntigravityACPClient._send, \
        acp.AntigravityACPClient._dispatch

    def init(self, argv, **kw):
        note("spawn", {"argv": argv})
        real_init(self, argv, **kw)

    def send(self, obj):
        note("send", obj)
        real_send(self, obj)

    def dispatch(self, msg):
        note("recv", msg)
        real_dispatch(self, msg)
    monkeypatch.setattr(acp.AntigravityACPClient, "__init__", init)
    monkeypatch.setattr(acp.AntigravityACPClient, "_send", send)
    monkeypatch.setattr(acp.AntigravityACPClient, "_dispatch", dispatch)
    return log


@pytest.fixture
def home(tmp_path, monkeypatch):
    import yaml
    ws = tmp_path / "ws"
    ws.mkdir()
    monkeypatch.chdir(ws)  # the chat's workspace: an empty folder, never the checkout
    # No title call: the network is open for this test, and only agy may make model calls in it.
    (Path(os.environ["HERMES_HOME"]) / "config.yaml").write_text(yaml.safe_dump({
        "auxiliary": {"title_generation": {"enabled": False}},
        "delegation": {"external_workers": {"antigravity": {
            "command": AGY, "startup_timeout_seconds": 90, "cancel_timeout_seconds": 20}}}}), encoding="utf-8")


def _chat_agent(gw):
    from run_agent import AIAgent
    agent = AIAgent(model="gemini-4-neon", provider="antigravity", api_key="no-key-required", base_url="acp://agy",
                    api_mode="antigravity_acp", quiet_mode=True, skip_context_files=True, skip_memory=True,
                    enabled_toolsets=["skills"], session_id=KEY, session_db=gw.db)
    deltas: list = []
    agent._fire_stream_delta = lambda text: deltas.append((time.monotonic(), text))
    agent._smoke_deltas = deltas
    gw.sessions["ui-1"]["agent"] = agent  # the live session's own agent: the bridge gives it the chat scope
    return agent


def _spawns(frames) -> int:
    return sum(1 for f in frames if f["event"] == "spawn")


def _updates(frames, kind: str) -> list[dict]:
    return [f["frame"]["params"]["update"] for f in frames if f["event"] == "recv"
            and f["frame"].get("method") == "session/update"
            and f["frame"]["params"]["update"].get("sessionUpdate") == kind]


def _report(name: str, value) -> None:
    print(f"\nSMOKE {name}: {json.dumps(value, default=str)[:4000]}")


def test_route_a_live_smoke(gw, home, frames, monkeypatch):
    from tools import approval

    # 1. The no-prompt probe: the picker's model list.
    status = route.route_status(refresh=True)
    _report("probe", {"available": status.available, "reason": status.reason, "version": status.version,
                      "models": status.models.to_json() if status.models else None})
    assert status.available, status.reason
    assert not any(f["frame"].get("method") == "session/prompt" for f in frames if f["event"] == "send")
    version = status.version

    # A stand-in viewer: approves the one harmless Hermes tool once, denies anything else agy asks for.
    asked: list = []

    def viewer(data):
        asked.append(data)
        choice = "once" if "skills_list" in json.dumps(data) else "deny"
        threading.Timer(0.05, approval.resolve_gateway_approval, (KEY, choice)).start()
    approval.register_gateway_notify(KEY, viewer)
    try:
        # 2. Two turns, one ACP session.
        agent = _chat_agent(gw)
        first = agent.run_conversation(f"Remember the code word {WORD}. Reply with just: OK")
        _report("turn1", {k: first.get(k) for k in ("completed", "final_response", "error", "external_runtime")})
        assert first["completed"] is True, first.get("error")
        _report("turn1_deltas", len(agent._smoke_deltas))
        session_id = first["external_runtime"]["acp_session_id"]
        second = agent.run_conversation("What code word did I give you? Reply with the word only.",
                                        conversation_history=first["messages"])
        _report("turn2", {k: second.get(k) for k in ("completed", "final_response", "error")})
        assert second["completed"] is True and (DRY or WORD in second["final_response"].upper())
        assert second["external_runtime"]["acp_session_id"] == session_id and _spawns(frames) == 2  # probe + chat

        # 3. One Hermes tool over the bridge.
        worker = agent._antigravity_worker
        third = agent.run_conversation(
            "Call the skills_list tool from the hermes MCP server once. Then reply with one line: the exact tool "
            "name as you see it, and how many skills it returned.", conversation_history=second["messages"])
        if os.environ.get("HERMES_AGY_SMOKE_OUT") and worker.session.log_path and Path(worker.session.log_path).exists():
            shutil.copy(worker.session.log_path, Path(os.environ["HERMES_AGY_SMOKE_OUT"]).with_suffix(".agy-log"))
        _report("turn3", {k: third.get(k) for k in ("completed", "final_response", "error")})
        _report("turn3_tool_calls", _updates(frames, "tool_call"))
        _report("approvals_asked", asked)
        assert third["completed"] is True

        # 4. Interrupt during a turn: the session is kept and the next turn reaches it.
        out: dict = {}
        seen = len(agent._smoke_deltas)
        prompts = lambda: sum(1 for f in frames if f["event"] == "send" and f["frame"].get("method") == "session/prompt")
        sent = prompts()
        thread = threading.Thread(target=lambda: out.setdefault("r", agent.run_conversation(
            "WAIT_CANCEL" if DRY else "Count from 1 to 300, one number per line, nothing else.",
            conversation_history=third["messages"])),
            daemon=True)
        thread.start()
        # Stop once the reply is streaming (the fake never streams WAIT_CANCEL: once its prompt is sent).
        wait_until(lambda: (prompts() > sent) if DRY else len(agent._smoke_deltas) > seen, timeout=90,
                   what="the counting turn to start streaming")
        started = time.monotonic()
        agent.interrupt("stop")
        thread.join(timeout=60)
        stopped = out["r"]
        _report("turn4", {"interrupted": stopped.get("interrupted"), "completed": stopped.get("completed"),
                          "seconds_to_stop": round(time.monotonic() - started, 2),
                          "state": worker.session.state if worker.session else None,
                          "alive": bool(worker.session and worker.session.client.is_alive()),
                          "forced": worker.session.forced_termination if worker.session else None})
        assert stopped["interrupted"] is True and worker.session.state == "idle" and worker.session.client.is_alive()
        fifth = agent.run_conversation("Reply with just: still here", conversation_history=third["messages"])
        _report("turn5", {k: fifth.get(k) for k in ("completed", "final_response", "error")} | {
            "same_session": fifth.get("external_runtime", {}).get("acp_session_id") == session_id,
            "spawns": _spawns(frames)})
        assert fifth["completed"] is True and fifth["external_runtime"]["acp_session_id"] == session_id

        # 5. Gateway restart (sessions closed as at shutdown), resume allowed for this version.
        aw.close_all_workers("shutdown")
        monkeypatch.setattr(acp_session, "VERIFIED_RESUME_VERSIONS", frozenset({version}))
        restarted = _chat_agent(gw)
        back = restarted.run_conversation("What code word did I give you at the start? Reply with the word only.")
        resumed = restarted._antigravity_worker.session.resumed
        resume_frames = [f for f in frames if "session/resume" in json.dumps(f["frame"])]
        _report("turn6", {k: back.get(k) for k in ("completed", "final_response", "error")} | {
            "resumed": resumed, "same_session": back.get("external_runtime", {}).get("acp_session_id") == session_id})
        _report("resume_frames", resume_frames)
        assert back["completed"] is True and resumed and (DRY or WORD in back["final_response"].upper())
    finally:
        approval.unregister_gateway_notify(KEY)
        _report("usage_updates", _updates(frames, "usage_update")[-3:])
        _report("errors", [f["frame"] for f in frames if f["event"] == "recv" and "error" in f["frame"]])
