"""Step 0 on an ACP agent through the surfaces MCP bridge (openspec surface-mcp-bridge task 2.1, hermes-agent-dc5.23).

agy runs its own loop, so the turn-by-turn harness (:func:`.harness.run_card`) cannot drive it. Here each run is
one fresh ``agy acp`` session, started the way a Hermes chat starts one (:class:`AntigravitySession`: the
subscription sign-in only, agy's ``default`` mode, Google keys stripped from its environment), with one MCP
server: the gateway's own :class:`SurfaceBridge` for a chat scope offering only ``ui_render``. Its
``initialize`` instructions are the native guidance in the arm's payload form and its tool schema the native one,
exactly what a live chat's agy is given. Only the tool call is replaced: instead of storing a surface, a call is
checked by :func:`.harness.validate` (the gateway's own checks) and the same result text goes back to agy.

Measures, per run (as in :mod:`.harness`, so :mod:`.report` reads them unchanged):
- ``pass_at_1``: agy's first ``ui_render`` call is accepted.
- ``repair_turns``: further ``ui_render`` calls (agy retries inside its turn) or nudged turns until one is
  accepted; ``None`` when none is within ``max_repairs``.
- ``ttfc_s``: from ``session/prompt`` to the accepted call. Nothing streams over ACP (MB5), so this is also the
  time to the accepted surface.

A turn that ends with no call gets :data:`.harness.NO_CALL_NUDGE`; one that ends after refusals gets
:data:`REFUSED_NUDGE`. Permission requests agy raises are allowed once, inside this harness only. Prompts and
payloads are not written to the run file.
"""

from __future__ import annotations

import json
import threading
import time
import uuid
from dataclasses import replace
from pathlib import Path
from typing import Any, Callable, Optional

from .cards import Card
from .harness import MAX_REPAIRS, NO_CALL_NUDGE, _utc, validate
from .prompts import _PAYLOAD_FORM

PROVIDER = "antigravity"
REFUSED_NUDGE = "ui_render refused the card. Fix the a2ui argument and call ui_render again."
MCP_READY_TIMEOUT_S = 30.0
TURN_TIMEOUT_S = 300.0


def _eval_bridge_class():
    from agent.transports.surface_mcp_bridge import SurfaceBridge, _result

    class EvalBridge(SurfaceBridge):
        """The real bridge (relay, binding, initialize, tools/list); ``tools/call`` validates and records."""

        def __init__(self, *args, clock: Callable[[], float] = time.monotonic, **kwargs) -> None:
            super().__init__(*args, **kwargs)
            self.clock = clock
            self.calls: list[tuple[float, Any]] = []  # (when, Verdict or None for another tool)
            self.listed = threading.Event()
            self.lock = threading.Lock()

        def handle(self, msg: dict) -> Optional[dict]:
            reply = super().handle(msg)
            if msg.get("method") == "tools/list":
                self.listed.set()
            return reply

        def call(self, name: str, args: Any) -> dict:
            from tools.registry import tool_error
            if name != "ui_render":
                with self.lock:
                    self.calls.append((self.clock(), None))
                return _result(tool_error(f"Unknown tool {name!r}. This server offers only ui_render."))
            verdict = validate(json.dumps(args if isinstance(args, dict) else {}))
            with self.lock:
                self.calls.append((self.clock(), verdict))
            return _result(verdict.result)

    return EvalBridge


