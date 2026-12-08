"""Route B, the metered Gemini API (spec: gemini-chat-routes GR13-GR15).

No real Gemini API or 1Password call is ever made: Google is an ``httpx.MockTransport``, Connect is a
fake server on 127.0.0.1, and every other outgoing socket is refused by the ``no_network`` fixture.
"""

from __future__ import annotations

import json
import logging
import socket
import threading
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import parse_qs, urlparse

import httpx
import pytest

from agent import gemini_route
from agent.gemini_route import GeminiBudgetReached, GeminiRouteUnavailable

VAULT_ID = "alpjhqflamutqf2qksgdvhi54a"
ITEM_ID = "7apjfc757oroqoifpcjznlneau"
CONNECT_TOKEN = "connect-test-token"
BASE = "https://generativelanguage.googleapis.com/v1beta"


# ── fixtures ──────────────────────────────────────────────────────────────────────────────────

@pytest.fixture(autouse=True)
def no_network(monkeypatch):
    """Refuse every outgoing connection that is not loopback (the fake Connect server)."""
    real_connect = socket.socket.connect

    def guarded(self, address):
        host = address[0] if isinstance(address, tuple) else address
        if host not in ("127.0.0.1", "::1", "localhost"):
            raise AssertionError(f"test made an outgoing connection to {address!r}")
        return real_connect(self, address)

    monkeypatch.setattr(socket.socket, "connect", guarded)


@pytest.fixture(autouse=True)
def isolated_home(tmp_path, monkeypatch):
    home = tmp_path / "hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    for var in ("GEMINI_API_KEY", "GOOGLE_API_KEY", "OP_CONNECT_HOST", "OP_CONNECT_TOKEN"):
        monkeypatch.delenv(var, raising=False)
    gemini_route.clear_keys()
    gemini_route._state_cache.clear()
    yield home
    gemini_route.clear_keys()
    gemini_route._state_cache.clear()
    from hermes_state_registry import close_all
    close_all()


def _route_cfg(**gemini):
    return {"providers": {"gemini": gemini}}


@pytest.fixture
def route_config(monkeypatch):
    """Set the effective config the route reads (``providers.gemini``)."""
    holder = {"cfg": {}}

    def set_cfg(**gemini):
        holder["cfg"] = _route_cfg(**gemini)

    monkeypatch.setattr(gemini_route, "_load_config", lambda: holder["cfg"])
    return set_cfg


class FakeConnect:
    """A 1Password Connect server on 127.0.0.1 serving one vault, one item and one field."""

    def __init__(self, key: str):
        self.key = key
        self.item_reads = 0
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def _send(self, status, body):
                data = json.dumps(body).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def do_GET(self):
                if self.headers.get("Authorization") != f"Bearer {CONNECT_TOKEN}":
                    return self._send(401, {"message": "unauthorized"})
                url = urlparse(self.path)
                query = parse_qs(url.query)
                if url.path == "/v1/vaults":
                    ok = query.get("filter") == ['name eq "HomeAgentic"']
                    return self._send(200, [{"id": VAULT_ID, "name": "HomeAgentic"}] if ok else [])
                if url.path == f"/v1/vaults/{VAULT_ID}":
                    return self._send(200, {"id": VAULT_ID, "name": "HomeAgentic"})
                if url.path == f"/v1/vaults/{VAULT_ID}/items/{ITEM_ID}":
                    outer.item_reads += 1
                    return self._send(200, {"id": ITEM_ID, "title": "Gemini API - HomeAgentic", "fields": [
                        {"id": "notesPlain", "label": "notesPlain", "value": ""},
                        {"id": "credential", "label": "credential", "type": "CONCEALED", "value": outer.key}]})
                return self._send(404, {"message": "not found"})

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self):
        self.server.shutdown()
        self.server.server_close()


@pytest.fixture
def connect(monkeypatch):
    server = FakeConnect(key=f"gemini-test-key-{uuid.uuid4().hex}")
    monkeypatch.setenv("OP_CONNECT_HOST", server.url)
    monkeypatch.setenv("OP_CONNECT_TOKEN", CONNECT_TOKEN)
    yield server
    server.close()


