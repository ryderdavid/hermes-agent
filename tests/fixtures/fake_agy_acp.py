"""Fake ``agy`` ACP stdio server for the Antigravity worker tests (run with ``python -I``).

Replays the handshake recorded from the installed agy 1.5.21 (``antigravity_acp/handshake_1_5_21.json``)
and scripts the failure and control modes the boundary tests need. It never talks to a network.

Usage (the tests wrap it in an executable ``agy`` shim)::

    fake_agy_acp.py [--fake-mode MODE] [--fake-log PATH] [--fake-version V] --version
    fake_agy_acp.py [--fake-mode MODE] [--fake-log PATH] acp [agy acp flags...]

Every frame received, the spawn argv, cwd and environment are appended to ``--fake-log`` as JSON
lines (``{"event": ...}``) so tests can assert on what the client really sent.

Modes:
  ok                 recorded handshake; a prompt streams a thought, two message chunks and a plan,
                     and a prompt containing ``use-tool`` adds a tool_call + tool_call_update; one containing
                     ``use-steps`` adds agy 1.5.21's ``update_steps`` plan call (rawInput.steps, repeated on its
                     terminal update) instead of the ``plan`` update; ends end_turn
  auth_required      session/new answers -32000 "Authentication required"
  bad_protocol       initialize answers protocolVersion 99
  hang_startup       initialize is never answered
  no_effort_option   session/new advertises no thought_level option
  reject_set_option  session/set_config_option answers an error
  echo_mismatch      session/set_config_option reports the old value as current
  permission         a prompt raises session/request_permission (all four option kinds) and reports
                     the selected optionId in its final message
  slow_cancel        a prompt runs until session/cancel, then ends with stopReason cancelled
  ignore_cancel      a prompt never ends; session/cancel is ignored
  crash_mid_turn     a prompt emits one chunk then the process exits 3
  spawn_grandchild   session/new spawns a long-sleeping grandchild in its own session (pid logged)
  steer              a second session/prompt during a turn is logged and ends both turns
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
import time
from pathlib import Path

FIXTURE = Path(__file__).resolve().parent / "antigravity_acp" / "handshake_1_5_21.json"
SESSION_ID = "00000000-0000-4000-8000-000000000001"
_lock = threading.Lock()


def _recorded() -> tuple[dict, dict]:
    frames = json.loads(FIXTURE.read_text(encoding="utf-8"))["frames"]
    replies = [f["frame"] for f in frames if f["dir"] == "agent->client" and "result" in f["frame"]]
    return replies[0]["result"], replies[1]["result"]


class Fake:
    def __init__(self, mode: str, log: str | None) -> None:
        self.mode = mode
        self.log_path = log
        self.init_result, self.new_result = _recorded()
        if mode == "no_effort_option":
            self.new_result["configOptions"] = [
                o for o in self.new_result["configOptions"] if o["category"] != "thought_level"]
        self.cancelled = threading.Event()
        self.permission_reply: dict = {}
        self.permission_event = threading.Event()
        self.steer_event = threading.Event()
        self.active_prompt: object | None = None

    # -- io ---------------------------------------------------------------------------------------
    def log(self, **event) -> None:
        if not self.log_path:
            return
        with _lock, open(self.log_path, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(event) + "\n")

    def send(self, obj: dict) -> None:
        with _lock:
            sys.stdout.write(json.dumps({"jsonrpc": "2.0", **obj}) + "\n")
            sys.stdout.flush()

    def reply(self, rid, result=None, error=None) -> None:
        self.send({"id": rid, "error": error} if error else {"id": rid, "result": result if result is not None else {}})

    def update(self, update: dict) -> None:
        self.send({"method": "session/update", "params": {"sessionId": SESSION_ID, "update": update}})

    # -- handlers ---------------------------------------------------------------------------------
    def on_initialize(self, rid, params) -> None:
        if self.mode == "hang_startup":
            return
        result = json.loads(json.dumps(self.init_result))
        if self.mode == "bad_protocol":
            result["protocolVersion"] = 99
        self.reply(rid, result)

    def on_session_new(self, rid, params) -> None:
        if self.mode == "auth_required":
            self.reply(rid, error={"code": -32000, "message": "Authentication required"})
            return
        if self.mode == "spawn_grandchild":
            child = subprocess.Popen([sys.executable, "-I", "-c", "import time; time.sleep(600)"],
                                     start_new_session=True, stdin=subprocess.DEVNULL,
                                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            self.log(event="grandchild", pid=child.pid)
        result = json.loads(json.dumps(self.new_result))
        result["sessionId"] = SESSION_ID
        self.reply(rid, result)

    def on_set_config_option(self, rid, params) -> None:
        if self.mode == "reject_set_option":
            self.reply(rid, error={"code": -32602, "message": f"Invalid value for {params.get('configId')}"})
            return
        for option in self.new_result["configOptions"]:
            if option["id"] == params.get("configId") and self.mode != "echo_mismatch":
                option["currentValue"] = params.get("value")
        self.reply(rid, {"configOptions": self.new_result["configOptions"]})

    def _text(self, params) -> str:
        return " ".join(b.get("text", "") for b in params.get("prompt") or [] if isinstance(b, dict))

    def on_prompt(self, rid, params) -> None:
        if self.active_prompt is not None:
            if self.mode == "steer":
                self.log(event="steer_prompt", text=self._text(params))
                self.steer_event.set()
                self.reply(rid, {"stopReason": "end_turn"})
            else:
                self.reply(rid, error={"code": -32603, "message": "turn already running"})
            return
        self.active_prompt = rid
        threading.Thread(target=self._run_turn, args=(rid, params), daemon=True).start()

    def _run_turn(self, rid, params) -> None:
        text = self._text(params)
        self.update({"sessionUpdate": "agent_thought_chunk", "content": {"type": "text", "text": "thinking"}})
        stop = getattr(self, f"_turn_{self.mode}", self._turn_ok)(text)
        self.active_prompt = None
        if stop:
            self.reply(rid, {"stopReason": stop})

    def _turn_ok(self, text: str) -> str:
        if "use-tool" in text:
            self.update({"sessionUpdate": "tool_call", "toolCallId": "call-1", "title": "List files",
                         "kind": "execute", "status": "pending", "rawInput": {"command": "ls"}})
            self.update({"sessionUpdate": "tool_call_update", "toolCallId": "call-1", "status": "completed",
                         "content": [{"type": "content", "content": {"type": "text", "text": "a.txt"}}]})
        if "use-steps" in text:
            steps = {"steps": [{"title": "Inspect repo", "status": "done"},
                               {"title": "Harden checks", "status": "in_progress"}]}
            self.update({"sessionUpdate": "tool_call", "toolCallId": "steps-1", "title": "update_steps",
                         "kind": "other", "status": "pending", "rawInput": steps})
            self.update({"sessionUpdate": "tool_call_update", "toolCallId": "steps-1", "status": "completed",
                         "rawInput": steps})
        else:
            self.update({"sessionUpdate": "plan", "entries": [
                {"content": "Answer", "priority": "medium", "status": "completed"}]})
        self.update({"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": "o"}})
        self.update({"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": "k"}})
        return "end_turn"

    def _turn_permission(self, text: str) -> str:
        self.send({"id": "perm-1", "method": "session/request_permission", "params": {
            "sessionId": SESSION_ID,
            "toolCall": {"toolCallId": "call-p", "title": "Create file notes.txt", "kind": "edit",
                         "status": "pending"},
            "options": [
                {"optionId": "opt-allow-always", "name": "Always allow", "kind": "allow_always"},
                {"optionId": "opt-allow-once", "name": "Allow", "kind": "allow_once"},
                {"optionId": "opt-reject-once", "name": "Reject", "kind": "reject_once"},
                {"optionId": "opt-reject-always", "name": "Always reject", "kind": "reject_always"},
            ]}})
        while not self.permission_event.wait(0.05):
            if self.cancelled.is_set():
                return "cancelled"
        outcome = self.permission_reply.get("outcome") or {}
        self.update({"sessionUpdate": "agent_message_chunk", "content": {
            "type": "text", "text": f"permission:{outcome.get('outcome')}:{outcome.get('optionId')}"}})
        return "end_turn"

    def _turn_slow_cancel(self, text: str) -> str:
        self.update({"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": "1\n"}})
        self.cancelled.wait(60)
        time.sleep(0.2)  # health: allow HX013 -- a slow cancel IS the scripted behaviour (turn ends late after session/cancel)
        return "cancelled"

    def _turn_ignore_cancel(self, text: str) -> str | None:
        self.update({"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": "1\n"}})
        threading.Event().wait(600)  # health: allow HX013 -- stand-in that ignores cancel; the client must kill this process
        return None

    def _turn_crash_mid_turn(self, text: str) -> str:
        self.update({"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": "partial"}})
        sys.stdout.flush()
        sys.stderr.write("fatal: worker crashed token=sk-test-planted-secret-0123456789\n")
        sys.stderr.flush()
        os._exit(3)

    def _turn_steer(self, text: str) -> str:
        self.update({"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": "working"}})
        self.steer_event.wait(30)
        self.update({"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": " steered"}})
        return "end_turn"

    def on_cancel(self, params) -> None:
        if self.mode != "ignore_cancel":
            self.cancelled.set()

    # -- loop -------------------------------------------------------------------------------------
    def serve(self) -> None:
        requests = {"initialize": self.on_initialize, "session/new": self.on_session_new,
                    "session/set_config_option": self.on_set_config_option, "session/prompt": self.on_prompt,
                    "session/close": lambda rid, p: self.reply(rid, {})}
        for line in sys.stdin:
            line = line.strip()
            if not line:
                continue
            msg = json.loads(line)
            self.log(event="recv", frame=msg)
            method = msg.get("method")
            if method is None:  # a reply to one of our agent->client requests
                self.permission_reply = msg.get("result") or {}
                self.permission_event.set()
            elif method == "session/cancel":
                self.on_cancel(msg.get("params") or {})
            elif method in requests:
                requests[method](msg.get("id"), msg.get("params") or {})
            elif "id" in msg:
                self.reply(msg["id"], error={"code": -32601, "message": f"Method not found: {method}"})


def main(argv: list[str]) -> int:
    mode, log, version, rest = "ok", None, "1.5.21", []
    it = iter(argv)
    for arg in it:
        if arg == "--fake-mode":
            mode = next(it)
        elif arg == "--fake-log":
            log = next(it)
        elif arg == "--fake-version":
            version = next(it)
        else:
            rest.append(arg)
    if "--version" in rest:
        print(version)
        return 0
    if not rest or rest[0] != "acp":
        sys.stderr.write("usage: agy acp [flags]\n")
        return 2
    fake = Fake(mode, log)
    fake.log(event="spawn", argv=rest, cwd=os.getcwd(), env=dict(os.environ), pid=os.getpid())
    fake.serve()
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