class AntigravityBridgeRoute:
    """``agy acp`` on the owner's subscription, one session per run."""

    provider = PROVIDER

    def __init__(self, model: str, *, cwd: Path, effort: Optional[str] = None):
        from tools.external_worker_runtime import antigravity_settings, probe_antigravity
        from .routes import RouteUnavailable
        self.settings = replace(antigravity_settings({}), startup_timeout_seconds=90.0)
        found = probe_antigravity(self.settings)
        if not found.ok:
            raise RouteUnavailable(found.error or "Antigravity CLI is not usable.")
        self.model, self.effort, self.executable, self.cwd = model, effort, found.path, cwd
        self.client_version = f"agy {found.version}"

    def run_card(self, card: Card, form: str, *, max_repairs: int = MAX_REPAIRS,
                 clock: Callable[[], float] = time.monotonic, wall: Callable[[], float] = time.time) -> dict:
        from agent.transports.antigravity_acp_options import Requested
        from agent.transports.antigravity_acp_session import AntigravitySession
        from agent.transports.surface_mcp_bridge import Scope

        bridge = _eval_bridge_class()(Scope("chat", None, ("ui_render",)), payload_form=_PAYLOAD_FORM[form],
                                      clock=clock)
        permissions: list[str] = []

        def allow(params: dict) -> str:  # the harness's own auto-allow (hermes-agent-m82.12 builds the real one)
            permissions.append(str(((params.get("toolCall") or {}).get("kind")) or "?"))
            return "once"

        record: dict[str, Any] = {
            "run_id": f"s0b-{uuid.uuid4().hex[:12]}", "streaming": False, "via": "mcp_bridge",
            "card": card.id, "kind": card.kind, "form": form, "provider": PROVIDER, "model": self.model,
            "client_version": self.client_version, "started_at": _utc(wall()), "attempts": [], "error": None,
        }
        session = AntigravitySession(self.settings, self.executable, None, cwd=str(self.cwd), on_permission=allow,
                                     mcp_servers=(bridge.relay_server(),), require_subscription=True,
                                     require_default_mode=True)
        valid_at: Optional[float] = None
        start: Optional[float] = None
        try:
            session.start()
            session.select(Requested(self.model), Requested(self.effort) if self.effort else Requested(None))
            self.client_version = record["client_version"] = f"agy {session.agent_version}"
            record["mcp_listed_before_prompt"] = bridge.listed.wait(MCP_READY_TIMEOUT_S)
            start = clock()
            text, seen, served, usage = card.prompt, 0, [], []
            while len(record["attempts"]) < 1 + max_repairs and valid_at is None:
                sent = clock()
                outcome = session.prompt(text, timeout=TURN_TIMEOUT_S)
                usage.append(outcome.usage)
                served += (session.last_turn or {}).get("served") or []
                with bridge.lock:
                    new, seen = bridge.calls[seen:], len(bridge.calls)
                renders = [(at, v) for at, v in new if v is not None]
                for at, verdict in renders:
                    if len(record["attempts"]) >= 1 + max_repairs:
                        break
                    record["attempts"].append({
                        "turn": len(record["attempts"]), "latency_s": round(at - sent, 3), "ok": verdict.ok,
                        "code": verdict.code, "form_written": verdict.form_written, "a2ui_chars": verdict.a2ui_chars,
                        "error_text": None if verdict.ok else json.loads(verdict.result).get("error")})
                    sent = at
                    if verdict.ok:
                        valid_at = at
                        break
                if outcome.status != "completed":
                    record["error"] = f"turn {outcome.status}: {(outcome.error or outcome.stop_reason or '')[:300]}"
                    break
                if valid_at is None and not renders:
                    record["attempts"].append({"turn": len(record["attempts"]), "latency_s": round(clock() - sent, 3),
                                               "ok": False, "code": "no_call", "form_written": None})
                    text = NO_CALL_NUDGE
                elif valid_at is None:
                    text = REFUSED_NUDGE
            record["served"] = sorted(set(served)) or None
            record["usage"] = [u for u in usage if u] or None
        except Exception as exc:  # a route failure is not a model result: recorded and kept out of the measures
            record["error"] = f"{type(exc).__name__}: {str(exc)[:300]}"
        finally:
            session.close("eval_done")
            bridge.close()
        attempts = record["attempts"]
        record["permission_requests"] = permissions
        record["other_tool_calls"] = sum(1 for _, v in bridge.calls if v is None)
        record["finished_at"] = _utc(wall())
        record["pass_at_1"] = bool(attempts) and attempts[0]["ok"] and record["error"] is None
        record["valid"] = valid_at is not None
        record["repair_turns"] = len(attempts) - 1 if valid_at is not None else None
        record["ttfc_s"] = round(valid_at - start, 3) if valid_at is not None and start is not None else None
        record["form_followed"] = attempts[0].get("form_written") == form if attempts else False
        return record
