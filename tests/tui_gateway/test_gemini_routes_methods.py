"""``gemini.routes.get/set``, ``gemini.key.test``, ``gemini.usage.get`` and their ``/api/gemini/...``
mirror (spec: gemini-chat-routes GR19). No response carries a key; ``set`` refuses one.

Connect is a fake on 127.0.0.1 (shared with tests/agent/test_gemini_route.py); Google's model list is
patched in. Nothing leaves the machine.
"""

from __future__ import annotations

import json
import uuid

import hermes_yaml as yaml
import httpx
import pytest

from agent import gemini_route
from tests.agent.test_gemini_route import CONNECT_TOKEN, FakeConnect, no_network  # no_network: an autouse fixture


@pytest.fixture
def home(tmp_path, monkeypatch):
    from tui_gateway import server
    home = tmp_path / "hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setattr(server, "_hermes_home", home)
    server._drop_cfg_cache()
    gemini_route.clear_keys()
    gemini_route._state_cache.clear()
    yield home
    gemini_route.clear_keys()
    gemini_route._state_cache.clear()
    from hermes_state_registry import close_all
    close_all()


@pytest.fixture
def connect(monkeypatch):
    fake = FakeConnect(key=f"gemini-test-key-{uuid.uuid4().hex}")
    monkeypatch.setenv("OP_CONNECT_HOST", fake.url)
    monkeypatch.setenv("OP_CONNECT_TOKEN", CONNECT_TOKEN)
    yield fake
    fake.close()


@pytest.fixture
def google_models(monkeypatch):
    """Google's free ``models.list``, served from a MockTransport; records the key header it saw."""
    seen = []

    def handler(request):
        seen.append(request.headers.get("x-goog-api-key"))
        return httpx.Response(200, json={"models": [{"name": "models/gemini-4-hydrogen"}, {"name": "models/gemini-4-neon"}]})
    import hermes_cli.gemini_routes as routes
    real = routes._list_model_ids
    monkeypatch.setattr(routes, "_list_model_ids", lambda key, *, base_url, http: real(
        key, base_url=base_url, http=httpx.Client(transport=httpx.MockTransport(handler))))
    return seen


def _call(method, params=None):
    from tui_gateway import server
    return server.handle_request({"jsonrpc": "2.0", "id": 7, "method": method, "params": params or {}})


def _config(home):
    path = home / "config.yaml"
    return yaml.safe_load(path.read_text()) if path.exists() else {}


def test_routes_get_reports_both_routes_and_no_key(home, connect):
    reply = _call("gemini.routes.get")["result"]
    agy, api = reply["antigravity"], reply["gemini_api"]
    assert agy["labels"] == ["subscription", "experimental"] and agy["idle_timeout_seconds"] == 1800
    assert api["labels"] == ["metered"] and api["enabled"] is False and api["available"] is False
    assert api["unavailable_reason"] == "Turn on the Gemini API in Settings"
    assert api["key_ref"] == gemini_route.DEFAULT_KEY_REF and api["key_state"] == "unknown"
    assert api["models"] == ["gemini-4-hydrogen", "gemini-4-neon", "gemini-4-carbon"]
    assert api["default_model"] == "gemini-4-neon"
    assert api["allow"] == {"chat": True, "delegation": False, "background": False}  # GR13a defaults
    assert api["budget"]["monthly_usd"] == 40.0 and api["budget"]["spent_usd"] == 0.0
    assert api["budget"]["at_limit"] == "stop" and api["budget"]["fallback_provider"] == "antigravity"
    assert connect.key not in json.dumps(reply)
    assert connect.item_reads == 0  # reading the state never reads the key


def test_routes_set_writes_settings_and_turns_the_route_on(home):
    reply = _call("gemini.routes.set", {
        "gemini_api": {"enabled": True, "monthly_usd": 25, "at_limit": "fallback", "default_model": "gemini-4-carbon",
                       "fallback_model": {"provider": "antigravity", "model": "gemini-4-hydrogen"}},
        "antigravity": {"idle_timeout_seconds": 900, "default_model": "gemini-4-neon"}})
    api = reply["result"]["gemini_api"]
    assert api["enabled"] is True and api["available"] is True and api["default_model"] == "gemini-4-carbon"
    assert api["budget"]["monthly_usd"] == 25.0 and api["budget"]["at_limit"] == "fallback"
    assert reply["result"]["antigravity"]["idle_timeout_seconds"] == 900
    providers = _config(home)["providers"]
    assert providers["gemini"] == {"enabled": True, "default_model": "gemini-4-carbon", "budget": {
        "monthly_usd": 25.0, "at_limit": "fallback", "fallback_model": {"provider": "antigravity", "model": "gemini-4-hydrogen"}}}
    assert providers["antigravity"] == {"idle_timeout_seconds": 900, "default_model": "gemini-4-neon"}


