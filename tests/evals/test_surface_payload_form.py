"""The S0a payload-form harness (evals/surface_payload_form), offline.

Scripted replies stand in for the models. What is pinned: the two arms differ only in the form asked for;
a run is judged by the gateway's own ui_render checks and a repair turn sees the gateway's own refusal; the
measures and GB-D5's clear-win rule are computed as design.md states them; the Codex sign-in is only read.
With streaming on (dc5.21), each route feeds the gateway's own stream consumer and the gateway's streaming
path, and the streaming times are measured as harness.py states them.
"""
from __future__ import annotations

import base64
import json
import os
import time

import pytest

from evals.surface_payload_form import cards, harness, prompts, report, routes
from evals.surface_payload_form.harness import run_card, validate
from evals.surface_payload_form.routes import RouteUnavailable, ScriptedRoute, codex_access_token

GOOD_EXPRESS = ('root = Card(Column([Text("Hello"), Metric("Total", "4,500", provenance="measured", unit="USD", '
                'as_of="2026-12-07T14:02:00Z")]))')
GOOD_JSON = json.dumps([{"version": "1.0", "createSurface": {"components": [
    {"id": "root", "component": "Card", "child": "t"}, {"id": "t", "component": "Text", "text": "Hello"}]}}])
BAD_COMPONENT = 'root = Card(Column([Gauge("CPU", 63)]))'
BAD_JSON = '[{"version": "1.0", "createSurface": {"components": [}]'


def _args(a2ui, **over):
    return json.dumps({"name": "card", "title": "Card", "fallback_text": "A card.", "a2ui": a2ui, **over})


class Clock:
    def __init__(self, step=1.0):
        self.now, self.step = 0.0, step

    def __call__(self):
        self.now += self.step
        return self.now


# --- what each arm is told ---------------------------------------------------------------------------------

def _components(messages):
    return [c for m in messages for body in m.values() if isinstance(body, dict) for c in body.get("components", [])]


def test_both_guides_worked_examples_compile_with_the_gateway():
    from evals.surface_payload_form.prompts import _JSON_EXAMPLE
    from tools.ui_render_tool import A2UI_GUIDE
    from ui_surfaces.a2ui import compile_surface
    express = "\n".join(line.strip() for line in A2UI_GUIDE.split("Rules:")[0].splitlines()[1:] if line.strip())
    json_messages = compile_surface(json.dumps(_JSON_EXAMPLE), surface_id="s").messages
    express_messages = compile_surface(express, surface_id="s").messages
    as_set = lambda msgs: {(c["component"], json.dumps({k: v for k, v in c.items() if k not in ("id", "child", "children")}, sort_keys=True))
                           for c in _components(msgs)}
    assert as_set(json_messages) == as_set(express_messages)  # the same card in both forms
    assert json_messages[0]["createSurface"]["dataModel"] == express_messages[0]["createSurface"]["dataModel"]


def test_the_json_example_is_in_the_streamable_order():
    # dc5.25: a createSurface with only the root, then one updateComponents, parents before children.
    from evals.surface_payload_form.prompts import _JSON_EXAMPLE
    create, update = _JSON_EXAMPLE
    assert [c["id"] for c in create["createSurface"]["components"]] == ["root"]
    seen = {"root"}
    for component in update["updateComponents"]["components"]:
        assert component["id"] in {child for c in _components(_JSON_EXAMPLE) if c["id"] in seen
                                   for child in [c.get("child"), *c.get("children", [])]}
        seen.add(component["id"])


def test_express_arm_is_the_shipped_tool_and_json_arm_swaps_only_the_syntax():
    from tools.ui_render_tool import A2UI_GUIDE, UI_RENDER_SCHEMA
    express, direct = prompts.ui_render_tool("express")["function"], prompts.ui_render_tool("json")["function"]
    assert express == UI_RENDER_SCHEMA
    assert {k: v for k, v in direct.items() if k != "description"} == {
        k: v for k, v in UI_RENDER_SCHEMA.items() if k != "description"}
    reference = A2UI_GUIDE[A2UI_GUIDE.index("Components:"):]
    assert direct["description"].endswith(reference)
    assert "then one updateComponents with the rest" in direct["description"]
    assert "Express is one statement per line" not in direct["description"]
    # The v1.1 honesty line reaches both arms, each in its own notation.
    assert 'provenance="measured"' in express["description"]
    assert '\"provenance\": \"measured\"' in direct["description"]
    assert direct["description"].count("a card without them is refused") == 1


