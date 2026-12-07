"""One S0a run: a card, a payload form, a route. The model's ``ui_render`` call is checked by the gateway's own
code (``ui_surfaces.service._checked_arguments`` and ``ui_surfaces.a2ui.compile_surface``, what ``ui_render``
runs before it stores anything), and a refusal goes back as the same tool result ``ui_render`` returns, so a
repair turn sees exactly what a live session would.

Measures, per run:
- ``pass_at_1``: the first model reply holds a ``ui_render`` call the gateway accepts.
- ``repair_turns``: further model turns until one is accepted (``None`` when none is within ``max_repairs``).
- ``ttfc_s``: time to first control, from the first request to the first accepted surface (the snapshot that
  commits the card), repairs included.

With ``streaming=True`` (openspec surface-streaming SS9) each turn's ``ui_render`` argument fragments also go
through the gateway's streaming path (:mod:`.stream_probe`), and a run adds:
- ``ttfsp_s``: time to first streamed part, from the first request to the first ``ui.surface.stream`` part of
  any turn (a part of a refused turn is withdrawn later, but the user saw it).
- ``ttfc_stream_s``: time to the first control that stays, from the first request to the first part of the turn
  whose call is accepted, or to the accepted surface when that turn streamed no part.
"""

from __future__ import annotations

import json
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone, UTC
from typing import Any, Callable, Protocol

from . import prompts
from .cards import Card

MAX_REPAIRS = 3
EVAL_SURFACE_ID = "s_eval"
NO_CALL_NUDGE = "You did not call ui_render. Draw the card with ui_render now."


@dataclass
class ToolCall:
    id: str
    name: str
    arguments: str


@dataclass
class Reply:
    """One model turn as a route returns it. ``assistant`` is the message to append to the history (it may
    carry the route's replay fields)."""
    tool_calls: list[ToolCall]
    text: str = ""
    assistant: dict | None = None
    usage: dict = field(default_factory=dict)
    request_id: str | None = None


class Route(Protocol):
    provider: str
    model: str
    client_version: str

    def call(self, messages: list[dict], tools: list[dict], listener=None) -> Reply:
        """One model turn. *listener*, when given, is an ``agent.tool_arg_stream`` listener the route hands to
        the gateway's own stream consumer, so it hears each call's argument fragments as they arrive."""


@dataclass(frozen=True)
class Verdict:
    ok: bool
    code: str | None
    result: str  # the tool result ui_render would return
    form_written: str | None  # "json", "express" or None when there was no a2ui text
    a2ui_chars: int | None = None


def written_form(a2ui_text: Any) -> str | None:
    from ui_surfaces.a2ui import _unwrap
    text = _unwrap(a2ui_text) if isinstance(a2ui_text, str) else ""
    if not text:
        return None
    return "json" if text[0] in "[{" else "express"


def validate(arguments: str) -> Verdict:
    """Check a ``ui_render`` call the way the gateway does, without a session or a store."""
    from tools.registry import tool_error
    from ui_surfaces import a2ui
    from ui_surfaces.limits import MAX_PAYLOAD_BYTES
    from ui_surfaces.service import RenderRefused, _checked_arguments

    try:
        args = json.loads(arguments) if arguments else {}
    except json.JSONDecodeError as exc:
        return Verdict(False, "invalid_arguments", tool_error(f"The tool arguments are not valid JSON: {exc.msg}.",
                                                              reason="invalid_arguments"), None)
    if not isinstance(args, dict):
        return Verdict(False, "invalid_arguments", tool_error("The tool arguments must be a JSON object.",
                                                              reason="invalid_arguments"), None)
    form = written_form(args.get("a2ui"))
    chars = len(args["a2ui"]) if isinstance(args.get("a2ui"), str) else None
    try:
        name, _title, _fallback, data = _checked_arguments(args)
        a2ui_text = args.get("a2ui")
        compiled = a2ui.compile_surface(a2ui_text.strip() if isinstance(a2ui_text, str) else "",
                                        surface_id=EVAL_SURFACE_ID, catalog_id=a2ui.HERMES_CATALOG_ID, data=data,
                                        max_payload_bytes=MAX_PAYLOAD_BYTES)
    except RenderRefused as refused:
        return Verdict(False, refused.code, tool_error(" ".join(refused.messages), reason=refused.code), form, chars)
    except a2ui.A2uiError as exc:
        return Verdict(False, exc.code, tool_error(" ".join(exc.messages), reason=exc.code), form, chars)
    result = json.dumps({
        "surface_id": EVAL_SURFACE_ID, "name": name, "revision": 1, "viewer_can_draw": True,
        "actions": list(compiled.actions),
        "message": f"Surface {name} ({EVAL_SURFACE_ID}) created at revision 1. The user's app is drawing it.",
    }, ensure_ascii=False)
    return Verdict(True, None, result, form, chars)