@pytest.mark.parametrize("params", [
    {"gemini_api": {"api_key": "AIzaPastedKeyThatMustNeverBeStored00000"}},
    {"api_key": "AIzaPastedKeyThatMustNeverBeStored00000"},
    {"gemini_api": {"key_ref": "AIzaPastedKeyThatMustNeverBeStored00000"}},
    {"gemini_api": {"key_ref": "not-a-reference"}},
])
def test_routes_set_refuses_a_key_value(home, params):
    reply = _call("gemini.routes.set", params)
    assert "error" in reply and reply["error"]["code"] in (4000, 4002)
    assert not (home / "config.yaml").exists() or "AIzaPasted" not in (home / "config.yaml").read_text()


def test_routes_set_refuses_to_turn_on_without_a_reference(home):
    reply = _call("gemini.routes.set", {"gemini_api": {"enabled": True, "key_ref": ""}})
    assert reply["error"]["code"] == 4002
    assert "1Password reference" in reply["error"]["message"]
    assert not (home / "config.yaml").exists()


def test_key_test_reads_through_connect_and_answers_without_the_key(home, connect, google_models):
    reply = _call("gemini.key.test")["result"]
    assert reply == {"ok": True, "state": "works", "message": "Key works",
                     "models": {"gemini-4-hydrogen": True, "gemini-4-neon": True, "gemini-4-carbon": False}}
    assert google_models == [connect.key]  # the key went to Google only, as a header
    api = _call("gemini.routes.get")["result"]["gemini_api"]
    assert api["key_state"] == "works" and api["listed_models"] == ["gemini-4-hydrogen", "gemini-4-neon"]


def test_key_test_reports_a_refused_key(home, connect, monkeypatch):
    import hermes_cli.gemini_routes as routes
    refusing = httpx.Client(transport=httpx.MockTransport(lambda r: httpx.Response(
        400, json={"error": {"code": 400, "status": "INVALID_ARGUMENT", "message": "API key not valid."}})))
    real = routes._list_model_ids
    monkeypatch.setattr(routes, "_list_model_ids", lambda key, *, base_url, http: real(key, base_url=base_url, http=refusing))
    reply = _call("gemini.key.test")["result"]
    assert reply["ok"] is False and reply["state"] == "refused"
    assert reply["message"] == "The Gemini API key from 1Password was refused"


def test_usage_get_reports_this_month(home):
    from agent.gemini_ledger import record_call
    record_call(session_id="s1", kind="chat", model="gemini-4-neon", input_tokens=10, cached_tokens=2,
                output_tokens=3, thinking_tokens=1, estimated_cost_usd=0.5, cost_source="test")
    usage = _call("gemini.usage.get")["result"]
    assert usage["totals"]["calls"] == 1 and usage["totals"]["spent_usd"] == 0.5
    assert usage["by_session"][0]["session_id"] == "s1" and len(usage["by_day"]) == 1


def test_the_dashboard_mirror_has_the_same_shapes_and_refuses_a_key(home, connect, google_models):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from hermes_cli.web_routers import gemini as gemini_routes
    app = FastAPI()
    app.include_router(gemini_routes.router)
    client = TestClient(app)

    got = client.get("/api/gemini/routes").json()
    assert set(got) == {"antigravity", "gemini_api", "google_ai_ultra"} and got["gemini_api"]["enabled"] is False
    refused = client.put("/api/gemini/routes", json={"gemini_api": {"key_ref": "AIzaPastedKeyThatMustNeverBeStored00000"}})
    assert refused.status_code == 400
    ok = client.put("/api/gemini/routes", json={"gemini_api": {"enabled": True}})
    assert ok.status_code == 200 and ok.json()["gemini_api"]["enabled"] is True
    assert _config(home)["providers"]["gemini"]["enabled"] is True
    tested = client.post("/api/gemini/key/test").json()
    assert tested["message"] == "Key works"
    assert client.get("/api/gemini/usage").json()["totals"]["calls"] == 0
    for body in (got, ok.json(), tested):
        assert connect.key not in json.dumps(body)


def test_routes_set_writes_the_allow_switches(home):
    reply = _call("gemini.routes.set", {"gemini_api": {"allow": {"delegation": True, "chat": False}}})
    assert reply["result"]["gemini_api"]["allow"] == {"chat": False, "delegation": True, "background": False}
    assert _config(home)["providers"]["gemini"]["allow"] == {"delegation": True, "chat": False}
    for bad in ({"allow": {"everywhere": True}}, {"allow": {"chat": "yes"}}):
        refused = _call("gemini.routes.set", {"gemini_api": bad})
        assert "error" in refused and refused["error"]["code"] in (4000, 4002)


def test_the_dashboard_mirror_writes_the_allow_switches(home):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from hermes_cli.web_routers import gemini as gemini_routes
    app = FastAPI()
    app.include_router(gemini_routes.router)
    client = TestClient(app)
    ok = client.put("/api/gemini/routes", json={"gemini_api": {"allow": {"background": True}}})
    assert ok.status_code == 200
    assert ok.json()["gemini_api"]["allow"] == {"chat": True, "delegation": False, "background": True}
    assert client.put("/api/gemini/routes", json={"gemini_api": {"allow": {"background": 1}}}).status_code == 400