def test_system_prompts_differ_only_in_the_writing_section():
    from ui_surfaces.guidance import DIRECT_JSON_GUIDANCE, EXPRESS_GUIDANCE
    direct, express = prompts.system_prompt("json"), prompts.system_prompt("express")
    assert "## Cards and forms in the chat" in direct
    assert DIRECT_JSON_GUIDANCE in direct and EXPRESS_GUIDANCE in express
    assert direct.replace(DIRECT_JSON_GUIDANCE, EXPRESS_GUIDANCE) == express


def test_fixture_set_covers_the_required_kinds():
    assert 8 <= len(cards.CARDS) <= 10
    assert {"comparison", "decision", "status", "timeline", "calculator", "form", "chart", "diagram"} <= set(cards.KINDS)
    assert len({c.id for c in cards.CARDS}) == len(cards.CARDS)
    assert all(c.prompt.endswith("Draw it as a card with ui_render.") for c in cards.CARDS)


# --- judged by the gateway's checks -------------------------------------------------------------------------

@pytest.mark.parametrize("a2ui,form", [(GOOD_EXPRESS, "express"), (GOOD_JSON, "json"),
                                       ("```a2ui\n" + GOOD_EXPRESS + "\n```", "express")])
def test_valid_calls_pass_in_either_form(a2ui, form):
    verdict = validate(_args(a2ui))
    assert verdict.ok and verdict.code is None and verdict.form_written == form
    assert json.loads(verdict.result)["surface_id"] == harness.EVAL_SURFACE_ID


@pytest.mark.parametrize("args,code", [
    (_args(BAD_COMPONENT), "invalid_express"),
    (_args(GOOD_JSON.replace('"Text"', '"Gauge"')), "unknown_component"),
    (_args(BAD_JSON), "malformed_json"),
    (_args(GOOD_EXPRESS, fallback_text=""), "missing_fallback"),
    (_args(GOOD_EXPRESS, name="Bad Name"), "invalid_name"),
    ('{"name": ', "invalid_arguments"),
])
def test_refusals_carry_the_gateway_code_and_tool_result(args, code):
    verdict = validate(args)
    assert not verdict.ok and verdict.code == code
    body = json.loads(verdict.result)
    assert body["error"]
    if code != "invalid_arguments":
        assert body["reason"] == code


# --- the run loop and its measures --------------------------------------------------------------------------

CARD = cards.CARDS[0]


def test_first_try_valid_is_pass_at_1_with_no_repairs():
    route = ScriptedRoute([GOOD_EXPRESS])
    record = run_card(route, CARD, "express", clock=Clock())
    assert record["pass_at_1"] and record["valid"] and record["repair_turns"] == 0
    assert record["ttfc_s"] == 3.0  # start=1, sent=2, received=3, valid=4 -> 4 - 1
    assert record["form_followed"] and record["error"] is None
    assert route.seen[0][0]["content"] == prompts.system_prompt("express")
    assert route.seen[0][1] == {"role": "user", "content": CARD.prompt}


def test_a_refusal_goes_back_as_the_tool_result_and_counts_one_repair():
    route = ScriptedRoute([BAD_COMPONENT, GOOD_EXPRESS])
    record = run_card(route, CARD, "json", clock=Clock())
    assert not record["pass_at_1"] and record["valid"] and record["repair_turns"] == 1
    assert [a["code"] for a in record["attempts"]] == ["invalid_express", None]
    assert not record["form_followed"]  # asked for JSON, wrote Express
    tool_row = route.seen[1][-1]
    assert tool_row["role"] == "tool" and tool_row["tool_call_id"] == "call_1"
    assert tool_row["content"] == validate(_args(BAD_COMPONENT)).result


def test_a_reply_without_the_tool_is_nudged_and_counts_as_a_failed_first_try():
    route = ScriptedRoute([None, GOOD_JSON])
    record = run_card(route, CARD, "json", clock=Clock())
    assert record["attempts"][0]["code"] == "no_call" and not record["pass_at_1"]
    assert record["repair_turns"] == 1
    assert route.seen[1][-1] == {"role": "user", "content": harness.NO_CALL_NUDGE}


def test_never_valid_stops_after_max_repairs():
    route = ScriptedRoute([BAD_COMPONENT] * 4)
    record = run_card(route, CARD, "express", clock=Clock())
    assert len(record["attempts"]) == 1 + harness.MAX_REPAIRS
    assert not record["valid"] and record["repair_turns"] is None and record["ttfc_s"] is None


