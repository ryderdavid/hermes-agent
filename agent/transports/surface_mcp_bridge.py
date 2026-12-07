"""Hermes surface tools for ACP agents, over a local MCP server (openspec surface-mcp-bridge, MB1-MB7).

agy runs its own loop and never sees Hermes' system prompt or tools; the one way in is an MCP server named
in ``session/new``. This module offers ``ui_render``, ``ui_ask`` and ``canvas_edit`` that way:

* **Relay** (MB1). :class:`SurfaceBridge` reuses :class:`~agent.transports.antigravity_run_worker_mcp.McpBridge`
  (private Unix socket, ``nc`` relay), served inline: the tools need this process's live sessions, so a
  connection is answered on a thread here, not by a server process.
* **Same code path** (MB2). Each tool is the native handler (``tools/ui_render_tool.py`` and siblings) run
  in the bound session's context; schemas are the native ones, so they cannot drift. A refusal is the
  native error text, returned as the MCP tool result.
* **Binding** (MB3). The relay's first line is a per-bridge secret from its environment (never in a prompt
  or a tool schema); a connection without it is refused. A chat bridge reads and writes only its session's
  surfaces (genUI D17 lookups in the native path); a worker bridge only its visual grant's targets.
* **Guidance** (MB4) is the native prompt section for the offered tools, sent as the MCP instructions,
  with the payload form from the provider table.
* **Snapshot at once** (MB5): the native path stores the surface and sends ``ui.surface.snapshot`` before
  the call returns. Nothing streams: ACP has no argument deltas.
* **Actions** (MB6): a chat bridge's cards are the session's own, so a tap is the usual hidden turn to the
  session's agent, which is this ACP session. ``ui_ask`` waits at most :data:`MAX_ASK_SECONDS`, under
  agy's MCP call timeout.
* **Guardrail** (MB7): an agent on a local model gets no bridge, and a call from one is refused
  (``local_model``), as native calls are.
* **Every ACP agent** (MB8): each ACP transport asks :func:`bridge_for` for the session it starts (the
  Antigravity runtime, ``agent/antigravity_runtime.py``, and the generic ACP client every external-process
  provider uses, ``agent/acp_client.py``). The answer reads only the viewer's surface capability and the
  model's locality, never the agent's name, so a newly added ACP agent gets the tools without a code change.
"""

from __future__ import annotations

import contextlib
import contextvars
import copy
import hmac
import itertools
import json
import logging
import secrets
import threading
from dataclasses import dataclass
from typing import Any, Callable, Optional

logger = logging.getLogger(__name__)

SERVER_NAME = "hermes_surfaces"
BINDING_ENV = "HERMES_SURFACE_BINDING"
# The relay agy runs: the binding line first, then agy's stdin, into the bridge's socket ($1).
RELAY_SCRIPT = '{ printf "%s\\n" "$HERMES_SURFACE_BINDING"; /bin/cat; } | /usr/bin/nc -U "$1"'
# agy's MCP tool-call timeout. A guess: agy derives from the Gemini CLI, whose default is 10 minutes.
AGY_MCP_CALL_TIMEOUT_SECONDS = 600.0
MAX_ASK_SECONDS = AGY_MCP_CALL_TIMEOUT_SECONDS - 60.0
CHAT_TOOLS = ("ui_render", "ui_ask", "canvas_edit")
UNBOUND_CODE = -32001
UNBOUND_MESSAGE = "Refused: this connection carries no valid Hermes session binding."


def _native_handler(name: str) -> Callable[..., str]:
    if name == "ui_render":
        from tools.ui_render_tool import ui_render_tool
        return ui_render_tool
    if name == "ui_ask":
        from tools.ui_ask_tool import ui_ask_tool
        return lambda args, **_: ui_ask_tool(args)
    from tools.canvas_edit_tool import canvas_edit_tool
    return canvas_edit_tool


def native_schema(name: str) -> dict:
    from tools.canvas_edit_tool import CANVAS_EDIT_SCHEMA
    from tools.ui_ask_tool import UI_ASK_SCHEMA
    from tools.ui_render_tool import UI_RENDER_SCHEMA
    return {"ui_render": UI_RENDER_SCHEMA, "ui_ask": UI_ASK_SCHEMA, "canvas_edit": CANVAS_EDIT_SCHEMA}[name]