class FakeGemini:
    """``generateContent`` / ``streamGenerateContent`` over a MockTransport, counting requests."""

    def __init__(self, connect: FakeConnect | None = None, usage=None):
        self.connect = connect
        self.requests: list[httpx.Request] = []
        self.usage = usage or {"promptTokenCount": 1000, "cachedContentTokenCount": 200,
                               "candidatesTokenCount": 300, "thoughtsTokenCount": 100, "totalTokenCount": 1400}

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if self.connect is not None and request.headers.get("x-goog-api-key") != self.connect.key:
            return httpx.Response(401, json={"error": {"code": 401, "status": "UNAUTHENTICATED", "message": "bad key"}})
        body = {"candidates": [{"content": {"role": "model", "parts": [{"text": "hi"}]}, "finishReason": "STOP"}],
                "usageMetadata": self.usage}
        if ":streamGenerateContent" in str(request.url):
            return httpx.Response(200, text=f"data: {json.dumps(body)}\n\n", headers={"Content-Type": "text/event-stream"})
        return httpx.Response(200, json=body)

    def client(self, context=None):
        from agent.gemini_metered_client import MeteredGeminiClient
        return MeteredGeminiClient(base_url=BASE, http_client=httpx.Client(transport=httpx.MockTransport(self.handler)),
                                   context=context or (lambda: ("sess-1", "chat")))


def _ask(client, *, stream=False):
    result = client.chat.completions.create(model="gemini-4-neon", messages=[{"role": "user", "content": "hello"}],
                                            stream=stream)
    return list(result) if stream else result


def _seed_spend(usd: float, month: str | None = None):
    from agent.gemini_ledger import month_key, record_call
    if month is None:
        record_call(session_id="old", kind="chat", model="gemini-4-neon", input_tokens=0, cached_tokens=0,
                    output_tokens=0, thinking_tokens=0, estimated_cost_usd=usd, cost_source="test")
    else:
        from unittest.mock import patch
        with patch("agent.gemini_ledger.month_key", return_value=month):
            record_call(session_id="old", kind="chat", model="gemini-4-neon", input_tokens=0, cached_tokens=0,
                        output_tokens=0, thinking_tokens=0, estimated_cost_usd=usd, cost_source="test")
    assert month_key()


# ── 5.1 opt-in gate ───────────────────────────────────────────────────────────────────────────

def test_route_is_off_by_default_and_an_env_key_does_not_turn_it_on(monkeypatch, route_config):
    route_config()  # no providers.gemini block at all
    monkeypatch.setenv("GEMINI_API_KEY", "AIzaEnvironmentKeyThatMustNotBeUsed000000")
    monkeypatch.setenv("GOOGLE_API_KEY", "AIzaEnvironmentKeyThatMustNotBeUsed111111")
    assert gemini_route.settings()["enabled"] is False
    assert gemini_route.unavailable_reason() == "Turn on the Gemini API in Settings"

    from hermes_cli.auth import resolve_api_key_provider_credentials
    assert resolve_api_key_provider_credentials("gemini")["api_key"] == ""

    from hermes_cli.runtime_provider import resolve_runtime_provider
    for name in ("gemini", "google", "google-ai-studio"):
        with pytest.raises(GeminiRouteUnavailable, match="Turn on the Gemini API in Settings"):
            resolve_runtime_provider(requested=name, target_model="gemini-4-neon")


def test_auto_never_selects_the_route_while_off_and_falls_through(monkeypatch, route_config):
    route_config(enabled=False)
    monkeypatch.setenv("GEMINI_API_KEY", "AIzaEnvironmentKeyThatMustNotBeUsed000000")
    from hermes_cli.auth import AuthError, resolve_provider
    with pytest.raises(AuthError) as refused:
        resolve_provider("auto")
    assert refused.value.code == "no_provider_configured"
    monkeypatch.setenv("DEEPSEEK_API_KEY", "test-deepseek-key")
    assert resolve_provider("auto") == "deepseek"