def test_a_route_failure_is_recorded_not_measured():
    record = run_card(ScriptedRoute([RuntimeError("boom")]), CARD, "express", clock=Clock())
    assert record["error"] == "RuntimeError: boom" and not record["pass_at_1"] and not record["attempts"]
    assert report.summarise([record]).n == 0 and report.summarise([record]).route_errors == 1


# --- streaming on (dc5.21) ---------------------------------------------------------------------------------

STREAMABLE_JSON = json.dumps([
    {"version": "1.0", "createSurface": {"components": [{"id": "root", "component": "Card", "child": "col"}]}},
    {"version": "1.0", "updateComponents": {"components": [
        {"id": "col", "component": "Column", "children": ["a", "b"]},
        {"id": "a", "component": "Text", "text": "Hello there, this is a line"},
        {"id": "b", "component": "Text", "text": "And a second line of text"}]}}])
OLD_ORDER_JSON = json.dumps([{"version": "1.0", "createSurface": {"components": [
    {"id": "root", "component": "Card", "child": "col"}, {"id": "col", "component": "Column", "children": ["a", "b"]},
    {"id": "a", "component": "Text", "text": "Hello there, this is a line"},
    {"id": "b", "component": "Text", "text": "And a second line of text"}]}}])
STREAMABLE_EXPRESS = ('root = Card(Column([a, b]))\na = Text("Hello there, this is a line")\n'
                      'b = Text("And a second line of text")')


@pytest.mark.parametrize("a2ui,form", [(STREAMABLE_JSON, "json"), (STREAMABLE_EXPRESS, "express")])
def test_a_streamed_call_draws_a_part_before_the_call_is_accepted(a2ui, form):
    record = run_card(ScriptedRoute([a2ui]), CARD, form, streaming=True, clock=Clock())
    first = record["attempts"][0]
    assert record["streaming"] and record["run_id"].startswith("s0s-") and record["pass_at_1"]
    assert first["stream_parts"] >= 1 and first["stream_messages"] >= 1 and not first["stream_stopped"]
    assert first["first_fragment_s"] < first["first_message_s"] <= first["first_part_s"] < first["latency_s"]
    assert first["name_at_chars"] < first["first_message_at_chars"] < first["arg_chars"]
    assert record["ttfsp_s"] == record["ttfc_stream_s"] < record["ttfc_s"]


def test_the_old_json_order_streams_nothing_so_the_first_control_is_the_accepted_surface():
    record = run_card(ScriptedRoute([OLD_ORDER_JSON]), CARD, "json", streaming=True, clock=Clock())
    assert record["pass_at_1"] and record["attempts"][0]["stream_parts"] == 0
    assert record["ttfsp_s"] is None and record["ttfc_stream_s"] == record["ttfc_s"]


def test_a_refused_turns_part_counts_as_first_streamed_part_but_not_as_a_lasting_control():
    refused = STREAMABLE_EXPRESS.replace('Text("And', 'Gauge("And')
    record = run_card(ScriptedRoute([refused, STREAMABLE_EXPRESS]), CARD, "express", streaming=True, clock=Clock())
    assert record["repair_turns"] == 1 and record["attempts"][0]["stream_parts"] >= 1
    assert record["ttfsp_s"] < record["ttfc_stream_s"] < record["ttfc_s"]
    assert record["ttfc_stream_s"] > record["attempts"][0]["latency_s"]  # from the repair turn


def test_streaming_off_records_no_streaming_measures():
    record = run_card(ScriptedRoute([STREAMABLE_EXPRESS]), CARD, "express", clock=Clock())
    assert not record["streaming"] and "ttfsp_s" not in record and "stream_parts" not in record["attempts"][0]


def test_the_probe_ignores_other_tools_and_forgets_calls_on_a_new_response():
    from evals.surface_payload_form.stream_probe import StreamProbe
    probe = StreamProbe("s_eval", clock=Clock())
    probe.sent_at = 0.0
    probe.fragment("c1", "terminal", '{"command": "ls"}')
    assert probe.fragments == 0
    probe.fragment("c1", "ui_render", '{"name": "card", "a2ui": "root = Card(')
    probe.begin()
    assert probe.streams == {}


def _listener():
    heard = []
    return heard, type("L", (), {"begin": lambda self: heard.append(("begin",)),
                                 "fragment": lambda self, cid, name, text: heard.append((cid, name, text))})()


