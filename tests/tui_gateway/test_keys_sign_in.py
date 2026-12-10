"""``keys.sign_in`` (spec keys-settings task 2.4): an ``oauth:<server>`` slot starts the existing MCP
OAuth flow (``tui_gateway/mcp_oauth_sessions.py``) and answers with the authorization URL without
waiting for the browser; the flow's callback finishes, then the status is recorded and only that
server reconnects.

The OAuth worker is a fake that publishes a URL and waits for a callback; no loopback listener is
bound, no provider is contacted. Every response and log record is scanned for the fake token.
Nothing touches ~/.hermes or a live gateway.
"""

from __future__ import annotations

import asyncio
import logging
import threading
import types
from urllib.parse import parse_qs, urlparse

import hermes_yaml as yaml
import pytest

from agent import credential_sign_in, credential_slots, credential_status
from tests.tui_gateway.test_keys_methods import assert_no_secret, assert_no_secret_in_logs
from tui_gateway import mcp_oauth_sessions as sessions

SECRETS = {"TOKEN": "oa7t0k3n9q2w4e6r8tYUIO", "LINEAR_API_KEY": "ln5k3y7u9i1o3p5a7sDFGH"}
AUTH_URL = "https://auth.notion.test/authorize?client_id=hermes&state={n}&code_challenge=x"


@pytest.fixture
def env(tmp_path, monkeypatch, caplog):
    from tui_gateway import server
    caplog.set_level(logging.DEBUG)
    home = tmp_path / "hermes"
    home.mkdir()
    (home / "config.yaml").write_text(yaml.safe_dump({"mcp_servers": {
        "notion": {"url": "https://mcp.notion.test/mcp", "auth": "oauth"},
        "linear": {"url": "https://mcp.linear.test/mcp", "headers": {"Authorization": "Bearer ${LINEAR_API_KEY}"}},
    }}))
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setattr(server, "_hermes_home", home)
    server._drop_cfg_cache()
    credential_status.clear_memory()
    state = types.SimpleNamespace(home=home, signed_in=False, flows=[], done=threading.Event(),
                                  reconnected=[], fail_before_url=None, url=AUTH_URL)

    def worker(hermes_home, server_name, cfg, reconnect_live, *, flow, on_done=None, **_kw):
        """Stands in for ``run_worker``: discovery publishes the URL, the callback carries a code,
        the "token exchange" stores a token the handler must never see."""
        state.flows.append(flow)
        try:
            if state.fail_before_url:
                raise RuntimeError(state.fail_before_url)
            asyncio.run(flow.publish_authorization_url(state.url.format(n=len(state.flows))))
            code, _st, _iss = asyncio.run(flow.wait_for_callback(timeout=10))
            if code != "good":
                raise RuntimeError(f"token endpoint refused {SECRETS['TOKEN']}")
            state.signed_in = True
            flow.mark_approved()
        except Exception as exc:
            flow.mark_error(str(exc))
        finally:
            flow.mark_worker_done()
            if on_done is not None:
                on_done()
            state.done.set()

    def receiver(flow, cfg, client_redirect_uri=None, *, external_redirect_uri=None):
        flow.redirect_uri = external_redirect_uri or "http://127.0.0.1:49999/callback"

    monkeypatch.setattr(sessions, "run_worker", worker)
    monkeypatch.setattr(sessions, "choose_callback_receiver", receiver)
    monkeypatch.setattr(credential_slots, "_oauth_signed_in", lambda server, home: state.signed_in)
    monkeypatch.setattr(credential_sign_in, "_reconnect", state.reconnected.append)
    from agent import secret_scope
    monkeypatch.setattr(secret_scope, "_is_process_home", lambda home: True)
    yield state
    for flow in state.flows:
        flow.mark_error("test teardown", cancelled=True)
    assert all(f.worker_done for f in state.flows) or state.done.wait(5)
    with sessions._sessions_lock:
        sessions._sessions.clear()
    assert_no_secret_in_logs(caplog.records, SECRETS)
    credential_status.clear_memory()
    server._drop_cfg_cache()


def _call(method, params=None):
    from tui_gateway import server
    reply = server.handle_request({"jsonrpc": "2.0", "id": 7, "method": method, "params": params or {}})
    assert_no_secret(reply, SECRETS)
    return reply


def _browser_redirect(flow, url, code="good"):
    """What the loopback listener does with the provider's redirect."""
    flow.deliver_callback(code=code, state=parse_qs(urlparse(url).query)["state"][0], error=None)