def tool_schemas(names: tuple[str, ...]) -> list[dict]:
    """MCP tool entries for *names*, generated from the native schemas (the input schema unchanged)."""
    out = []
    for name in names:
        native = native_schema(name)
        description = native["description"]
        if name == "ui_ask":
            description += f"\nHere a form waits at most {int(MAX_ASK_SECONDS)} seconds."
        out.append({"name": name, "description": description, "inputSchema": copy.deepcopy(native["parameters"])})
    return out


@dataclass(frozen=True)
class Scope:
    """Who a bridge acts for: ``chat`` (a live UI session whose own agent is the ACP agent) or ``worker``
    (a background thread holding a visual grant: its card and canvas in the originating chat)."""

    kind: str
    agent: Any
    tools: tuple[str, ...]
    sid: str = ""
    session: Any = None
    subagent_id: str = ""
    targets: Any = None


def instructions(scope: Scope, payload_form: str) -> str:
    """The MCP instructions: where the tools draw, the scope's limits, then the native guidance for the
    offered tools in the provider's payload form."""
    from ui_surfaces.guidance import prompt_section
    head = ["These Hermes tools draw in the user's Hermes app, beside this conversation. A card appears when "
            "the call finishes."]
    if scope.kind == "worker":
        targets = [f"the card named {scope.targets.card}"] if scope.targets.card else []
        targets += [f"the canvas named {scope.targets.canvas}"] if scope.targets.canvas else []
        head.append(f"You are a background thread: publish only to {' and '.join(targets)} in the chat that "
                    "started you. Pass base_revision, the revision your last call returned; leave it out only "
                    "to create the card. Report everything else in text.")
    if "ui_ask" in scope.tools:
        head.append(f"A ui_ask form waits at most {int(MAX_ASK_SECONDS)} seconds.")
    return " ".join(head) + "\n\n" + prompt_section(scope.tools, payload_form=payload_form)


def _result(text: str) -> dict:
    try:
        failed = bool(json.loads(text).get("error"))
    except (ValueError, AttributeError):
        failed = False
    return {"content": [{"type": "text", "text": text}], "isError": failed}