def test_the_claude_route_feeds_the_gateways_chat_completions_accumulator():
    from types import SimpleNamespace as NS
    args = _args(STREAMABLE_EXPRESS)
    pieces = [args[i:i + 9] for i in range(0, len(args), 9)]
    tc = lambda **kw: NS(index=0, id=kw.get("id"), type="function", function=NS(name=kw.get("name"), arguments=kw.get("arguments", "")))
    chunks = [NS(choices=[NS(delta=NS(tool_calls=[tc(id="toolu_1", name="ui_render")]))])]
    chunks += [NS(choices=[NS(delta=NS(tool_calls=[tc(arguments=piece)]))]) for piece in pieces]
    message = NS(content=None, tool_calls=[NS(id="toolu_1", function=NS(name="ui_render", arguments=args))],
                 reasoning_details=None)
    final = NS(choices=[NS(delta=NS(tool_calls=None))])
    final._response = NS(choices=[NS(message=message)], usage=NS(prompt_tokens=10, completion_tokens=20,
                                                                 native_admission=NS(request_id="req_1")))
    chunks.append(final)

    class Stream(list):
        closed = False

        def close(self):
            Stream.closed = True

    seen_kwargs = {}

    def create(**kwargs):
        seen_kwargs.update(kwargs)
        return Stream(chunks)

    route = object.__new__(routes.ClaudeDirectSdkRoute)
    route.model, route.client = "claude-x", NS(chat=NS(completions=NS(create=create)))
    heard, listener = _listener()
    reply = route.call([{"role": "user", "content": "hi"}], [], listener=listener)
    assert seen_kwargs["stream"] is True and Stream.closed
    assert heard[0] == ("begin",) and "".join(t for _c, _n, t in heard[1:]) == args
    assert {(c, n) for c, n, _t in heard[1:]} == {("toolu_1", "ui_render")}
    assert reply.tool_calls[0].arguments == args and reply.request_id == "req_1"


def test_the_codex_route_feeds_the_gateways_codex_assembler():
    from types import SimpleNamespace as NS

    class Obj(NS):
        def model_dump(self):
            return dict(vars(self))

    args = _args(STREAMABLE_JSON)
    pieces = [args[i:i + 11] for i in range(0, len(args), 11)]
    item = lambda arguments: Obj(type="function_call", id="fc_1", call_id="call_x", name="ui_render", arguments=arguments)
    events = [NS(type="response.created", response=NS(id="resp_1")),
              NS(type="response.output_item.added", output_index=0, item=item(""))]
    events += [NS(type="response.function_call_arguments.delta", output_index=0, item_id="fc_1", delta=p) for p in pieces]
    events += [NS(type="response.output_item.done", output_index=0, item=item(args)),
               NS(type="response.completed", response=NS(id="resp_1", status="completed",
                                                         usage=NS(input_tokens=5, output_tokens=7)))]
    route = object.__new__(routes.CodexRoute)
    route.model, route.session_id = "gpt-x", "s0a-test"
    route.transport = NS(build_kwargs=lambda *a, **k: {})
    route.client = NS(responses=NS(create=lambda **kwargs: iter(events)))
    heard, listener = _listener()
    reply = route.call([{"role": "user", "content": "hi"}], [], listener=listener)
    assert heard[0] == ("begin",) and [t for _c, _n, t in heard[1:]] == pieces
    assert reply.tool_calls[0].id == "call_x" and reply.tool_calls[0].arguments == args
    assert reply.request_id == "resp_1" and reply.usage == {"input_tokens": 5, "output_tokens": 7}


# --- aggregation and GB-D5 ----------------------------------------------------------------------------------

def _rec(form, ok_first, repairs, ttfc, error=None):
    attempts = [] if error else [{"ok": ok_first, "latency_s": ttfc, "output_tokens": 100, "a2ui_chars": 50}]
    return {"provider": "p", "model": "m", "form": form, "card": "c", "kind": "k", "run_id": "r", "error": error,
            "attempts": attempts, "pass_at_1": ok_first and not error, "valid": repairs is not None,
            "repair_turns": repairs, "ttfc_s": ttfc, "form_followed": True}


def _summary(form, rows):
    return report.summarise([_rec(form, *row) for row in rows])


def test_summary_counts_never_valid_runs_at_the_repair_cap():
    s = _summary("json", [(True, 0, 10.0), (False, 1, 20.0), (False, None, None)])
    assert (s.n, s.pass_at_1, s.never_valid) == (3, 1, 1)
    assert s.mean_repairs == round((0 + 1 + harness.MAX_REPAIRS) / 3, 2)
    assert s.median_ttfc_s == 15.0


