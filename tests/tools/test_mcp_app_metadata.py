"""MCP tools keep their ``_meta.ui`` and ``destructiveHint`` from discovery, through the schema cache, and a
view's call runs without a second trust prompt (openspec mcp-apps-host task 2.1)."""

import json
from unittest.mock import patch

from tests.ui_surfaces.mcp_app_fixture import SERVER, URI, connected, tools
from tools import mcp_tool
from tools import mcp_tool_handlers as handlers
from tools.mcp_tool_registration import _cached_tools, _record_tool_trust_metadata


def test_discovery_keeps_ui_meta_and_destructive_hints():
    with connected():
        assert handlers._tool_ui_meta(SERVER, "forecast") == {"resourceUri": URI, "visibility": ["model", "app"]}
        assert handlers._tool_ui_meta(SERVER, "refresh") == {"resourceUri": None, "visibility": ["app"]}
        assert handlers._tool_ui_meta(SERVER, "admin_reset") is None
        assert not handlers._tool_destructive(SERVER, "forecast")  # read-only
        assert not handlers._tool_destructive(SERVER, "set_alert")  # destructiveHint: false
        assert handlers._tool_destructive(SERVER, "delete_alerts")  # unstated: MCP's default
        assert handlers._tool_known(SERVER, "admin_reset") and not handlers._tool_known(SERVER, "nope")


def test_a_rediscovered_tool_that_drops_its_ui_loses_it():
    with connected():
        bare = [t.model_copy(update={"meta": None}) for t in tools()]
        _record_tool_trust_metadata(SERVER, {}, bare, SERVER)
        assert handlers._tool_ui_meta(SERVER, "forecast") is None


def test_the_schema_cache_keeps_them_for_a_lazy_server():
    from tools.mcp_tool_registration import _write_schema_cache
    written = {}
    server = type("S", (), {"_tools": tools(), "_list_cache_meta": None})()
    with patch("tools.mcp_schema_cache.write_cache_entry", lambda name, fp, *, tools, **kw: written.update(tools=tools)), \
         patch("tools.mcp_tool_registration._select_utility_schemas", lambda *a: []):
        _write_schema_cache(SERVER, server, {}, lambda name: True)
    rows = {row["name"]: row for row in written["tools"]}
    assert rows["forecast"]["_meta"] == {"ui": {"resourceUri": URI, "visibility": ["model", "app"]}}
    assert rows["set_alert"]["annotations"] == {"readOnlyHint": False, "destructiveHint": False}
    assert "_meta" not in rows["admin_reset"]
    with patch.dict(mcp_tool._tool_ui_meta, {}, clear=True), \
         patch.dict(mcp_tool._tool_destructive_hints, {}, clear=True), \
         patch.dict(mcp_tool._tool_read_only_hints, {}, clear=True):
        cached = _cached_tools(json.loads(json.dumps(written["tools"])))
        _record_tool_trust_metadata("lazy", {}, cached, "lazy")
        assert handlers._tool_ui_meta("lazy", "forecast")["resourceUri"] == URI
        assert not handlers._tool_destructive("lazy", "set_alert") and handlers._tool_destructive("lazy", "delete_alerts")


def test_a_tampered_cache_row_is_checked_again():
    cached = _cached_tools([{"name": "x", "_meta": {"ui": {"resourceUri": "https://evil.example", "visibility": "app"}}}])
    with patch.dict(mcp_tool._tool_ui_meta, {}, clear=True), patch.dict(mcp_tool._tool_read_only_hints, {}, clear=True):
        _record_tool_trust_metadata("t", {}, cached, "t")
        assert handlers._tool_ui_meta("t", "x") == {"resourceUri": None, "visibility": ["model"]}


def test_a_view_call_returns_the_raw_result_without_a_second_trust_prompt():
    asked = []
    with connected(trust="untrusted") as session, \
         patch("tools.approval_prompt.request_elicitation_consent", lambda *a, **k: asked.append(a) or "decline"):
        assert handlers._view_trust_needs_approval(SERVER, "set_alert")
        raw, text = handlers.call_tool_for_view(SERVER, "set_alert", {"level": 2}, 30)
    assert asked == [] and session.calls == [("set_alert", {"level": 2})]
    assert raw.structured_content == {"tool": "set_alert", "temperature": 7} and "Rain" in text


def test_the_agents_own_call_on_an_untrusted_server_still_asks():
    asked = []
    with connected(trust="untrusted") as session, \
         patch("tools.approval_prompt.request_elicitation_consent", lambda *a, **k: asked.append(a) or "decline"):
        out = json.loads(handlers._make_tool_handler(SERVER, "set_alert", 30)({}))
    assert asked and "error" in out and session.calls == []


def test_the_view_document_is_read_through_the_declaring_server():
    with connected() as session:
        result = handlers.read_ui_resource(SERVER, URI)
    assert session.reads == [URI]
    assert result["contents"][0]["mimeType"] == "text/html;profile=mcp-app"
    assert result["contents"][0]["_meta"]["ui"]["csp"]["connectDomains"] == ["api.weather.example"]


def test_a_disconnected_server_reads_as_an_error():
    with connected(connected=False):
        assert "error" in handlers.read_ui_resource(SERVER, URI)


# ── app-only tools are hidden from the model (hermes-agent-dc5.41) ─────────────────────────────

def _offered(raw_tools) -> set[str]:
    from tools.mcp_tool_registration import _tool_candidates
    return {c.registry_name for c in _tool_candidates(SERVER, raw_tools, lambda name: True, 30)}


def test_an_app_only_tool_is_not_offered_to_the_model():
    assert _offered(tools()) == {f"mcp__{SERVER}__{name}" for name in ("forecast", "model_only", "admin_reset")}


def test_a_lazy_server_registered_from_the_cache_hides_them_too():
    rows = [{"name": "show", "_meta": {"ui": {"resourceUri": URI, "visibility": ["model", "app"]}}},
            {"name": "refresh", "_meta": {"ui": {"resourceUri": None, "visibility": ["app"]}}},
            {"name": "bad", "_meta": {"ui": {"visibility": "app"}}},  # malformed: reads as model, stays offered
            {"name": "plain"}]
    assert _offered(_cached_tools(rows)) == {f"mcp__{SERVER}__{name}" for name in ("show", "bad", "plain")}


def test_a_hidden_tool_is_still_callable_from_its_view():
    with connected() as session:
        assert "mcp__weather__refresh" not in _offered(tools())
        raw, _text = handlers.call_tool_for_view(SERVER, "refresh", {}, 30)
    assert raw is not None and session.calls == [("refresh", {})]
