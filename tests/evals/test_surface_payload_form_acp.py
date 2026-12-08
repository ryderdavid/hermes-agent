"""The Step 0 ACP bridge route (evals/surface_payload_form/acp_bridge.py, hermes-agent-dc5.23), offline: the
real bridge's initialize carries the arm's form, and a ui_render call is checked, not stored."""

from __future__ import annotations

import json

from agent.transports.surface_mcp_bridge import Scope
from evals.surface_payload_form.acp_bridge import _eval_bridge_class
from ui_surfaces import guidance

GOOD = 'root = Card(Metric("Sum", "5", provenance="measured", unit="count", as_of="now"))'


def _bridge(form):
    return _eval_bridge_class()(Scope("chat", None, ("ui_render",)), payload_form=form)


def test_initialize_carries_the_arms_form_and_lists_only_ui_render():
    for form, text in (("direct_json", guidance.DIRECT_JSON_GUIDANCE), ("express", guidance.EXPRESS_GUIDANCE)):
        bridge = _bridge(form)
        try:
            init = bridge.handle({"id": 1, "method": "initialize", "params": {}})
            listed = bridge.handle({"id": 2, "method": "tools/list"})
        finally:
            bridge.close()
        assert text in init["result"]["instructions"]
        assert [t["name"] for t in listed["result"]["tools"]] == ["ui_render"] and bridge.listed.is_set()


def test_a_call_is_validated_and_recorded_not_stored():
    bridge = _bridge("express")
    try:
        ok = bridge.call("ui_render", {"name": "sum", "title": "Sum", "fallback_text": "5", "a2ui": GOOD})
        bad = bridge.call("ui_render", {"name": "sum", "title": "Sum", "fallback_text": "5", "a2ui": "root = Nope()"})
        other = bridge.call("terminal", {})
    finally:
        bridge.close()
    assert not ok["isError"] and json.loads(ok["content"][0]["text"])["surface_id"] == "s_eval"
    assert bad["isError"] and other["isError"]
    verdicts = [v for _, v in bridge.calls]
    assert [v.ok for v in verdicts[:2]] == [True, False] and verdicts[2] is None
    assert verdicts[0].form_written == "express"
