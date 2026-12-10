"""The one Hermes MCP server an ``agy acp`` run worker gets (hermes-agent-dkt.32).

Design Decision 15 of ``beads-epic-runner``: the ACP worker gets one Hermes MCP server offering only
the run handoff, ``web_search`` and ``web_extract``. Those tools run in a Hermes process on the host,
outside the worker's seal, with the attempt's binding; the search backend's credentials and the board
stay there.

* :func:`serve` is that server: newline-delimited MCP (JSON-RPC 2.0) on stdio, exposing exactly
  :data:`TOOLS` and dispatching through ``model_tools.handle_function_call`` (so the run-worker
  allowlist and fixed denies still apply). Run: ``python -m agent.transports.antigravity_run_worker_mcp``.
* :class:`McpBridge` runs it. It listens on a Unix socket in a private folder; ``agy`` spawns the relay
  (``/usr/bin/nc -U <socket>``, the only thing inside the seal), and each connection gets a fresh
  server process whose stdin and stdout are that connection. The server is the bridge's child, not
  agy's, so the seal never has to open the Hermes home to it. With ``inline`` a connection is served
  on a thread of this process instead (the surfaces bridge, :mod:`agent.transports.surface_mcp_bridge`,
  whose tools need the gateway's live sessions).
"""

from __future__ import annotations

if __name__ == "__main__":
    try:
        import hermes_bootstrap
    except ModuleNotFoundError:
        pass

import contextlib
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
from typing import Any, Callable, Optional

from tools.run_worker_policy import RUN_HANDOFF_TOOL

SERVER_NAME = "hermes"
TOOLS = (RUN_HANDOFF_TOOL, "web_search", "web_extract")
PROTOCOL_VERSIONS = ("2025-06-18", "2025-03-26", "2024-11-05")
RELAY = "/usr/bin/nc"
#: How long a first launch under a new Hermes home may take to prepare its environment.
WARM_TIMEOUT_SECONDS = 300.0


# --------------------------------------------------------------------------- the server

def tool_schemas() -> list[dict]:
    """MCP tool entries for :data:`TOOLS` that are registered in this process."""
    from model_tools import get_tool_definitions
    defs = {d["function"]["name"]: d["function"] for d in get_tool_definitions(
        enabled_toolsets=["epic_run", "web"], quiet_mode=True, skip_tool_search_assembly=True) or []
        if isinstance(d, dict) and d.get("type") == "function"}
    return [{"name": name, "description": defs[name].get("description") or name,
             "inputSchema": defs[name].get("parameters") or {"type": "object", "properties": {}}}
            for name in TOOLS if name in defs]


def _call(name: str, args: Any) -> dict:
    if name not in TOOLS:
        return {"content": [{"type": "text", "text": f"Unknown tool {name!r}. This server offers only "
                             f"{', '.join(TOOLS)}."}], "isError": True}
    from model_tools import handle_function_call
    try:
        text = handle_function_call(name, args if isinstance(args, dict) else {})
    except Exception as exc:  # a tool's own failure is the call's result, not the server's
        return {"content": [{"type": "text", "text": json.dumps({"error": str(exc)})}], "isError": True}
    try:
        failed = bool(json.loads(text).get("error"))
    except (ValueError, AttributeError):
        failed = False
    return {"content": [{"type": "text", "text": text}], "isError": failed}


def handle(msg: dict) -> Optional[dict]:
    """The reply to one JSON-RPC message (``None`` for a notification)."""
    method, rid = msg.get("method"), msg.get("id")
    if rid is None:
        return None
    params = msg.get("params") or {}
    if method == "initialize":
        asked = params.get("protocolVersion")
        result = {"protocolVersion": asked if asked in PROTOCOL_VERSIONS else PROTOCOL_VERSIONS[0],
                  "capabilities": {"tools": {"listChanged": False}},
                  "serverInfo": {"name": SERVER_NAME, "version": "1"}}
    elif method == "ping":
        result = {}
    elif method == "tools/list":
        result = {"tools": tool_schemas()}
    elif method == "tools/call":
        result = _call(str(params.get("name") or ""), params.get("arguments"))
    else:
        return {"jsonrpc": "2.0", "id": rid, "error": {"code": -32601, "message": f"Method not found: {method}"}}
    return {"jsonrpc": "2.0", "id": rid, "result": result}