class SurfaceBridge:
    """One bridge instance, bound to one :class:`Scope` by a secret only its relay carries."""

    def __init__(self, scope: Scope, *, payload_form: Optional[str] = None) -> None:
        from agent.transports.antigravity_run_worker_mcp import McpBridge
        from ui_surfaces import payload_form as forms
        self.scope = scope
        self.payload_form = payload_form or forms.for_provider(getattr(scope.agent, "provider", None))
        self._secret = secrets.token_urlsafe(32)
        self._calls: dict[int, dict[Any, int]] = {}  # connection -> request id -> its call's thread ident
        self._calls_lock = threading.Lock()
        self._relay = McpBridge({}, inline=self._serve)
        self.path = self._relay.path

    # -- wiring ---------------------------------------------------------------------------------
    def relay_server(self) -> dict:
        """The ``session/new`` MCP server entry: the relay, with the binding in its environment."""
        return {"name": SERVER_NAME, "command": "/bin/sh", "args": ["-c", RELAY_SCRIPT, "hermes-surfaces", self.path],
                "env": [{"name": BINDING_ENV, "value": self._secret}]}

    def close(self) -> None:
        self._interrupt()
        self._relay.close()

    # -- MCP ------------------------------------------------------------------------------------
    def handle(self, msg: dict) -> Optional[dict]:
        """The reply to one message other than ``tools/call`` (``None`` for a notification)."""
        from agent.transports.antigravity_run_worker_mcp import PROTOCOL_VERSIONS
        method, rid = msg.get("method"), msg.get("id")
        if rid is None:
            return None
        params = msg.get("params") or {}
        if method == "initialize":
            asked = params.get("protocolVersion")
            result = {"protocolVersion": asked if asked in PROTOCOL_VERSIONS else PROTOCOL_VERSIONS[0],
                      "capabilities": {"tools": {"listChanged": False}},
                      "serverInfo": {"name": SERVER_NAME, "version": "1"},
                      "instructions": instructions(self.scope, self.payload_form)}
        elif method == "ping":
            result = {}
        elif method == "tools/list":
            result = {"tools": tool_schemas(self.scope.tools)}
        else:
            return {"jsonrpc": "2.0", "id": rid, "error": {"code": -32601, "message": f"Method not found: {method}"}}
        return {"jsonrpc": "2.0", "id": rid, "result": result}

    def call(self, name: str, args: Any) -> dict:
        """One ``tools/call``: the native handler in the bound scope; its text is the MCP result."""
        from agent.inference_locality import agent_is_local
        from tools.registry import tool_error
        from ui_surfaces import asks, service
        if name not in self.scope.tools:
            return _result(tool_error(f"Unknown tool {name!r}. This server offers only {', '.join(self.scope.tools)}."))
        args = dict(args) if isinstance(args, dict) else {}
        try:  # MB7: the agent's provider now, so a switch onto a local model after launch counts
            service.refuse_local_turn(agent_is_local(self.scope.agent), session_id=self.scope.sid or None,
                                      renderer="canvas" if name == "canvas_edit" else "a2ui")
        except service.RenderRefused as refused:
            return _result(tool_error(" ".join(refused.messages), reason=refused.code))
        if name == "ui_ask" and (seconds := asks.timeout_seconds(args.get("timeout_seconds"))) is not None:
            args["timeout_seconds"] = min(seconds, MAX_ASK_SECONDS)
        handler = _native_handler(name)
        return _result(contextvars.Context().run(self._bound_call, handler, args))

    def _bound_call(self, handler: Callable[..., str], args: dict) -> str:
        """Run *handler* as the scope's own call (a fresh context, so nothing leaks between calls)."""
        from tools.registry import tool_error
        scope = self.scope
        if scope.kind == "worker":
            from agent.delegation_context import delegated_child_context
            with delegated_child_context():
                return handler(args, task_id=scope.subagent_id)
        from gateway.session_context import set_session_vars
        from tui_gateway import server
        session = scope.session
        if server._sessions.get(scope.sid) is not session or session.get("_closing") or session.get("_finalized"):
            return tool_error("This chat has ended; nothing was drawn.", reason="no_session")
        set_session_vars(ui_session_id=scope.sid, session_key=str(session.get("session_key") or ""))
        return handler(args)

    # -- the connection -------------------------------------------------------------------------
    def _interrupt(self, key: Optional[int] = None, rid: Any = None) -> None:
        """Interrupt running calls (one connection's, or one request's, or all); under the calls lock, so a
        call that has just ended is never interrupted (its thread id may be reused)."""
        from tools.interrupt import set_interrupt
        with self._calls_lock:
            for conn_key, calls in self._calls.items():
                if key is None or conn_key == key:
                    for call_rid, tid in calls.items():
                        if rid is None or call_rid == rid:
                            set_interrupt(True, tid)

    def _serve(self, conn) -> None:
        from tools.interrupt import set_interrupt
        from ui_surfaces import diagnostics
        write_lock, threads, key = threading.Lock(), [], id(conn)

        def send(obj: dict) -> None:
            with write_lock, contextlib.suppress(OSError):
                conn.sendall((json.dumps(obj) + "\n").encode("utf-8"))

        def run_call(rid: Any, params: dict) -> None:
            tid = threading.get_ident()
            with self._calls_lock:
                self._calls.setdefault(key, {})[rid] = tid
            try:
                result = self.call(str(params.get("name") or ""), params.get("arguments"))
            except Exception as exc:  # a tool's own failure is the call's result, not the server's
                logger.warning("surface bridge: %s failed: %s", params.get("name"), type(exc).__name__)
                result = _result(json.dumps({"error": f"The call failed: {type(exc).__name__}."}))
            finally:
                with self._calls_lock:
                    self._calls.get(key, {}).pop(rid, None)
                    set_interrupt(False, tid)
            send({"jsonrpc": "2.0", "id": rid, "result": result})

        try:
            reader = conn.makefile("rb")
            first = reader.readline()
            bound = hmac.compare_digest(first.strip(), self._secret.encode("utf-8"))
            if not bound:
                diagnostics.log("bridge", session_id=self.scope.sid or None, reason="unbound")
            for raw in itertools.chain(() if bound else (first,), reader):
                try:
                    msg = json.loads(raw)
                except ValueError:
                    continue
                if not isinstance(msg, dict):
                    continue
                if not bound:
                    if msg.get("id") is not None:
                        send({"jsonrpc": "2.0", "id": msg["id"],
                              "error": {"code": UNBOUND_CODE, "message": UNBOUND_MESSAGE}})
                    continue
                if msg.get("method") == "notifications/cancelled":  # a waiting ui_ask ends as interrupted
                    self._interrupt(key, (msg.get("params") or {}).get("requestId"))
                elif msg.get("method") == "tools/call" and msg.get("id") is not None:
                    thread = threading.Thread(target=run_call, args=(msg["id"], msg.get("params") or {}),
                                              daemon=True, name="hermes-surfaces-call")
                    thread.start()
                    threads.append(thread)
                elif (reply := self.handle(msg)) is not None:
                    send(reply)
        except OSError:
            pass
        finally:
            self._interrupt(key)  # agy went away: a form it was waiting on ends now
            for thread in threads:
                thread.join(timeout=5)
            with self._calls_lock:
                self._calls.pop(key, None)
            with contextlib.suppress(OSError):
                conn.close()


