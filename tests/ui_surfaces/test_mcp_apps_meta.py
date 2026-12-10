"""What a server declares for an MCP App, read defensively (openspec mcp-apps-host task 2.1)."""

import base64

import pytest

from ui_surfaces.mcp_apps import meta

URI = "ui://weather/forecast.html"


def test_a_tool_ui_declaration_is_kept_checked():
    assert meta.tool_ui({"ui": {"resourceUri": URI}}) == {"resourceUri": URI, "visibility": ["model", "app"]}
    assert meta.tool_ui({"ui": {"visibility": ["app"]}}) == {"resourceUri": None, "visibility": ["app"]}
    assert meta.tool_ui({"ui/resourceUri": URI}) == {"resourceUri": URI, "visibility": ["model", "app"]}
    assert meta.tool_ui(None) is meta.tool_ui({}) is meta.tool_ui({"other": 1}) is None


@pytest.mark.parametrize("uri", ["https://evil.example/app.html", "file:///etc/passwd", "ui://a b", 7,
                                 "ui://" + "x" * 3000])
def test_a_resource_uri_that_is_not_ui_is_dropped(uri):
    assert meta.tool_ui({"ui": {"resourceUri": uri}})["resourceUri"] is None


@pytest.mark.parametrize("visibility", ["app", [], ["app", "admin"], [1]])
def test_a_malformed_visibility_takes_app_access_away(visibility):
    ui = meta.tool_ui({"ui": {"resourceUri": URI, "visibility": visibility}})
    assert ui["visibility"] == ["model"] and not meta.app_callable(ui)


def test_app_callable_follows_the_spec_visibility_default():
    assert meta.app_callable({"resourceUri": None, "visibility": ["app"]})
    assert not meta.app_callable({"resourceUri": URI, "visibility": ["model"]})
    assert meta.app_callable(None)  # no _meta.ui: spec default visibility ["model", "app"]
    assert meta.app_callable(meta.tool_ui({"ui": {"resourceUri": URI}}))  # visibility omitted: same default


def test_destructive_follows_mcp_defaults():
    assert meta.is_destructive(False, None) and meta.is_destructive(False, True)
    assert not meta.is_destructive(False, False) and not meta.is_destructive(True, None)


def _entry(**over):
    return {"uri": URI, "mimeType": "text/html;profile=mcp-app", "text": "<p>hi</p>", **over}


def test_the_view_document_with_its_policy():
    got = meta.resource(URI, [_entry(_meta={"ui": {"csp": {"connectDomains": ["api.weather.example", "a b",
                                                                              "x;y", 3]},
                                                       "permissions": {"camera": {}, "nfc": {}},
                                                       "prefersBorder": False}})])
    assert got.html == "<p>hi</p>" and got.content_hash == meta.content_hash("<p>hi</p>")
    assert got.csp["connectDomains"] == ["api.weather.example"] and got.csp["frameDomains"] == []
    assert got.permissions == ["camera"] and got.prefers_border is False


def test_a_base64_document_is_read():
    blob = base64.b64encode("<p>ø</p>".encode()).decode()
    assert meta.resource(URI, [{"uri": URI, "mimeType": "text/html; profile=mcp-app", "blob": blob}]).html == "<p>ø</p>"


@pytest.mark.parametrize("contents, reason", [
    ([_entry(mimeType="text/html")], "unsupported_type"),
    ([_entry(mimeType="application/javascript")], "unsupported_type"),
    ([_entry(text="x" * (meta.MAX_RESOURCE_BYTES + 1))], "too_large"),
    ([_entry(text=None)], "malformed"),
    ([_entry(text=None, blob="not base64!")], "malformed"),
    ([_entry(uri="ui://weather/other.html")], "malformed"),
    ([_entry(), _entry()], "malformed"),
    ("<p/>", "malformed"),
])
def test_a_document_that_cannot_be_hosted_is_refused(contents, reason):
    with pytest.raises(meta.ResourceRefused) as refused:
        meta.resource(URI, contents)
    assert refused.value.reason == reason