def test_auto_counts_the_route_as_configured_when_on_with_a_reference(monkeypatch, route_config):
    """A metered route is never auto-selected, even on with a 1Password reference (orchestrator
    decision 2026-12-08): auto skips gemini, while naming it explicitly still works."""
    route_config(enabled=True, key_ref=gemini_route.DEFAULT_KEY_REF)
    monkeypatch.setenv("GEMINI_API_KEY", "AIzaEnvironmentKeyThatMustNotBeUsed000000")
    from hermes_cli.auth import AuthError, resolve_provider
    from hermes_cli.runtime_provider import resolve_runtime_provider
    with pytest.raises(AuthError) as refused:
        resolve_provider("auto")
    assert refused.value.code == "no_provider_configured"
    monkeypatch.setenv("DEEPSEEK_API_KEY", "test-deepseek-key")
    assert resolve_provider("auto") == "deepseek"
    assert resolve_runtime_provider(requested=None)["provider"] == "deepseek"

    assert resolve_provider("gemini") == "gemini"
    runtime = resolve_runtime_provider(requested="gemini", target_model="gemini-4-neon")
    assert runtime["provider"] == "gemini"
    assert runtime["api_key"] == gemini_route.ROUTE_KEY_PLACEHOLDER


def test_auxiliary_auto_never_discovers_the_route_while_on(monkeypatch, route_config, connect):
    """Auxiliary "auto" with a non-gemini main model: the api-key discovery skips route B even while it
    is on (and the env holds a Gemini key); an explicit auxiliary provider "gemini" resolves once
    background use is allowed."""
    route_config(enabled=True, key_ref=gemini_route.DEFAULT_KEY_REF)
    monkeypatch.setenv("GEMINI_API_KEY", "AIzaEnvironmentKeyThatMustNotBeUsed000000")
    from agent import auxiliary_client
    from agent.gemini_metered_client import MeteredGeminiClient
    client, _model = auxiliary_client._resolve_api_key_provider()
    assert not isinstance(client, MeteredGeminiClient)
    assert getattr(client, "_hermes_aux_backend_provider", None) != "gemini"
    client, _model = auxiliary_client.resolve_provider_client(
        "auto", main_runtime={"provider": "openrouter", "model": "x/y", "base_url": "", "api_key": ""})
    assert not isinstance(client, MeteredGeminiClient)
    route_config(enabled=True, key_ref=gemini_route.DEFAULT_KEY_REF, allow={"background": True})
    explicit, _model = auxiliary_client.resolve_provider_client("gemini", model="gemini-4-neon")
    assert isinstance(explicit, MeteredGeminiClient)  # named explicitly, and background use allowed


def test_picker_row_is_unavailable_with_its_reason_while_off(monkeypatch, route_config):
    route_config(enabled=False)
    monkeypatch.setenv("GEMINI_API_KEY", "AIzaEnvironmentKeyThatMustNotBeUsed000000")
    from hermes_cli.inventory import _with_gemini_route_row
    discovered = [{"slug": "openrouter", "name": "OpenRouter", "models": ["x"]},
                  {"slug": "gemini", "name": "Google AI Studio", "models": ["gemini-3.6-flash"], "authenticated": True}]
    rows = _with_gemini_route_row(discovered, SimpleNamespace(current_provider="openrouter"))
    assert [r["slug"] for r in rows] == ["openrouter", "gemini"]
    row = rows[1]
    assert row["available"] is False and row["authenticated"] is False
    assert row["unavailable_reason"] == "Turn on the Gemini API in Settings"
    assert row["route_labels"] == ["metered"]
    assert row["models"] == ["gemini-4-hydrogen", "gemini-4-neon", "gemini-4-carbon"]
    assert row["unavailable_models"] == row["models"]
    assert set(row["unavailable_model_reasons"].values()) == {"Turn on the Gemini API in Settings"}
    assert "budget" not in row


def test_picker_row_lists_the_gemini_4_models_when_on(route_config):
    route_config(enabled=True)
    row = gemini_route.picker_row("gemini")
    assert row["available"] is True and row["is_current"] is True
    assert row["default_model"] == "gemini-4-neon"
    assert "unavailable_models" not in row
    assert row["budget"] == {"spent_usd": 0.0, "monthly_usd": 40.0, "stopped": False, "warning": False, "estimate": True}


def test_picker_marks_ids_the_api_did_not_list(route_config):
    route_config(enabled=True)
    from agent.gemini_ledger import set_json_state
    set_json_state("listed_models", ["gemini-4-hydrogen", "gemini-4-neon"])
    row = gemini_route.picker_row()
    assert row["unavailable_models"] == ["gemini-4-carbon"]
    assert row["unavailable_model_reasons"] == {"gemini-4-carbon": "The Gemini API does not list this model"}