# -- who gets a bridge -----------------------------------------------------------------------------

def _subagent_id(agent: Any) -> str:
    """The thread id *agent* runs as, whichever ACP transport drives it: an Antigravity worker's, else the
    delegated child's own (``tools/delegate_tool.py``); empty for a chat's own agent."""
    from agent.antigravity_worker import AntigravityWorker
    worker = getattr(agent, "_antigravity_worker", None)
    if isinstance(worker, AntigravityWorker):
        return worker.subagent_id or ""
    found = getattr(agent, "_subagent_id", None)
    return found if isinstance(found, str) else ""


def scope_for(agent: Any) -> Optional[Scope]:
    """The scope an ACP *agent* would get, or ``None``: a thread without a visual grant, an agent that is no
    live session's own, or a session none of whose viewers draws surfaces."""
    if subagent_id := _subagent_id(agent):
        from tools.worker_visuals import VisualTargets
        targets = getattr(agent, "_visual_targets", None)
        if not isinstance(targets, VisualTargets) or not (targets.card or targets.canvas):
            return None
        tools = (("ui_render",) if targets.card else ()) + (("canvas_edit",) if targets.canvas else ())
        return Scope("worker", agent, tools, subagent_id=subagent_id, targets=targets)
    try:
        from tui_gateway import server
    except Exception:  # not running inside the gateway: no session can draw
        return None
    with server._sessions_lock:
        found = next(((sid, record) for sid, record in server._sessions.items() if record.get("agent") is agent), None)
    if found is None:
        return None
    sid, session = found
    tools = (("ui_render", "ui_ask") if server._surface_toolset_offered(sid) else ()) + (
        ("canvas_edit",) if server._canvas_toolset_offered(sid) else ())
    return Scope("chat", agent, tools, sid=sid, session=session) if tools else None


def bridge_for(agent: Any) -> Optional[SurfaceBridge]:
    """A started bridge for the ACP session a transport is starting for *agent*, or ``None`` when it gets no
    surface tools. MB8: every ACP agent is offered one under the same two conditions, a viewer that draws
    surfaces (:func:`scope_for`) and a model that is not local (MB7); there is no per-agent list or switch."""
    from agent.inference_locality import agent_is_local
    from ui_surfaces import diagnostics
    scope = scope_for(agent)
    if scope is None:
        return None
    if agent_is_local(agent):  # MB7: withheld, as the native toolsets are
        diagnostics.log("toolset", session_id=scope.sid or None, tools=False, reason="local_model")
        return None
    diagnostics.log("toolset", session_id=scope.sid or None, tools=True, reason=f"bridge_{scope.kind}")
    return SurfaceBridge(scope)


__all__ = ["AGY_MCP_CALL_TIMEOUT_SECONDS", "BINDING_ENV", "CHAT_TOOLS", "MAX_ASK_SECONDS", "RELAY_SCRIPT",
           "SERVER_NAME", "Scope", "SurfaceBridge", "bridge_for", "instructions", "native_schema", "scope_for",
           "tool_schemas"]