def serve(stdin=None, stdout=None) -> int:
    stdin, stdout = stdin or sys.stdin, stdout or sys.stdout
    os.environ.setdefault("HERMES_QUIET", "1")
    os.environ.setdefault("HERMES_REDACT_SECRETS", "true")
    for line in stdin:
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except ValueError:
            reply = {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "Parse error"}}
        else:
            reply = handle(msg) if isinstance(msg, dict) else None
        if reply is not None:
            stdout.write(json.dumps(reply) + "\n")
            stdout.flush()
    return 0


# --------------------------------------------------------------------------- the bridge

class McpBridge:
    """Serves :func:`serve` to agy's relay over a Unix socket; one server process per connection, or,
    with *inline*, ``inline(conn)`` on a thread of this process (it owns and closes the connection)."""

    def __init__(self, env: dict[str, str], *, log_path: Optional[str] = None,
                 argv: Optional[list[str]] = None,
                 inline: Optional[Callable[[socket.socket], None]] = None) -> None:
        self.env = dict(env)
        self.argv = argv or [sys.executable, "-m", "agent.transports.antigravity_run_worker_mcp"]
        self.log_path = log_path
        self.inline = inline
        # AF_UNIX paths are short (104 bytes on macOS): a private folder under /tmp.
        self.dir = tempfile.mkdtemp(prefix="hacp-", dir="/tmp")
        os.chmod(self.dir, 0o700)
        self.path = os.path.join(self.dir, "mcp.sock")
        self._sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self._sock.bind(self.path)
        self._sock.listen(4)
        self.servers: list[subprocess.Popen] = []
        self._closed = False
        self._thread = threading.Thread(target=self._accept, daemon=True, name="agy-acp-mcp-bridge")
        self._thread.start()

    def warm(self, timeout: float = WARM_TIMEOUT_SECONDS) -> Optional[str]:
        """Start the server once with no input, before agy connects; None when it came up cleanly,
        else why not. A Hermes home a process has not run under before gets its own dependency
        environment on first launch (about 16 s and 800 MB on 2026-12-03); agy 1.5.21 gave up on the
        session's MCP servers before that ("context deadline exceeded"; the exact wait is unverified), so a
        cold home lost the hermes server and the agent saw no tools (hermes-agent-0ee.10). Warm, the server
        answers in under a second."""
        log = open(self.log_path, "ab") if self.log_path else subprocess.DEVNULL
        cwd = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
        try:
            done = subprocess.run(self.argv, input=b"", stdout=subprocess.DEVNULL, stderr=log, env=self.env,
                                  cwd=cwd, timeout=timeout, check=False)
        except subprocess.TimeoutExpired:
            return f"the hermes MCP server did not come up within {int(timeout)}s"
        except OSError as exc:
            return f"the hermes MCP server did not start: {exc}"
        finally:
            if log is not subprocess.DEVNULL:
                log.close()
        return None if done.returncode == 0 else f"the hermes MCP server exited with {done.returncode} on start"

    def relay_server(self) -> dict:
        """The ``session/new`` MCP server entry: agy runs the relay, nothing else."""
        return {"name": SERVER_NAME, "command": RELAY, "args": ["-U", self.path], "env": []}

    def _accept(self) -> None:
        cwd = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
        while not self._closed:
            try:
                conn, _ = self._sock.accept()
            except OSError:
                return
            if self.inline is not None:
                threading.Thread(target=self.inline, args=(conn,), daemon=True, name="agy-acp-mcp-inline").start()
                continue
            log = open(self.log_path, "ab") if self.log_path else subprocess.DEVNULL
            try:
                self.servers.append(subprocess.Popen(
                    self.argv, stdin=conn.fileno(), stdout=conn.fileno(), stderr=log, env=self.env,
                    cwd=cwd, start_new_session=True))
            except OSError:
                pass
            finally:
                conn.close()
                if log is not subprocess.DEVNULL:
                    log.close()

    def close(self) -> None:
        self._closed = True
        with contextlib.suppress(OSError):
            self._sock.close()
        for proc in self.servers:
            if proc.poll() is None:
                with contextlib.suppress(Exception):
                    proc.terminate()
                    proc.wait(timeout=3)
            if proc.poll() is None:
                with contextlib.suppress(Exception):
                    proc.kill()
        shutil.rmtree(self.dir, ignore_errors=True)


if __name__ == "__main__":
    sys.exit(serve())