def test_a_disabled_route_makes_no_call(monkeypatch, route_config):
    route_config(enabled=False)
    monkeypatch.setenv("GEMINI_API_KEY", "AIzaEnvironmentKeyThatMustNotBeUsed000000")
    google = FakeGemini()
    client = google.client()
    with pytest.raises(GeminiRouteUnavailable):
        _ask(client)
    with pytest.raises(GeminiRouteUnavailable):
        _ask(client, stream=True)
    assert google.requests == []

    from agent.gemini_metered_client import make_gemini_client
    with pytest.raises(GeminiRouteUnavailable):
        make_gemini_client(base_url=BASE, api_key="AIzaEnvironmentKeyThatMustNotBeUsed000000")


def test_auxiliary_tasks_never_resolve_to_a_disabled_route(monkeypatch, route_config):
    route_config(enabled=False)
    monkeypatch.setenv("GEMINI_API_KEY", "AIzaEnvironmentKeyThatMustNotBeUsed000000")
    from agent.auxiliary_client import resolve_provider_client
    client, _model = resolve_provider_client("gemini", model="gemini-3.6-flash")
    assert client is None
    client, _model = resolve_provider_client("gemini", model="gemini-3.6-flash",
                                             explicit_api_key="AIzaExplicitKeyThatMustNotBeUsed0000000")
    assert client is None


def test_the_agent_builds_the_metered_client_for_gemini(route_config, connect):
    route_config(enabled=True)
    from agent.agent_runtime_helpers import create_openai_client
    from agent.gemini_metered_client import MeteredGeminiClient
    agent = SimpleNamespace(provider="gemini", model="gemini-4-neon", session_id="s", _delegate_depth=0,
                            _client_log_context=lambda: "test", _build_keepalive_http_client=lambda *a, **k: None)
    client = create_openai_client(agent, {"api_key": gemini_route.ROUTE_KEY_PLACEHOLDER, "base_url": BASE},
                                  reason="test", shared=False)
    try:
        assert isinstance(client, MeteredGeminiClient)
        assert client.api_key == gemini_route.ROUTE_KEY_PLACEHOLDER
    finally:
        client.close()


# ── 5.2 1Password Connect key resolver ────────────────────────────────────────────────────────

def test_turned_on_route_resolves_with_a_placeholder_and_reads_the_key_through_connect(route_config, connect):
    route_config(enabled=True)
    from hermes_cli.runtime_provider import resolve_runtime_provider
    runtime = resolve_runtime_provider(requested="gemini", target_model="gemini-4-neon")
    assert runtime["provider"] == "gemini" and runtime["api_key"] == gemini_route.ROUTE_KEY_PLACEHOLDER
    assert connect.item_reads == 0  # resolution never reads the key

    google = FakeGemini(connect)
    _ask(google.client())
    _ask(google.client())
    assert connect.item_reads == 1  # held in memory after the first read
    assert all(r.headers["x-goog-api-key"] == connect.key for r in google.requests)
    assert gemini_route.key_state() == "works"


def test_a_401_rereads_the_key_once_then_a_second_refusal_makes_the_route_unavailable(route_config, connect):
    route_config(enabled=True)
    google = FakeGemini(connect)
    client = google.client()
    _ask(client)
    connect.key = f"gemini-rotated-key-{uuid.uuid4().hex}"  # rotated in 1Password: one re-read recovers
    _ask(client)
    assert connect.item_reads == 2 and len(google.requests) == 3

    google.connect = None  # Google now refuses every key
    refusing = FakeGemini()
    refusing.handler = lambda request: (refusing.requests.append(request), httpx.Response(
        403, json={"error": {"code": 403, "status": "PERMISSION_DENIED", "message": "denied"}}))[1]
    with pytest.raises(GeminiRouteUnavailable, match="The Gemini API key from 1Password was refused"):
        _ask(refusing.client())
    assert len(refusing.requests) == 2  # the first try and one retry after re-reading
    assert gemini_route.unavailable_reason() == "The Gemini API key from 1Password was refused"
    with pytest.raises(GeminiRouteUnavailable):
        _ask(refusing.client())
    assert len(refusing.requests) == 2


