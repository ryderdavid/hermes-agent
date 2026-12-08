"""Self-test of the fake ``agy acp`` server: each scripted mode emits its documented frames.

The fake replays the handshake recorded from the installed agy 1.5.21, so these tests also pin the
recorded shape the selection code depends on (configOptions with model + thought_level)."""

from __future__ import annotations

import json
import subprocess
import sys

import pytest

from tests.agent._antigravity_fixtures import FAKE, read_log

INIT = {"jsonrpc": "2.0", "id": 1, "method": "initialize",
        "params": {"protocolVersion": 1, "clientCapabilities": {}}}
NEW = {"jsonrpc": "2.0", "id": 2, "method": "session/new", "params": {"cwd": "/tmp", "mcpServers": []}}
PROMPT = {"jsonrpc": "2.0", "id": 3, "method": "session/prompt",
          "params": {"sessionId": "s", "prompt": [{"type": "text", "text": "hi use-tool"}]}}


def _run(tmp_path, mode, frames, timeout=10):
    log = tmp_path / "log.jsonl"
    proc = subprocess.run(
        [sys.executable, "-I", str(FAKE), "--fake-mode", mode, "--fake-log", str(log), "acp"],
        input="".join(json.dumps(f) + "\n" for f in frames), capture_output=True, text=True, timeout=timeout, check=False)
    return [json.loads(line) for line in proc.stdout.splitlines() if line.strip()], proc, log


def test_version_flag():
    out = subprocess.run([sys.executable, "-I", str(FAKE), "--version"], capture_output=True, text=True, timeout=10, check=False)
    assert out.stdout.strip() == "1.5.21"


def test_ok_replays_recorded_handshake(tmp_path):
    out, _, log = _run(tmp_path, "ok", [INIT, NEW])
    init, new = out[0]["result"], out[1]["result"]
    assert init["protocolVersion"] == 1 and init["agentInfo"]["version"] == "1.5.21"
    cats = {o["category"]: o for o in new["configOptions"]}
    assert {"model", "thought_level"} <= set(cats)
    assert {"value": "gemini-4-neon", "name": "Gemini 4 Neon"} in cats["model"]["options"]
    assert [o["value"] for o in cats["thought_level"]["options"]] == ["low", "medium", "high", "xhigh"]
    assert read_log(log)[0]["event"] == "spawn"


@pytest.mark.parametrize("mode,check", [
    ("auth_required", lambda out: out[1]["error"]["code"] == -32000),
    ("bad_protocol", lambda out: out[0]["result"]["protocolVersion"] == 99),
    ("hang_startup", lambda out: all(m.get("id") != 1 for m in out)),
    ("no_effort_option", lambda out: all(o["category"] != "thought_level" for o in out[1]["result"]["configOptions"])),
])
def test_startup_modes(tmp_path, mode, check):
    out, _, _ = _run(tmp_path, mode, [INIT, NEW])
    assert check(out)


def test_set_option_modes(tmp_path):
    set_frame = {"jsonrpc": "2.0", "id": 3, "method": "session/set_config_option",
                 "params": {"sessionId": "s", "configId": "thought_level", "value": "low"}}
    ok, _, _ = _run(tmp_path, "ok", [INIT, NEW, set_frame])
    assert {o["id"]: o["currentValue"] for o in ok[2]["result"]["configOptions"]}["thought_level"] == "low"
    rejected, _, _ = _run(tmp_path, "reject_set_option", [INIT, NEW, set_frame])
    assert "error" in rejected[2]
    echoed, _, _ = _run(tmp_path, "echo_mismatch", [INIT, NEW, set_frame])
    assert {o["id"]: o["currentValue"] for o in echoed[2]["result"]["configOptions"]}["thought_level"] == "high"


class _Live:
    """The fake kept open, so a turn's frames can be read until its reply."""

    def __init__(self, tmp_path, mode):
        self.log = tmp_path / f"{mode}.jsonl"
        self.proc = subprocess.Popen(
            [sys.executable, "-I", str(FAKE), "--fake-mode", mode, "--fake-log", str(self.log), "acp"],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)

    def send(self, frame):
        self.proc.stdin.write(json.dumps(frame) + "\n")
        self.proc.stdin.flush()

    def until(self, pred):
        seen = []
        for line in self.proc.stdout:
            msg = json.loads(line)
            seen.append(msg)
            if pred(msg):
                return seen
        raise AssertionError(f"stream ended before the expected frame: {seen}")

    def close(self):
        self.proc.kill()
        self.proc.wait(timeout=5)