def test_sign_in_returns_the_url_before_the_browser_step_then_records_and_reconnects(env):
    reply = _call("keys.sign_in", {"id": "oauth:notion"})
    assert set(reply["result"]) == {"url"}
    url = reply["result"]["url"]
    assert urlparse(url).scheme == "https" and url == AUTH_URL.format(n=1)
    flow = env.flows[0]
    assert not flow.worker_done  # the RPC answered while the flow still waits on the browser
    assert _call("keys.get", {"id": "oauth:notion"})["result"]["slot"]["status"] == "needs_sign_in"
    assert env.reconnected == []

    _browser_redirect(flow, url)
    assert env.done.wait(5)
    slot = _call("keys.get", {"id": "oauth:notion"})["result"]["slot"]
    assert slot["status"] == "working"
    assert slot["last_checked"] is not None and slot["last_error_class"] is None
    assert env.reconnected == ["notion"]  # only that server


def test_sign_in_clears_an_earlier_oauth_failure(env):
    env.signed_in = True
    credential_status.record_auth_failure("mcp_server:notion", "oauth", checked=True, home=env.home)
    assert _call("keys.get", {"id": "oauth:notion"})["result"]["slot"]["status"] == "needs_sign_in"
    url = _call("keys.sign_in", {"id": "oauth:notion"})["result"]["url"]
    _browser_redirect(env.flows[0], url)
    assert env.done.wait(5)
    assert _call("keys.get", {"id": "oauth:notion"})["result"]["slot"]["status"] == "working"


def test_a_second_tap_reopens_the_waiting_flow(env):
    first = _call("keys.sign_in", {"id": "oauth:notion"})["result"]["url"]
    second = _call("keys.sign_in", {"id": "oauth:notion"})["result"]["url"]
    assert second == first
    assert len(env.flows) == 1


def test_a_refused_callback_records_nothing_and_does_not_reconnect(env):
    url = _call("keys.sign_in", {"id": "oauth:notion"})["result"]["url"]
    _browser_redirect(env.flows[0], url, code="bad")
    assert env.done.wait(5)
    slot = _call("keys.get", {"id": "oauth:notion"})["result"]["slot"]
    assert slot["status"] == "needs_sign_in" and slot["last_checked"] is None
    assert env.reconnected == []


def test_another_profile_records_but_does_not_reconnect_the_live_server(env, monkeypatch):
    from agent import secret_scope
    monkeypatch.setattr(secret_scope, "_is_process_home", lambda home: False)
    url = _call("keys.sign_in", {"id": "oauth:notion"})["result"]["url"]
    _browser_redirect(env.flows[0], url)
    assert env.done.wait(5)
    assert _call("keys.get", {"id": "oauth:notion"})["result"]["slot"]["status"] == "working"
    assert env.reconnected == []


def test_a_failed_start_answers_with_the_error_class_only(env):
    env.fail_before_url = f"registration refused for {SECRETS['TOKEN']}"
    reply = _call("keys.sign_in", {"id": "oauth:notion"})
    assert reply["error"]["code"] == 5420
    assert reply["error"]["data"] == {"reason": "sign_in_failed"}
    assert "registration" not in reply["error"]["message"]


def test_a_non_web_authorization_url_is_refused(env):
    env.url = "javascript:alert(1)//?state={n}"
    reply = _call("keys.sign_in", {"id": "oauth:notion"})
    assert reply["error"]["code"] == 4420
    assert reply["error"]["data"] == {"reason": "bad_url"}


def test_a_key_slot_is_not_a_sign_in(env):
    reply = _call("keys.sign_in", {"id": "LINEAR_API_KEY"})
    assert reply["error"]["code"] == 4420
    assert reply["error"]["data"] == {"reason": "not_a_sign_in"}
    assert env.flows == []


def test_unknown_id(env):
    assert _call("keys.sign_in", {"id": "oauth:nope"})["error"]["code"] == 4004
    assert env.flows == []


# --- keys.oauth_callback_base (hermes-agent-m6e.5): the redirect the phone's browser can reach ----

BASE = "https://mac.tailnet.test:8454"


def _set_config(env, **extra):
    from tui_gateway import server
    cfg = yaml.safe_load((env.home / "config.yaml").read_text())
    cfg.update(extra)
    (env.home / "config.yaml").write_text(yaml.safe_dump(cfg))
    server._drop_cfg_cache()


def _dashboard_callback(query: str):
    """The provider's redirect landing on the dashboard route (unauthenticated, as in production)."""
    from starlette.testclient import TestClient
    from hermes_cli import web_server
    response = TestClient(web_server.app).get(f"/api/mcp/oauth/callback/notion?{query}")
    assert_no_secret({"status": response.status_code, "body": response.text}, SECRETS)
    return response


@pytest.fixture
def real_receiver(monkeypatch):
    """The real receiver choice: an external redirect or a pinned registration binds no listener."""
    from tools.connectors import mcp_oauth
    monkeypatch.setattr(sessions, "choose_callback_receiver", mcp_oauth.choose_callback_receiver)