def _utc(ts: float) -> str:
    return datetime.fromtimestamp(ts, UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def run_card(route: Route, card: Card, form: str, *, max_repairs: int = MAX_REPAIRS, streaming: bool = False,
             clock: Callable[[], float] = time.monotonic, wall: Callable[[], float] = time.time) -> dict:
    """Run *card* once in *form* on *route*; returns the run record (one JSON line in a run file)."""
    from .stream_probe import StreamProbe
    tools = [prompts.ui_render_tool(form)]
    messages: list[dict] = [{"role": "system", "content": prompts.system_prompt(form)},
                            {"role": "user", "content": card.prompt}]
    record: dict[str, Any] = {
        "run_id": f"{'s0s' if streaming else 's0a'}-{uuid.uuid4().hex[:12]}", "streaming": streaming,
        "card": card.id, "kind": card.kind, "form": form,
        "provider": route.provider, "model": route.model, "client_version": route.client_version,
        "started_at": _utc(wall()), "attempts": [], "error": None,
    }
    start = clock()
    valid_at: float | None = None
    first_part_at: float | None = None
    probe = None
    for turn in range(1 + max_repairs):
        probe = StreamProbe(EVAL_SURFACE_ID, clock=clock) if streaming else None
        sent = clock()
        if probe is not None:
            probe.sent_at = sent
        try:
            reply = route.call(messages, tools, listener=probe) if streaming else route.call(messages, tools)
        except Exception as exc:  # a route failure is not a model result: recorded and kept out of the measures
            record["error"] = f"{type(exc).__name__}: {str(exc)[:300]}"
            break
        received = clock()
        messages.append(reply.assistant or {"role": "assistant", "content": reply.text or None})
        attempt: dict[str, Any] = {"turn": turn, "latency_s": round(received - sent, 3), "request_id": reply.request_id,
                                   "output_tokens": reply.usage.get("output_tokens"),
                                   "input_tokens": reply.usage.get("input_tokens")}
        if probe is not None:
            attempt.update(probe.measures())
            if first_part_at is None:
                first_part_at = probe.first_part_at
        renders = [call for call in reply.tool_calls if call.name == "ui_render"]
        if not renders:
            attempt.update(ok=False, code="no_call", form_written=None)
            record["attempts"].append(attempt)
            for call in reply.tool_calls:
                messages.append({"role": "tool", "tool_call_id": call.id, "content": json.dumps({"error": "Unknown tool."})})
            messages.append({"role": "user", "content": NO_CALL_NUDGE})
            continue
        verdict = None
        for call in reply.tool_calls:
            if call.name == "ui_render" and verdict is None:
                verdict = validate(call.arguments)
                content = verdict.result
            elif call.name == "ui_render":
                content = json.dumps({"error": "Only the first ui_render call of a turn was applied."})
            else:
                content = json.dumps({"error": f"Unknown tool {call.name}."})
            messages.append({"role": "tool", "tool_call_id": call.id, "content": content})
        attempt.update(ok=verdict.ok, code=verdict.code, form_written=verdict.form_written, a2ui_chars=verdict.a2ui_chars,
                       error_text=None if verdict.ok else json.loads(verdict.result).get("error"))
        record["attempts"].append(attempt)
        if verdict.ok:
            valid_at = clock()
            break
    attempts = record["attempts"]
    record["finished_at"] = _utc(wall())
    record["pass_at_1"] = bool(attempts) and attempts[0]["ok"] and record["error"] is None
    record["valid"] = valid_at is not None
    record["repair_turns"] = len(attempts) - 1 if valid_at is not None else None
    record["ttfc_s"] = round(valid_at - start, 3) if valid_at is not None else None
    record["form_followed"] = attempts[0].get("form_written") == form if attempts else False
    if streaming:
        since = lambda at: None if at is None else round(at - start, 3)
        lasting = probe.first_part_at if valid_at is not None and probe is not None else None
        record["ttfsp_s"] = since(first_part_at)
        record["ttfc_stream_s"] = since(lasting if lasting is not None else valid_at)
    return record
