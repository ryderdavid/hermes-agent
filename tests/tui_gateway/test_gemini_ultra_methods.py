"""``gemini.ultra.signin.start`` / ``gemini.ultra.signin.complete`` / ``gemini.ultra.signout``, the
``google_ai_ultra`` block of ``gemini.routes.get``, and their ``/api/gemini/ultra/...`` mirror
(spec: google-ai-ultra). Results match the wire contracts; no result or error carries a token, a
code or key material. Google and the Nous Portal are fakes; nothing leaves the machine.
"""

from __future__ import annotations

import json

import pytest

import hermes_cli.google_ai_ultra as ultra
from tests.agent.test_gemini_route import no_network  # an autouse fixture
from tests.plugins.model_providers import _google_ai_ultra_fakes as fakes
from tui_gateway.contracts.gemini import GeminiRoutesResult, GeminiUltraSigninStartResult
from tui_gateway.contracts.registry import METHODS


@pytest.fixture
def home(tmp_path, monkeypatch):
    from agent import gemini_route
    from tui_gateway import server
    home = tmp_path / "hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setattr(server, "_hermes_home", home)
    server._drop_cfg_cache()
    gemini_route.clear_keys()
    gemini_route._state_cache.clear()
    yield home
    ultra._cancel(str(home))
    fakes.plugin("fork").clear_pause()
    gemini_route.clear_keys()
    gemini_route._state_cache.clear()
    from hermes_state_registry import close_all
    close_all()


@pytest.fixture
def google(home, monkeypatch):
    return fakes.install(monkeypatch, home, enabled=True)


def _call(method, params=None):
    from tui_gateway import server
    return server.handle_request({"jsonrpc": "2.0", "id": 7, "method": method, "params": params or {}})


def test_the_methods_are_declared_with_wire_contracts():
    assert {"gemini.ultra.signin.start", "gemini.ultra.signin.complete", "gemini.ultra.signout"} <= set(METHODS)


def test_routes_get_reports_the_route_as_installed_and_off_by_default(home):
    reply = _call("gemini.routes.get")["result"]
    GeminiRoutesResult.model_validate(reply)
    section = reply["google_ai_ultra"]
    assert section["installed"] is True and section["unavailable_reason"] == "off" and section["signed_in"] is False
    assert section["labels"] == ["subscription"] and section["pilot_ends"] == "2027-01-09"
    assert len(section["models"]) == 5 and section["default_model"] == "gemini-4-hydrogen"
    # The fork's two existing routes answer as before.
    assert reply["antigravity"]["labels"] == ["subscription", "experimental"]
    assert reply["gemini_api"]["labels"] == ["metered"] and reply["gemini_api"]["enabled"] is False


def test_while_off_the_methods_answer_with_reason_off(home, monkeypatch):
    google = fakes.install(monkeypatch, home, enabled=False)
    for method, params in (("gemini.ultra.signin.start", {}),
                           ("gemini.ultra.signin.complete", {"callback_url": "http://127.0.0.1:1/x?code=a&state=b"}),
                           ("gemini.ultra.signout", {"revoke": True})):
        error = _call(method, params)["error"]
        assert error["code"] == 5410 and error["data"] == {"reason": "off"}
        assert "google_ai_ultra.enabled" in error["message"]
    assert "result" in _call("gemini.ultra.signout", {})       # a local sign-out still answers
    assert google.gets == [] and google.posts == []


def test_sign_in_and_sign_out_over_rpc(google, caplog):
    with caplog.at_level("DEBUG"):
        started = _call("gemini.ultra.signin.start")["result"]
        GeminiUltraSigninStartResult.model_validate(started)
        wrong = _call("gemini.ultra.signin.complete", {"callback_url": google.callback_url(started, state="wrong")})
        assert wrong["error"]["code"] == 4002 and wrong["error"]["data"] == {"reason": "state_mismatch"}

        started = _call("gemini.ultra.signin.start")["result"]
        done = _call("gemini.ultra.signin.complete", {"callback_url": google.callback_url(started)})["result"]
        GeminiRoutesResult.model_validate(done)
        assert done["google_ai_ultra"]["signed_in"] is True and done["google_ai_ultra"]["email"] == fakes.FAKE_EMAIL
        assert _call("gemini.routes.get")["result"]["google_ai_ultra"]["signed_in"] is True

        bad = _call("gemini.ultra.signout", {"revoke": "yes"})
        assert bad["error"]["code"] == 4002
        out = _call("gemini.ultra.signout", {"revoke": True})["result"]
        GeminiRoutesResult.model_validate(out)
        assert out["google_ai_ultra"]["signed_in"] is False and google.revoked == [fakes.FAKE_REFRESH]
    seen = json.dumps([started, wrong, done, out]) + caplog.text
    for secret in google.secrets_seen():
        assert secret not in seen


def test_complete_without_a_waiting_sign_in_or_a_url_is_a_bad_request(google):
    missing = _call("gemini.ultra.signin.complete", {})
    assert missing["error"]["code"] == 4002 and missing["error"]["data"] == {"reason": "invalid_callback_url"}
    none = _call("gemini.ultra.signin.complete", {"callback_url": "http://127.0.0.1:1/oauth2callback?code=x&state=y"})
    assert none["error"]["code"] == 4002 and none["error"]["data"] == {"reason": "no_session"}


def test_the_dashboard_mirror_has_the_same_shapes(google):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from hermes_cli.web_routers import gemini as gemini_routes
    app = FastAPI()
    app.include_router(gemini_routes.router)
    client = TestClient(app)

    assert client.get("/api/gemini/routes").json()["google_ai_ultra"]["unavailable_reason"] is None
    started = client.post("/api/gemini/ultra/signin/start").json()
    GeminiUltraSigninStartResult.model_validate(started)
    refused = client.post("/api/gemini/ultra/signin/complete",
                          json={"callback_url": google.callback_url(started, state="wrong")})
    assert refused.status_code == 400 and refused.json()["detail"]["reason"] == "state_mismatch"
    started = client.post("/api/gemini/ultra/signin/start").json()
    done = client.post("/api/gemini/ultra/signin/complete", json={"callback_url": google.callback_url(started)})
    assert done.status_code == 200 and done.json()["google_ai_ultra"]["signed_in"] is True
    GeminiRoutesResult.model_validate(done.json())
    assert client.post("/api/gemini/ultra/signout", json={"revoke": "yes"}).status_code == 400
    out = client.post("/api/gemini/ultra/signout", json={"revoke": False})
    assert out.status_code == 200 and out.json()["google_ai_ultra"]["signed_in"] is False and google.revoked == []


def test_the_dashboard_mirror_refuses_while_off(home, monkeypatch):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from hermes_cli.web_routers import gemini as gemini_routes
    fakes.install(monkeypatch, home, enabled=False)
    app = FastAPI()
    app.include_router(gemini_routes.router)
    refused = TestClient(app).post("/api/gemini/ultra/signin/start")
    assert refused.status_code == 403 and refused.json()["detail"]["reason"] == "off"
