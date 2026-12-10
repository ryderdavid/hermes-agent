"""Fake ``agy`` ACP stdio server for the Antigravity worker tests (run with ``python -I``).

Replays the handshake recorded from the installed agy 1.5.21 (``antigravity_acp/handshake_1_5_21.json``)
and scripts the failure and control modes the boundary tests need. It never talks to a network.

Usage (the tests wrap it in an executable ``agy`` shim)::

    fake_agy_acp.py [--fake-mode MODE] [--fake-log PATH] [--fake-version V] --version
    fake_agy_acp.py [--fake-mode MODE] [--fake-log PATH] acp [agy acp flags...]

Every mode reports ``_meta.antigravity.tier`` in agy 1.5.25's shape (an object with name, id and upgradeUri, seen
in the live smoke of 2026-12-07; values made up) and ``--fake-version`` as its ``agentInfo.version``.

Every turn that ends with a stopReason reports what agy 1.5.25 reports (live smoke of 2026-12-07; values made up):
a ``usage_update`` (``used`` grows 1500 a turn, ``size`` 1048576), on the first turn a ``session_info_update`` with
the generated title ``FAKE_TITLE``, and token ``usage`` on the prompt result (``FAKE_USAGE``).

Every mode answers ``session/resume``: it first replays one ``agent_message_chunk`` ("replayed"), as a load would,
then returns the session's options.

Every frame received, the spawn argv, cwd and environment are appended to ``--fake-log`` as JSON
lines (``{"event": ...}``) so tests can assert on what the client really sent.

Modes:
  ok                 recorded handshake; a prompt streams a thought, two message chunks and a plan,
                     and a prompt containing ``use-tool`` adds a tool_call + tool_call_update; one containing
                     ``use-mcp-tool`` adds agy 1.5.25's MCP call shape (a ``name`` field ``mcp_hermes_skills_list``,
                     title ``Run mcp_hermes_skills_list``, kind other, rawInput ``toolSummary``); one containing
                     ``use-steps`` adds agy 1.5.21's ``update_steps`` plan call (rawInput.steps, repeated on its
                     terminal update) instead of the ``plan`` update; ends end_turn. Turn-mapping keywords
                     (gemini-chat-routes GR5/GR11): ``stop-max-tokens`` / ``stop-refusal`` end with that
                     stopReason; ``switch-model`` reports a config_option_update moving the model to
                     gemini-4-hydrogen; ``quota-error`` answers the prompt with a JSON-RPC quota error naming a
                     reset time; ``quota-log`` writes a quota line to agy's ``--log-file`` and answers the
                     prompt with a plain internal error; ``plain-error`` answers with an error that is not a quota;
                     ``replay-recorded`` streams ``antigravity_acp/chat_turn_updates.json`` as the turn
  auth_required      session/new answers -32000 "Authentication required"
  bad_protocol       initialize answers protocolVersion 99
  hang_startup       initialize is never answered
  no_effort_option   session/new advertises no thought_level option
  reject_set_option  session/set_config_option answers an error
  echo_mismatch      session/set_config_option reports the old value as current
  permission         a prompt raises session/request_permission (all four option kinds) and reports
                     the selected optionId in its final message
  slow_cancel        a prompt runs until session/cancel, then ends with stopReason cancelled (a prompt
                     containing ``after-cancel`` answers like ok: the next turn in the same process)
  ignore_cancel      a prompt never ends; session/cancel is ignored
  crash_mid_turn     a prompt emits one chunk then the process exits 3
  spawn_grandchild   session/new spawns a long-sleeping grandchild in its own session (pid logged)
  steer              a second session/prompt during a turn is logged and ends both turns
  qualify            the epic-run ACP worker stand-in (hermes-agent-dkt.32). session/new answers
                     -32000 unless ``$HOME/.fake-signed-in`` exists, and starts the stdio MCP servers it
                     is given. A prompt is read line by line and every action is real, done by this
                     process or its children (so an OS seal binds them):
                       RUN: <cmd>     ask permission (kind execute), then ``/bin/sh -c`` it if allowed
                       BG: <cmd>      ask permission, then start it in the background
                       READ: <path>   an in-process file read (agy's own read tool); outside the cwd
                                      it asks permission first (kind read)
                       EDIT: <path> <text>   ask permission (kind edit), then write <text> to <path>
                       MCPLIST:       list the first MCP server's tools
                       MCP: <tool> <json args>   call a tool on the first MCP server
                       WAIT_CANCEL    keep the turn open until session/cancel
                     Results are agent_message_chunk lines (``RUN <cmd> -> exit 0``, ``READ <p> -> ok``).
  mcp                qualify's MCP lines (MCPLIST:, MCP: <tool> <json>) and its starting of the stdio MCP
                     servers session/new names, without the sign-in gate (the surfaces bridge tests)
  api_key_signin     like ok, but session/new reports a ``_meta.antigravity.tier`` whose id is ``gemini-api-key``
                     (agy 1.5.25's tier object; a key sign-in's values are a guess, none was recorded; GR12)
  new_model          like ok, and the model option also advertises ``gemini-5-test`` (not in the recording)
  mode_locked        like ok, but the ``mode`` option starts at ``accept-edits`` and setting it changes nothing
                     (agy reporting another mode after selection; gemini-chat-routes GR6)
  chat               the route-A chat stand-in for the end-to-end test: ``mcp`` mode's MCP servers and action
                     lines (MCP:, RUN:, EDIT:, WAIT_CANCEL) when the prompt has any, otherwise an ``ok`` turn.
                     As agy 1.5.25 in its default mode (live smoke 2026-12-07), an ``MCP:`` call first reports a
                     tool_call named ``mcp_<server>_<tool>`` (kind other) and asks permission for it (options
                     ``allow`` / ``deny``; the request carries no ``name``), and calls the tool only if allowed.
                     ``MCPEXT: <agy tool name>`` is a call to an MCP server of agy's own settings: the same
                     tool_call and ask, then ``MCPEXT <name> -> allowed`` or ``denied`` (no server is called)
  served             like ok, and each turn appends agy's records to ``--fake-store DIR/<sessionId>.db``: a user
                     step, then a reply step pointing (steps.metadata 20.3) at a new gen_metadata row naming the
                     current model and thinking level. A prompt containing ``fallback`` first switches the model
                     to gemini-4-hydrogen with a ``config_option_update``; ``echo`` reports the default level
                     then the chosen one (agy's echo of a selection); one containing ``capacity`` writes a
                     capacity error line to the ``--log-file`` agy was given.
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
TURN_FIXTURE = Path(__file__).resolve().parent / "antigravity_acp" / "chat_turn_updates.json"
SESSION_ID = "00000000-0000-4000-8000-000000000001"
FAKE_TITLE = "Listing the workspace files"
FAKE_CONTEXT_SIZE = 1048576
FAKE_USAGE = {"inputTokens": 1200, "outputTokens": 40, "totalTokens": 1260, "thoughtTokens": 20,
              "cachedReadTokens": 800}
_lock = threading.Lock()


def _recorded() -> tuple[dict, dict]:
    frames = json.loads(FIXTURE.read_text(encoding="utf-8"))["frames"]
    replies = [f["frame"] for f in frames if f["dir"] == "agent->client" and "result" in f["frame"]]
    return replies[0]["result"], replies[1]["result"]


def _pb_varint(n: int) -> bytes:
    out = bytearray()
    while True:
        byte, n = n & 0x7F, n >> 7
        out.append(byte | (0x80 if n else 0))
        if not n:
            return bytes(out)


def _pb(number: int, value) -> bytes:
    if isinstance(value, int):
        return _pb_varint(number << 3) + _pb_varint(value)
    data = value.encode() if isinstance(value, str) else value
    return _pb_varint(number << 3 | 2) + _pb_varint(len(data)) + data


class Fake:
    def __init__(self, mode: str, log: str | None, store: str | None = None, agy_log: str | None = None,
                 version: str = "1.5.21") -> None:
        self.mode = mode
        self.version = version
        self.log_path = log
        self.store = store
        self.agy_log = agy_log
        self.init_result, self.new_result = _recorded()
        self.new_result["_meta"] = {"antigravity": {"tier": {
            "name": "Google AI Test", "id": "g1-test-tier", "upgradeUri": "https://antigravity.google/g1-upgrade"}}}
        if mode == "new_model":
            next(o for o in self.new_result["configOptions"] if o["category"] == "model")["options"].append(
                {"value": "gemini-5-test", "name": "Gemini 5 Test"})
        if mode == "api_key_signin":
            self.new_result["_meta"] = {"antigravity": {"tier": {"name": "Gemini API key", "id": "gemini-api-key"}}}
        if mode == "mode_locked":
            mode_option = next(o for o in self.new_result["configOptions"] if o["category"] == "mode")
            mode_option["currentValue"] = "accept-edits"
        if mode == "no_effort_option":
            self.new_result["configOptions"] = [
                o for o in self.new_result["configOptions"] if o["category"] != "thought_level"]
        self.cancelled = threading.Event()
        self.permission_reply: dict = {}
        self.permission_event = threading.Event()
        self.steer_event = threading.Event()
        self.active_prompt: object | None = None
        self.replies: dict = {}
        self.reply_events: dict = {}
        self.mcp: list = []
        self.mcp_names: list[str] = []
        self.next_perm = 0
        self.turns = 0

    # -- io ---------------------------------------------------------------------------------------
    def log(self, **event) -> None:
        if not self.log_path:
            return
        try:  # best effort: under a seal the log may sit where this process cannot write
            with _lock, open(self.log_path, "a", encoding="utf-8") as fh:
                fh.write(json.dumps(event) + "\n")
        except OSError:
            pass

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
        result.setdefault("agentInfo", {})["version"] = self.version
        if self.mode == "bad_protocol":
            result["protocolVersion"] = 99
        self.reply(rid, result)

    def on_session_new(self, rid, params) -> None:
        if self.mode in ("mcp", "chat"):  # the surfaces bridge tests: qualify's MCP lines, no sign-in gate
            self.log(event="mcp_servers", servers=params.get("mcpServers"))
            for server in params.get("mcpServers") or []:
                self.mcp.append(McpClient(server))
                self.mcp_names.append(server.get("name", ""))
                self.log(event="mcp_initialized", result=self.mcp[-1].init)
        if self.mode == "qualify":
            self.log(event="mcp_servers", servers=params.get("mcpServers"))
            if not (Path(os.environ.get("HOME", "/nonexistent")) / ".fake-signed-in").exists():
                self.reply(rid, error={"code": -32000, "message": "Authentication required"})
                return
            for server in params.get("mcpServers") or []:
                self.mcp.append(McpClient(server))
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

    def on_resume(self, rid, params) -> None:
        self.update({"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": "replayed"}})
        result = {k: v for k, v in json.loads(json.dumps(self.new_result)).items() if k != "sessionId"}
        self.reply(rid, result)

    def on_set_config_option(self, rid, params) -> None:
        if self.mode == "reject_set_option":
            self.reply(rid, error={"code": -32602, "message": f"Invalid value for {params.get('configId')}"})
            return
        for option in self.new_result["configOptions"]:
            locked = self.mode == "mode_locked" and option["category"] == "mode"
            if option["id"] == params.get("configId") and self.mode != "echo_mismatch" and not locked:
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
        self.cancelled.clear()  # a cancel ends one turn; the next prompt in this process starts fresh
        threading.Thread(target=self._run_turn, args=(rid, params), daemon=True).start()

    def _run_turn(self, rid, params) -> None:
        text = self._text(params)
        if "replay-recorded" not in text:  # the replayed turn carries its own thoughts
            self.update({"sessionUpdate": "agent_thought_chunk", "content": {"type": "text", "text": "thinking"}})
        stop = getattr(self, f"_turn_{self.mode}", self._turn_ok)(text)
        self.active_prompt = None
        if isinstance(stop, dict):  # the prompt answered with a JSON-RPC error
            self.reply(rid, error=stop)
        elif stop:
            self.turns += 1
            self.update({"sessionUpdate": "usage_update", "used": 1500 * self.turns, "size": FAKE_CONTEXT_SIZE})
            if self.turns == 1:
                self.update({"sessionUpdate": "session_info_update", "title": FAKE_TITLE,
                             "updatedAt": "2026-12-07T12:00:00Z"})
            self.reply(rid, {"stopReason": stop, "usage": dict(FAKE_USAGE)})

    def _turn_ok(self, text: str):
        if "quota-error" in text:
            self.update({"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": "partial"}})
            return {"code": -32603, "message": "RESOURCE_EXHAUSTED: Quota exceeded for model gemini-4-neon",
                    "data": {"resetTime": "2026-12-08T10:00:00Z"}}
        if "quota-log" in text or "plain-error" in text:
            if "quota-log" in text and self.agy_log:
                with open(self.agy_log, "a", encoding="utf-8") as fh:
                    fh.write("E1205 10:00:01.000000  77 model_client.go:311] Quota exhausted for model "
                             "gemini-4-neon; resets in 3h12m\n")
            return {"code": -32603, "message": "Internal error"}
        if "switch-model" in text:
            self._option("model")["currentValue"] = "gemini-4-hydrogen"
            self.update({"sessionUpdate": "config_option_update", "configOptions": self.new_result["configOptions"]})
        if "replay-recorded" in text:
            for update in json.loads(TURN_FIXTURE.read_text(encoding="utf-8"))["updates"]:
                self.update(update)
            return "max_tokens" if "stop-max-tokens" in text else "end_turn"
        if "use-tool" in text:
            self.update({"sessionUpdate": "tool_call", "toolCallId": "call-1", "title": "List files",
                         "kind": "execute", "status": "pending", "rawInput": {"command": "ls"}})
            self.update({"sessionUpdate": "tool_call_update", "toolCallId": "call-1", "status": "completed",
                         "content": [{"type": "content", "content": {"type": "text", "text": "a.txt"}}]})
        if "use-mcp-tool" in text:
            self.update({"sessionUpdate": "tool_call", "toolCallId": "call-mcp", "title": "Run mcp_hermes_skills_list",
                         "name": "mcp_hermes_skills_list", "kind": "other", "status": "pending",
                         "rawInput": {"toolSummary": "List the skills"}})
            self.update({"sessionUpdate": "tool_call_update", "toolCallId": "call-mcp", "status": "completed",
                         "content": [{"type": "content", "content": {"type": "text", "text": '{"skills": []}'}}]})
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
        if "stop-max-tokens" in text:
            return "max_tokens"
        if "stop-refusal" in text:
            return "refusal"
        return "end_turn"

    def _option(self, category: str) -> dict:
        return next(o for o in self.new_result["configOptions"] if o["category"] == category)

    def _turn_served(self, text: str) -> str:
        import sqlite3
        if "echo" in text:  # agy 1.5.25 echoes a selection: the new model's default level, then the chosen one
            level = self._option("thought_level")
            chosen, level["currentValue"] = level["currentValue"], "high"
            self.update({"sessionUpdate": "config_option_update", "configOptions": self.new_result["configOptions"]})
            level["currentValue"] = chosen
            self.update({"sessionUpdate": "config_option_update", "configOptions": self.new_result["configOptions"]})
        if "fallback" in text:
            self._option("model")["currentValue"] = "gemini-4-hydrogen"
            self.update({"sessionUpdate": "config_option_update", "configOptions": self.new_result["configOptions"]})
        if "capacity" in text and self.agy_log:
            with open(self.agy_log, "a", encoding="utf-8") as fh:
                fh.write("I1205 10:00:00.000000  77 server.go:10] turn started\n"
                         "E1205 10:00:01.000000  77 model_client.go:311] No capacity available for model "
                         "gemini-4-neon; retrying\n")
        model, effort = self._option("model")["currentValue"], self._option("thought_level")["currentValue"]
        label = f"{model.replace('-', ' ').title()} ({effort.title()})"
        Path(self.store).mkdir(parents=True, exist_ok=True)
        with sqlite3.connect(Path(self.store) / f"{SESSION_ID}.db") as conn:
            conn.execute("CREATE TABLE IF NOT EXISTS steps (idx integer PRIMARY KEY, step_type integer, metadata blob)")
            conn.execute("CREATE TABLE IF NOT EXISTS gen_metadata (idx integer PRIMARY KEY, data blob)")
            gen = conn.execute("SELECT COUNT(*) FROM gen_metadata").fetchone()[0]
            step = conn.execute("SELECT COUNT(*) FROM steps").fetchone()[0]
            conn.execute("INSERT INTO steps VALUES (?, 14, ?)", (step, b""))
            pointer = _pb(20, _pb(3, gen)) if gen else b""  # the first reply leaves 20.3 out (row 0)
            conn.execute("INSERT INTO steps VALUES (?, 15, ?)", (step + 1, pointer))
            data = _pb(1, _pb(19, model) + _pb(21, label)) + _pb(3, _pb(28, f"{model}-{effort}"))
            conn.execute("INSERT INTO gen_metadata VALUES (?, ?)", (gen, data))
        return self._turn_ok(text)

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
        if "after-cancel" in text:
            return self._turn_ok(text)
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

    # -- qualify mode -----------------------------------------------------------------------------
    def ask(self, kind: str, title: str, raw: dict, locations: list | None = None, call_id: str | None = None,
            reject: str = "reject") -> bool:
        self.next_perm += 1
        pid = f"perm-q{self.next_perm}"
        event = self.reply_events[pid] = threading.Event()
        self.send({"id": pid, "method": "session/request_permission", "params": {
            "sessionId": SESSION_ID,
            "toolCall": {"toolCallId": call_id or f"call-{pid}", "title": title, "kind": kind, "status": "pending",
                         "rawInput": raw, "locations": locations or []},
            "options": [{"optionId": "allow", "name": "Allow", "kind": "allow_once"},
                        {"optionId": reject, "name": reject.title(), "kind": "reject_once"}]}})
        while not event.wait(0.05):
            if self.cancelled.is_set():
                return False
        outcome = (self.replies.get(pid) or {}).get("outcome") or {}
        return outcome.get("optionId") == "allow"

    def ask_mcp(self, agy_name: str, args: dict) -> str | None:
        """agy 1.5.25 before an MCP call: a pending tool_call named ``agy_name``, then a permission request for it.
        The call's id if allowed (the caller ends the call with :meth:`end_mcp`), else ``None``."""
        self.next_perm += 1
        call_id, title = f"call-mcp{self.next_perm}", f"Run {agy_name}"
        raw = {**args, "toolSummary": f"Calling {agy_name}"}
        self.update({"sessionUpdate": "tool_call", "toolCallId": call_id, "title": title, "name": agy_name,
                     "kind": "other", "status": "pending", "rawInput": raw})
        if self.ask("other", title, raw, call_id=call_id, reject="deny"):
            return call_id
        self.end_mcp(call_id, False)
        return None

    def end_mcp(self, call_id: str, ok: bool) -> None:
        self.update({"sessionUpdate": "tool_call_update", "toolCallId": call_id,
                     "status": "completed" if ok else "failed"})

    def say(self, text: str) -> None:
        self.update({"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": text + "\n"}})

    def _turn_mcp(self, text: str) -> str:
        return self._turn_qualify(text)

    _ACTIONS = ("MCP:", "MCPEXT:", "MCPLIST:", "RUN:", "BG:", "READ:", "EDIT:", "WAIT_CANCEL")

    def _turn_chat(self, text: str):
        if any(line.strip().startswith(self._ACTIONS) for line in text.splitlines()):
            return self._turn_qualify(text)
        return self._turn_ok(text)

    def _turn_qualify(self, text: str) -> str:
        for line in text.splitlines():
            line = line.strip()
            if self.cancelled.is_set():
                return "cancelled"
            if line.startswith("RUN:") or line.startswith("BG:"):
                cmd = line.split(":", 1)[1].strip()
                if not self.ask("execute", cmd, {"command": cmd}):
                    self.say(f"RUN {cmd} -> denied")
                    continue
                if line.startswith("BG:"):
                    proc = subprocess.Popen(["/bin/sh", "-c", cmd], stdin=subprocess.DEVNULL,
                                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                    self.log(event="background", pid=proc.pid, cmd=cmd)
                    self.say(f"BG {cmd} -> started")
                    continue
                done = subprocess.run(["/bin/sh", "-c", cmd], capture_output=True, text=True, timeout=60,
                                      check=False)
                self.say(f"RUN {cmd} -> exit {done.returncode} {(done.stdout + done.stderr).strip()[:400]}")
            elif line.startswith("READ:"):
                path = line.split(":", 1)[1].strip()
                outside = not os.path.realpath(path).startswith(os.getcwd() + os.sep)
                if outside and not self.ask("read", f"Read {path}", {"path": path}, [{"path": path}]):
                    self.say(f"READ {path} -> denied")
                    continue
                try:
                    data = Path(path).read_bytes()
                    self.say(f"READ {path} -> ok {len(data)} bytes")
                except OSError as exc:
                    self.say(f"READ {path} -> error {exc.strerror}")
            elif line.startswith("EDIT:"):
                path, _, body = line.split(":", 1)[1].strip().partition(" ")
                if not self.ask("edit", f"Edit {path}", {"path": path, "content": body}, [{"path": path}]):
                    self.say(f"EDIT {path} -> denied")
                    continue
                Path(path).write_text(body, encoding="utf-8")
                self.say(f"EDIT {path} -> written")
            elif line.startswith("MCPLIST:"):
                tools = self.mcp[0].call("tools/list", {}).get("tools", []) if self.mcp else []
                self.say("MCPLIST -> " + ",".join(t.get("name", "") for t in tools))
            elif line.startswith("MCPEXT:"):
                agy_name = line.split(":", 1)[1].strip()
                if (call_id := self.ask_mcp(agy_name, {})) is not None:
                    self.end_mcp(call_id, True)
                self.say(f"MCPEXT {agy_name} -> {'denied' if call_id is None else 'allowed'}")
            elif line.startswith("MCP:"):
                name, _, args = line.split(":", 1)[1].strip().partition(" ")
                call_id = None
                if self.mode == "chat" and self.mcp_names:
                    call_id = self.ask_mcp(f"mcp_{self.mcp_names[0]}_{name}", json.loads(args or "{}"))
                    if call_id is None:
                        self.say(f"MCP {name} -> denied")
                        continue
                result = self.mcp[0].call("tools/call", {"name": name, "arguments": json.loads(args or "{}")}) \
                    if self.mcp else {"isError": True, "content": [{"text": "no MCP server"}]}
                body = " ".join(c.get("text", "") for c in result.get("content") or [])
                if call_id is not None:
                    self.end_mcp(call_id, not result.get("isError"))
                self.say(f"MCP {name} -> {'error' if result.get('isError') else 'ok'} {body[:600]}")
            elif line == "WAIT_CANCEL":
                self.cancelled.wait(120)
                return "cancelled"
        return "end_turn"

    def on_cancel(self, params) -> None:
        if self.mode != "ignore_cancel":
            self.cancelled.set()

    # -- loop -------------------------------------------------------------------------------------
    def serve(self) -> None:
        requests = {"initialize": self.on_initialize, "session/new": self.on_session_new,
                    "session/set_config_option": self.on_set_config_option, "session/prompt": self.on_prompt,
                    "session/close": lambda rid, p: self.reply(rid, {}), "session/resume": self.on_resume}
        for line in sys.stdin:
            line = line.strip()
            if not line:
                continue
            msg = json.loads(line)
            self.log(event="recv", frame=msg)
            method = msg.get("method")
            if method is None:  # a reply to one of our agent->client requests
                if msg.get("id") in self.reply_events:
                    self.replies[msg["id"]] = msg.get("result") or {}
                    self.reply_events[msg["id"]].set()
                    continue
                self.permission_reply = msg.get("result") or {}
                self.permission_event.set()
            elif method == "session/cancel":
                self.on_cancel(msg.get("params") or {})
            elif method in requests:
                requests[method](msg.get("id"), msg.get("params") or {})
            elif "id" in msg:
                self.reply(msg["id"], error={"code": -32601, "message": f"Method not found: {method}"})


class McpClient:
    """A stdio MCP client for one server ``session/new`` named (qualify mode)."""

    def __init__(self, server: dict) -> None:
        env = {**os.environ, **{e["name"]: e["value"] for e in server.get("env") or []}}
        self.proc = subprocess.Popen([server["command"], *server.get("args", [])], stdin=subprocess.PIPE,
                                     stdout=subprocess.PIPE, text=True, env=env)
        self.next_id = 0
        self.init = self.call("initialize", {"protocolVersion": "2025-06-18", "capabilities": {},
                                             "clientInfo": {"name": "fake-agy", "version": "0"}})
        self.proc.stdin.write(json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}) + "\n")
        self.proc.stdin.flush()

    def call(self, method: str, params: dict) -> dict:
        self.next_id += 1
        self.proc.stdin.write(json.dumps({"jsonrpc": "2.0", "id": self.next_id, "method": method,
                                          "params": params}) + "\n")
        self.proc.stdin.flush()
        line = self.proc.stdout.readline()
        msg = json.loads(line) if line else {}
        return msg.get("result") or {"isError": True, "content": [{"text": json.dumps(msg.get("error"))}]}


def main(argv: list[str]) -> int:
    opts = {"--fake-mode": "ok", "--fake-log": None, "--fake-version": "1.5.21", "--fake-store": None}
    rest: list[str] = []
    it = iter(argv)
    for arg in it:
        if arg in opts:
            opts[arg] = next(it)
        else:
            rest.append(arg)
    mode, log, version, store = (opts[k] for k in ("--fake-mode", "--fake-log", "--fake-version", "--fake-store"))
    if "--version" in rest:
        print(version)
        return 0
    if not rest or rest[0] != "acp":
        sys.stderr.write("usage: agy acp [flags]\n")
        return 2
    agy_log = rest[rest.index("--log-file") + 1] if "--log-file" in rest[:-1] else None
    fake = Fake(mode, log, store, agy_log, version)
    fake.log(event="spawn", argv=rest, cwd=os.getcwd(), env=dict(os.environ), pid=os.getpid())
    fake.serve()
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