@pytest.fixture
def live(tmp_path):
    made = []

    def start(mode):
        made.append(_Live(tmp_path, mode))
        made[-1].send(INIT)
        made[-1].send(NEW)
        made[-1].until(lambda m: m.get("id") == 2)
        return made[-1]
    yield start
    for one in made:
        one.close()


def _updates(frames):
    return [m["params"]["update"]["sessionUpdate"] for m in frames if m.get("method") == "session/update"]


def test_ok_prompt_streams_updates_and_ends(live):
    fake = live("ok")
    fake.send(PROMPT)
    frames = fake.until(lambda m: m.get("id") == 3)
    assert _updates(frames) == ["agent_thought_chunk", "tool_call", "tool_call_update", "plan",
                                "agent_message_chunk", "agent_message_chunk", "usage_update", "session_info_update"]
    assert frames[-1]["result"] == {"stopReason": "end_turn", "usage": {
        "inputTokens": 1200, "outputTokens": 40, "totalTokens": 1260, "thoughtTokens": 20, "cachedReadTokens": 800}}


def test_permission_mode_offers_all_kinds_and_reports_choice(live):
    fake = live("permission")
    fake.send(PROMPT)
    request = fake.until(lambda m: m.get("method") == "session/request_permission")[-1]
    kinds = {o["kind"]: o["optionId"] for o in request["params"]["options"]}
    assert set(kinds) == {"allow_once", "allow_always", "reject_once", "reject_always"}
    fake.send({"jsonrpc": "2.0", "id": request["id"],
               "result": {"outcome": {"outcome": "selected", "optionId": kinds["allow_once"]}}})
    frames = fake.until(lambda m: m.get("id") == 3)
    text = [m["params"]["update"]["content"]["text"] for m in frames
            if m.get("method") == "session/update" and "content" in m["params"]["update"]]
    assert text[-1] == "permission:selected:opt-allow-once"


@pytest.mark.parametrize("mode,stop", [("slow_cancel", "cancelled")])
def test_cancel_modes(live, mode, stop):
    fake = live(mode)
    fake.send(PROMPT)
    fake.until(lambda m: m.get("method") == "session/update" and
               m["params"]["update"]["sessionUpdate"] == "agent_message_chunk")
    fake.send({"jsonrpc": "2.0", "method": "session/cancel", "params": {"sessionId": "s"}})
    assert fake.until(lambda m: m.get("id") == 3)[-1]["result"]["stopReason"] == stop


def test_steer_mode_accepts_a_concurrent_prompt(live):
    fake = live("steer")
    fake.send(PROMPT)
    fake.until(lambda m: m.get("method") == "session/update" and
               m["params"]["update"]["sessionUpdate"] == "agent_message_chunk")
    fake.send({**PROMPT, "id": 4, "params": {"sessionId": "s", "prompt": [{"type": "text", "text": "steer"}]}})
    frames = fake.until(lambda m: m.get("id") == 3)
    assert any(m.get("id") == 4 for m in frames)
    assert any(e.get("event") == "steer_prompt" and e["text"] == "steer" for e in read_log(fake.log))


@pytest.mark.live_system_guard_bypass  # the grandchild is reparented out of the test subtree by design
def test_spawn_grandchild_mode_logs_the_pid(tmp_path):
    psutil = pytest.importorskip("psutil")
    _, _, log = _run(tmp_path, "spawn_grandchild", [INIT, NEW])
    pid = next(e["pid"] for e in read_log(log) if e.get("event") == "grandchild")
    proc = psutil.Process(pid)
    proc.kill()


def test_crash_mode_exits_nonzero_mid_turn(tmp_path):
    proc = subprocess.Popen([sys.executable, "-I", str(FAKE), "--fake-mode", "crash_mid_turn", "acp"],
                            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    for frame in (INIT, NEW, PROMPT):
        proc.stdin.write(json.dumps(frame) + "\n")
    proc.stdin.flush()
    assert proc.wait(timeout=10) == 3
    assert "planted-secret" in proc.stderr.read()