def test_callback_base_routes_the_redirect_through_the_dashboard_and_finishes(env, real_receiver):
    _set_config(env, keys={"oauth_callback_base": BASE + "/"})
    url = _call("keys.sign_in", {"id": "oauth:notion"})["result"]["url"]
    flow = env.flows[0]
    assert flow.redirect_uri == f"{BASE}/api/mcp/oauth/callback/notion"
    with sessions._sessions_lock:
        assert all(rec["httpd"] is None for rec in sessions._sessions.values())  # no loopback listener
    state = parse_qs(urlparse(url).query)["state"][0]

    assert _dashboard_callback(f"code=good&state=wrong-{state}").status_code == 404
    assert not flow.worker_done  # a wrong state is ignored; the flow still waits

    response = _dashboard_callback(f"code=good&state={state}")
    assert response.status_code == 200 and "Authorization received" in response.text
    assert env.done.wait(5)
    assert _call("keys.get", {"id": "oauth:notion"})["result"]["slot"]["status"] == "working"
    assert env.reconnected == ["notion"]
    assert _dashboard_callback(f"code=good&state={state}").status_code == 404  # no replay


def test_a_loopback_flow_cannot_be_completed_through_the_dashboard(env):
    url = _call("keys.sign_in", {"id": "oauth:notion"})["result"]["url"]
    assert env.flows[0].redirect_uri == "http://127.0.0.1:49999/callback"
    state = parse_qs(urlparse(url).query)["state"][0]
    assert _dashboard_callback(f"code=good&state={state}").status_code == 404
    assert not env.flows[0].worker_done


def test_an_expired_external_flow_is_not_found(env, real_receiver):
    _set_config(env, keys={"oauth_callback_base": BASE})
    url = _call("keys.sign_in", {"id": "oauth:notion"})["result"]["url"]
    with sessions._sessions_lock:
        for rec in sessions._sessions.values():
            rec["created_at"] -= sessions._SESSION_TTL_SECONDS + 1
    state = parse_qs(urlparse(url).query)["state"][0]
    assert _dashboard_callback(f"code=good&state={state}").status_code == 404


def test_a_pinned_loopback_registration_keeps_its_redirect(env, real_receiver):
    cfg = yaml.safe_load((env.home / "config.yaml").read_text())
    cfg["mcp_servers"]["notion"]["oauth"] = {"client_id": "pinned", "redirect_port": 48123}
    cfg["keys"] = {"oauth_callback_base": BASE}
    (env.home / "config.yaml").write_text(yaml.safe_dump(cfg))
    from tui_gateway import server
    server._drop_cfg_cache()
    url = _call("keys.sign_in", {"id": "oauth:notion"})["result"]["url"]
    assert env.flows[0].redirect_uri == "http://127.0.0.1:48123/callback"
    state = parse_qs(urlparse(url).query)["state"][0]
    assert _dashboard_callback(f"code=good&state={state}").status_code == 404


@pytest.mark.parametrize("base", [
    "http://mac.tailnet.test:8454", "https://user:pw@mac.tailnet.test", "https://mac.tailnet.test/?a=1",
    "https://mac.tailnet.test/#x", "ftp://mac.tailnet.test", "mac.tailnet.test", "https://", 8454])
def test_an_unusable_callback_base_is_refused_before_any_flow(env, base):
    _set_config(env, keys={"oauth_callback_base": base})
    reply = _call("keys.sign_in", {"id": "oauth:notion"})
    assert reply["error"]["code"] == 4420
    assert reply["error"]["data"] == {"reason": "bad_callback_base"}
    assert env.flows == []


@pytest.mark.parametrize("base", ["", "   ", None])
def test_an_empty_callback_base_keeps_the_loopback_redirect(env, base):
    _set_config(env, keys={"oauth_callback_base": base})
    _call("keys.sign_in", {"id": "oauth:notion"})
    assert env.flows[0].redirect_uri == "http://127.0.0.1:49999/callback"


def test_callback_redirect_uri_shapes():
    f = credential_sign_in.callback_redirect_uri
    assert f(None, "notion") is None
    assert f("https://h.test:8454/", "notion") == "https://h.test:8454/api/mcp/oauth/callback/notion"
    assert f("https://h.test/hermes", "a/b c") == "https://h.test/hermes/api/mcp/oauth/callback/a%2Fb%20c"
    assert f("http://127.0.0.1:9119", "notion") == "http://127.0.0.1:9119/api/mcp/oauth/callback/notion"


def test_the_config_key_is_settable():
    from hermes_cli.config import _validate_config_key
    assert _validate_config_key("keys.oauth_callback_base") == (True, None)