@pytest.mark.parametrize("express_rows,flip", [
    ([(True, 0, 10.0), (True, 0, 10.0)], True),          # same Pass@1, fewer repairs
    ([(True, 0, 7.0), (False, 1, 7.9)], True),           # same Pass@1, same repairs, >= 20% faster
    ([(True, 0, 9.0), (False, 1, 9.0)], False),          # same Pass@1 and repairs, only 10% faster: mixed
    ([(False, 1, 1.0), (False, 0, 1.0)], False),         # lower Pass@1, however fast
])
def test_clear_win_rule(express_rows, flip):
    json_s = _summary("json", [(True, 0, 10.0), (False, 1, 10.0)])
    assert report.clear_win(json_s, _summary("express", express_rows))[0] is flip


def test_without_the_20_percent_line_only_fewer_repairs_flip():
    json_s = _summary("json", [(True, 0, 10.0), (False, 1, 10.0)])
    faster = _summary("express", [(True, 0, 5.0), (False, 1, 5.0)])
    fewer = _summary("express", [(True, 0, 10.0), (True, 0, 10.0)])
    assert report.clear_win(json_s, faster)[0] is True
    assert report.clear_win(json_s, faster, ttfc_line=False)[0] is False
    assert report.clear_win(json_s, fewer, ttfc_line=False)[0] is True


def test_streaming_table_reads_the_lasting_control_time():
    rows = [dict(_rec("json", True, 0, 10.0), ttfsp_s=4.0, ttfc_stream_s=4.0),
            dict(_rec("express", True, 0, 10.0), ttfsp_s=3.0, ttfc_stream_s=3.0)]
    text = report.streaming_table(rows, lambda r: "1. Claude")
    assert "| 1. Claude | Direct JSON | 1/1 (100%) | 0.00 | 4.0 s | 4.0 s | 10.0 s |" in text
    assert "| 1. Claude | Express | 1/1 (100%) | 0.00 | 3.0 s | 3.0 s | 10.0 s |" in text
    assert "switch to Express: Pass@1 no lower, median TTFC at least 20% faster" in text
    assert "no clear win: Pass@1 no lower, but no fewer repair turns" in text


def test_clear_win_needs_both_forms_measured_equally():
    json_s = _summary("json", [(True, 0, 10.0)])
    assert report.clear_win(json_s, _summary("express", []))[0] is False
    assert report.clear_win(json_s, _summary("express", [(True, 0, 1.0), (True, 0, 1.0)]))[0] is False


def test_table_has_the_design_md_columns():
    rows = [_rec("json", True, 0, 10.0), _rec("express", True, 0, 12.0)]
    text = report.table(rows, lambda r: "1. Claude")
    assert text.splitlines()[0] == ("| Provider / model | Form | Pass@1 validation | Repair turns (mean) | "
                                    "Time to first control (median) | Decision |")
    assert "| 1. Claude | Direct JSON | 1/1 (100%) | 0.00 | 10.0 s | default (stays) |" in text
    assert "| 1. Claude | Express | 1/1 (100%) | 0.00 | 12.0 s | no clear win:" in text


# --- the Codex sign-in is read, never refreshed or written --------------------------------------------------

def _jwt(exp):
    part = base64.urlsafe_b64encode(json.dumps({"exp": exp}).encode()).decode().rstrip("=")
    return f"h.{part}.s"


def test_codex_token_skips_expired_entries_and_leaves_the_store_untouched(tmp_path):
    now = time.time()
    live = _jwt(now + 3600)
    store = {"providers": {}, "credential_pool": {"openai-codex": [
        {"priority": 0, "access_token": _jwt(now - 10), "base_url": routes.CODEX_BASE_URL},
        {"priority": 1, "access_token": _jwt(now + 3600 * 2), "base_url": "https://proxy.example/codex"},
        {"priority": 2, "access_token": live, "base_url": routes.CODEX_BASE_URL}]}}
    path = tmp_path / "auth.json"
    path.write_text(json.dumps(store))
    before = (path.read_bytes(), os.stat(path).st_mtime_ns)
    assert codex_access_token(path, now=now) == live
    assert (path.read_bytes(), os.stat(path).st_mtime_ns) == before


def test_codex_token_refuses_to_refresh(tmp_path):
    path = tmp_path / "auth.json"
    path.write_text(json.dumps({"providers": {"openai-codex": {"tokens": {"access_token": _jwt(time.time() + 60)}}}}))
    with pytest.raises(RouteUnavailable, match="hermes auth add openai-codex"):
        codex_access_token(path)