def test_connect_unreachable_is_said_plainly(route_config, monkeypatch):
    route_config(enabled=True)
    monkeypatch.setenv("OP_CONNECT_HOST", "http://127.0.0.1:9")  # nothing listens on the discard port
    monkeypatch.setenv("OP_CONNECT_TOKEN", CONNECT_TOKEN)
    google = FakeGemini()
    with pytest.raises(GeminiRouteUnavailable, match="Cannot reach 1Password Connect"):
        _ask(google.client())
    assert google.requests == []


def test_save_key_is_refused_for_gemini_while_a_reference_is_set(isolated_home, monkeypatch, route_config):
    route_config(enabled=False, key_ref=gemini_route.DEFAULT_KEY_REF)
    from tui_gateway import server
    monkeypatch.setattr(server, "_hermes_home", isolated_home)
    reply = server.handle_request({"jsonrpc": "2.0", "id": 1, "method": "model.save_key",
                                   "params": {"slug": "gemini", "api_key": "AIzaPastedKeyThatMustNotBeSaved000000"}})
    assert reply["error"]["code"] == 4007
    env = isolated_home / ".env"
    assert not env.exists() or "AIzaPastedKey" not in env.read_text()


def test_the_key_is_in_no_file_the_gateway_wrote_nor_in_its_logs(isolated_home, route_config, connect, caplog):
    """Serve calls (plain and streamed, a key rotation, a key test and a settings write), then
    search every file under the Hermes home and the captured log for the key."""
    from hermes_cli.gemini_routes import apply_changes_to_config, run_key_test, routes_payload, usage_payload
    route_config(enabled=True)
    log_file = isolated_home / "logs" / "test-gateway.log"
    log_file.parent.mkdir(parents=True, exist_ok=True)
    handler = logging.FileHandler(log_file)
    handler.setLevel(logging.DEBUG)
    root = logging.getLogger()
    root.addHandler(handler)
    old_level = root.level
    root.setLevel(logging.DEBUG)
    caplog.set_level(logging.DEBUG)
    seen_keys = [connect.key]
    try:
        google = FakeGemini(connect)
        client = google.client()
        _ask(client)
        _ask(client, stream=True)
        connect.key = f"gemini-rotated-key-{uuid.uuid4().hex}"
        seen_keys.append(connect.key)
        _ask(client)
        listing = httpx.Client(transport=httpx.MockTransport(lambda r: httpx.Response(200, json={"models": [
            {"name": "models/gemini-4-neon"}]})))
        test = run_key_test(http=listing)
        apply_changes_to_config({"providers.gemini.budget.monthly_usd": 25.0})
        payloads = json.dumps([test, routes_payload(), usage_payload()])
    finally:
        root.removeHandler(handler)
        handler.close()
        root.setLevel(old_level)
    from hermes_state import _default_db_path
    db_path = Path(_default_db_path())
    roots = {Path(isolated_home), db_path.parent}
    files = [path for root in roots for path in root.rglob("*") if path.is_file()]
    assert (isolated_home / "config.yaml") in files and db_path in files and log_file in files
    for key in seen_keys:
        assert key not in payloads
        assert key not in caplog.text
        for path in files:
            assert key.encode() not in path.read_bytes(), f"key found in {path}"


# ── 5.3 ledger ────────────────────────────────────────────────────────────────────────────────

def test_a_two_call_turn_writes_two_ledger_rows_with_tokens_and_cost(route_config, connect):
    route_config(enabled=True)
    from agent.gemini_ledger import month_usage
    google = FakeGemini(connect)
    client = google.client(context=lambda: ("chat-session", "chat"))
    _ask(client)          # the orchestrator's first call (tool round)
    _ask(client, stream=True)  # its second call (the answer)
    usage = month_usage()
    assert usage["totals"]["calls"] == 2
    assert usage["totals"]["input_tokens"] == 2 * 800      # prompt minus cached
    assert usage["totals"]["cached_tokens"] == 2 * 200
    assert usage["totals"]["output_tokens"] == 2 * 300     # visible output
    assert usage["totals"]["thinking_tokens"] == 2 * 100
    # gemini-4-neon's published rate: $3 / $15 / $0.15 per 1M input / output (thinking included) / cached.
    one_call = (800 * 3.00 + 400 * 15.00 + 200 * 0.15) / 1_000_000
    assert usage["totals"]["spent_usd"] == pytest.approx(2 * one_call)
    assert usage["by_session"][0]["session_id"] == "chat-session"
    from agent.gemini_ledger import _rows
    rows = _rows("SELECT session_id, kind, model, cost_source FROM gemini_api_calls ORDER BY id", ())
    assert rows == [{"session_id": "chat-session", "kind": "chat", "model": "gemini-4-neon",
                     "cost_source": "google-pricing-2026-12-07"}] * 2


