"""The MCP tool handler offers each successful result for rung 1 (openspec mcp-apps-host task 1.1).

A fake MCP session returns recorded-shape results (tests/fixtures/ui_surfaces/mcp/); no server is reached.
The model always gets the whole tool text; a drawn card only adds one ``ui_card`` line.
"""

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from tests.tools.test_mcp_structured_content import _fake_run_on_mcp_loop
from tests.ui_surfaces.conftest import load
from tools import mcp_tool
from tools import mcp_tool_handlers as handlers
from ui_surfaces import runtime


def _result(case: dict, is_error: bool = False):
    blocks = [SimpleNamespace(type="text", text=b["text"]) for b in case["result"]["content"]]
    return SimpleNamespace(content=blocks, isError=is_error, structuredContent=case["result"]["structuredContent"],
                           meta=None)


@pytest.fixture
def fastmail():
    """A connected fake ``fastmail`` server and a gateway publisher that records what it was offered."""
    session = MagicMock()
    offered: list = []

    def publisher(candidates, tool_call_id):
        offered.append((candidates, tool_call_id))
        return SimpleNamespace(surface_id="s_6d1e0c55a2f1", payload={"source": candidates[0].source})

    earlier = runtime.mcp_card_publisher()
    runtime.bind_mcp_cards(publisher)
    with patch.dict(mcp_tool._servers, {"fastmail": SimpleNamespace(session=session, _rpc_lock=None)}), \
         patch("tools.mcp_tool_loop._run_on_mcp_loop", side_effect=_fake_run_on_mcp_loop):
        yield SimpleNamespace(session=session, offered=offered)
    runtime.bind_mcp_cards(earlier)


def _call(fm, case, *, native_cards=True, is_error=False):
    fm.session.call_tool = AsyncMock(return_value=_result(case, is_error))
    plain = handlers._render_call_tool_result(_result(case, is_error), "fastmail")
    handler = handlers._make_tool_handler("fastmail", case["tool"], 30.0, native_cards=native_cards)
    return json.loads(handler({})), json.loads(plain)


def test_a_drawn_card_adds_one_line_and_keeps_the_whole_text(fastmail):
    case = load("mcp/fastmail_search_email.json")
    got, plain = _call(fastmail, case)
    assert got.pop("ui_card").startswith("The user's app shows this result as a native card (s_6d1e0c55a2f1) "
                                         "labelled Fastmail.")
    assert got == plain  # the model receives the tool's text unchanged
    (candidates, _call_id), = fastmail.offered
    assert [c.via for c in candidates] == ["mapper"]


def test_an_unrecognised_result_is_text_only(fastmail):
    got, plain = _call(fastmail, load("mcp/fastmail_unrecognised.json"))
    assert got == plain and fastmail.offered == []


def test_nothing_is_offered_without_a_gateway_or_for_a_direct_caller(fastmail):
    case = load("mcp/fastmail_search_email.json")
    got, plain = _call(fastmail, case, native_cards=False)  # plugins' ctx.call_mcp
    assert got == plain and fastmail.offered == []
    runtime.bind_mcp_cards(None)
    got, plain = _call(fastmail, case)
    assert got == plain


def test_an_error_result_is_never_offered(fastmail):
    got, _ = _call(fastmail, load("mcp/fastmail_search_email.json"), is_error=True)
    assert "error" in got and fastmail.offered == []


def test_a_publisher_that_draws_nothing_or_fails_leaves_the_text(fastmail):
    case = load("mcp/fastmail_search_email.json")
    runtime.bind_mcp_cards(lambda candidates, call_id: None)
    got, plain = _call(fastmail, case)
    assert got == plain
    runtime.bind_mcp_cards(lambda candidates, call_id: 1 / 0)
    got, plain = _call(fastmail, case)
    assert got == plain


def test_a_delegated_child_never_draws(fastmail, monkeypatch):
    import agent.delegation_context as delegation
    monkeypatch.setattr(delegation, "is_delegated_child_context", lambda: True)
    got, plain = _call(fastmail, load("mcp/fastmail_search_email.json"))
    assert got == plain and fastmail.offered == []


def test_a_send_tool_never_gets_a_card(fastmail):
    case = {**load("mcp/fastmail_read_email.json"), "tool": "send_email"}
    got, plain = _call(fastmail, case)
    assert got == plain and "ui_card" not in got and fastmail.offered == []