def test_threads_and_auxiliary_calls_are_charged_too(route_config, connect, monkeypatch):
    route_config(enabled=True, allow={"delegation": True, "background": True})  # both off by default (GR13a)
    from agent.gemini_metered_client import agent_context
    google = FakeGemini(connect)
    thread_agent = SimpleNamespace(session_id="thread-session", _delegate_depth=1)
    _ask(google.client(context=agent_context(thread_agent)))
    from agent.gemini_metered_client import make_gemini_client
    aux = make_gemini_client(base_url=BASE, http_client=httpx.Client(transport=httpx.MockTransport(google.handler)))
    _ask(aux)
    from agent.gemini_ledger import _rows
    kinds = [r["kind"] for r in _rows("SELECT kind FROM gemini_api_calls ORDER BY id", ())]
    assert kinds == ["thread", "auxiliary"]


def test_a_rate_card_model_uses_the_bundled_google_rate():
    from agent.gemini_metered_client import estimate_cost
    usd, source = estimate_cost("gemini-3.6-flash", prompt_tokens=1_000_000, cached_tokens=0, output_tokens=0,
                                thinking_tokens=0)
    assert usd == pytest.approx(1.50) and source.startswith("google-pricing-")


# Gemini API paid tier, Standard, read 2026-12-07 (aistudio.google.com/docs/pricing): per 1M tokens.
@pytest.mark.parametrize("model, rin, rout, rcache", [
    ("gemini-4-hydrogen", 1.50, 7.50, 0.075),
    ("gemini-4-neon", 3.00, 15.00, 0.15),
    ("gemini-4-carbon", 4.00, 20.00, 0.20),
    ("gemini-4-argon", 4.00, 20.00, 0.20),  # was the stale $2 / $10 / $0.10 intro rate
])
def test_each_gemini_4_model_is_charged_its_published_rate(model, rin, rout, rcache):
    from agent.gemini_metered_client import estimate_cost
    usd, source = estimate_cost(model, prompt_tokens=1_200_000, cached_tokens=200_000, output_tokens=300_000,
                                thinking_tokens=100_000)
    assert usd == pytest.approx(1.0 * rin + 0.4 * rout + 0.2 * rcache)
    assert source == "google-pricing-2026-12-07"


@pytest.mark.parametrize("model, rin, rout", [
    ("gemini-3.8-flash-tts", 0.50, 9.00),
    ("gemini-3.8-flash-lite-tts", 0.50, 6.00),
    ("gemini-3.1-flash-tts-preview", 1.00, 20.00),
])
def test_a_tts_ledger_row_is_charged_the_tts_model_rate(model, rin, rout):
    from agent.gemini_ledger import _rows
    from agent.gemini_metered_client import record_usage
    usage = SimpleNamespace(prompt_tokens=2_000, completion_tokens=50_000, prompt_tokens_details=None,
                            completion_tokens_details=None)
    record_usage(model, usage, session_id="s", kind="tts")
    rows = _rows("SELECT kind, estimated_cost_usd, cost_source FROM gemini_api_calls", ())
    assert rows == [{"kind": "tts", "estimated_cost_usd": pytest.approx((2_000 * rin + 50_000 * rout) / 1_000_000),
                     "cost_source": "google-pricing-2026-12-07"}]


def test_a_tts_model_without_a_confirmed_price_keeps_the_fallback_rate():
    # gemini-2.5-flash-preview-tts (the live TTS model) has no verified published price yet.
    from agent.gemini_metered_client import estimate_cost
    usd, source = estimate_cost("gemini-2.5-flash-preview-tts", prompt_tokens=1_000_000, cached_tokens=0,
                                output_tokens=1_000_000, thinking_tokens=0)
    assert usd == pytest.approx(4.00 + 20.00) and source == "fallback:gemini-4-argon-from-2026-12-01"


# ── 5.4 budget ────────────────────────────────────────────────────────────────────────────────

def _agent(provider="gemini"):
    events = {"warnings": [], "switches": []}
    agent = SimpleNamespace(provider=provider, _emit_warning=events["warnings"].append,
                            switch_model=lambda model, provider, **kw: events["switches"].append((provider, model, kw)))
    return agent, events


def test_stop_at_the_budget_makes_no_http_request_and_says_the_amounts(route_config, connect):
    route_config(enabled=True, budget={"monthly_usd": 10})
    _seed_spend(10.0)
    google = FakeGemini(connect)
    with pytest.raises(GeminiBudgetReached, match=r"\$10\.00 of \$10\.00"):
        _ask(google.client())
    with pytest.raises(GeminiBudgetReached):
        _ask(google.client(), stream=True)
    assert google.requests == [] and connect.item_reads == 0

    agent, events = _agent()
    message = gemini_route.turn_gate(agent)
    assert message == ("This month's Gemini API budget is used ($10.00 of $10.00). "
                       "Raise it in Settings or pick another model.")
    assert events["switches"] == []


def test_the_budget_error_ends_the_turn_without_retry_or_fallback():
    from agent.error_classifier import FailoverReason, classify_api_error
    verdict = classify_api_error(GeminiBudgetReached("used"), provider="gemini", model="gemini-4-neon")
    assert verdict.reason == FailoverReason.format_error
    assert verdict.retryable is False and verdict.should_fallback is False


def test_raising_the_budget_or_a_new_month_lifts_the_stop(route_config, connect):
    route_config(enabled=True, budget={"monthly_usd": 10})
    _seed_spend(12.0)
    agent, _ = _agent()
    assert gemini_route.turn_gate(agent) is not None
    route_config(enabled=True, budget={"monthly_usd": 20})
    assert gemini_route.turn_gate(agent) is None
    google = FakeGemini(connect)
    _ask(google.client())
    assert len(google.requests) == 1

    route_config(enabled=True, budget={"monthly_usd": 10})
    from unittest.mock import patch
    with patch("agent.gemini_ledger.month_key", return_value="2099-01"):
        assert gemini_route.budget_state()["spent_usd"] == 0.0
        assert gemini_route.turn_gate(agent) is None


def test_the_80_percent_notice_shows_once_a_month(route_config):
    route_config(enabled=True, budget={"monthly_usd": 40})
    _seed_spend(32.0)
    agent, events = _agent()
    assert gemini_route.turn_gate(agent) is None
    assert gemini_route.turn_gate(agent) is None
    assert events["warnings"] == ["Gemini API budget: $32.00 of $40.00 used this month (estimate)."]


def test_fall_back_moves_the_chat_to_the_chosen_model_and_says_so_once(route_config, monkeypatch):
    route_config(enabled=True, budget={"monthly_usd": 5, "at_limit": "fallback",
                                      "fallback_model": {"provider": "antigravity", "model": "gemini-4-neon"}})
    _seed_spend(5.0)
    import hermes_cli.runtime_provider as rp
    monkeypatch.setattr(rp, "resolve_runtime_provider", lambda requested, target_model: {
        "provider": requested, "api_mode": "antigravity_acp", "base_url": "acp://agy", "api_key": ""})
    agent, events = _agent()
    assert gemini_route.turn_gate(agent) is None
    assert events["switches"] == [("antigravity", "gemini-4-neon",
                                   {"api_key": "", "base_url": "acp://agy", "api_mode": "antigravity_acp"})]
    assert events["warnings"] == ["Gemini API budget reached; this chat now uses gemini-4-neon"]


def test_fall_back_that_cannot_resolve_stops_with_the_reason(route_config, monkeypatch):
    route_config(enabled=True, budget={"monthly_usd": 5, "at_limit": "fallback"})
    _seed_spend(6.0)
    import hermes_cli.runtime_provider as rp

    def refuse(requested, target_model):
        raise ValueError("Unknown provider 'antigravity'")
    monkeypatch.setattr(rp, "resolve_runtime_provider", refuse)
    agent, events = _agent()
    message = gemini_route.turn_gate(agent)
    assert message.startswith("This month's Gemini API budget is used ($6.00 of $5.00).")
    assert "gemini-4-neon could not be used" in message
    assert events["switches"] == []


def test_other_providers_pass_the_turn_gate_untouched(route_config):
    route_config(enabled=False)
    agent, events = _agent(provider="anthropic")
    assert gemini_route.turn_gate(agent) is None
    assert events == {"warnings": [], "switches": []}
