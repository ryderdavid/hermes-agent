"""Gemini TTS on route B, the metered Gemini API (gemini-chat-routes GR13a, GR14; hermes-agent-m82.9).

Decision under test: a Gemini TTS request is a background use of route B. With the route on, TTS
sends the 1Password key held in memory, only while ``allow.background`` is on, checks the budget
first and writes one ledger row (kind ``tts``). With the route off, an existing env key still works.

No real Gemini or 1Password call: Connect is a stub client object, Google is a stubbed ``_post_json``
/ ``requests.post``, and every other outgoing socket is refused.
"""

from __future__ import annotations

import base64
import json
import socket
import sys
import types
import uuid

import pytest

from agent import gemini_route
from agent.gemini_route import GeminiBudgetReached, GeminiRouteUnavailable

ENV_KEY = "AIzaLegacyEnvironmentKey0000000000000000"
USAGE = {"promptTokenCount": 120, "candidatesTokenCount": 900, "totalTokenCount": 1020}
PCM = b"\x00\x01" * 2400


@pytest.fixture(autouse=True)
def no_network(monkeypatch):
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
    for var in ("GEMINI_API_KEY", "GOOGLE_API_KEY", "GEMINI_BASE_URL", "OP_CONNECT_HOST", "OP_CONNECT_TOKEN"):
        monkeypatch.delenv(var, raising=False)
    gemini_route.clear_keys()
    gemini_route._state_cache.clear()
    yield home
    gemini_route.clear_keys()
    gemini_route._state_cache.clear()
    from hermes_state_registry import close_all
    close_all()


@pytest.fixture
def route_config(monkeypatch):
    holder = {"cfg": {}}

    def set_cfg(**gemini):
        holder["cfg"] = {"providers": {"gemini": gemini}} if gemini else {}

    monkeypatch.setattr(gemini_route, "_load_config", lambda: holder["cfg"])
    return set_cfg


class StubConnect:
    """Stands in for ``ConnectClient``: serves a list of keys in turn, counting reads."""

    def __init__(self, *keys: str):
        self.keys = list(keys)
        self.reads = 0

    def read(self, ref: str) -> str:
        assert ref.startswith("op://")
        self.reads += 1
        return self.keys[min(self.reads, len(self.keys)) - 1]


@pytest.fixture
def connect(monkeypatch):
    stub = StubConnect(f"gemini-tts-key-{uuid.uuid4().hex}")
    monkeypatch.setattr(gemini_route, "_connect_client", lambda: stub)
    return stub


def _route_on(route_config, **allow):
    route_config(enabled=True, key_ref=gemini_route.DEFAULT_KEY_REF, allow=allow)


class _Resp:
    def __init__(self, status: int, body: dict):
        self.status_code = status
        self._raw = json.dumps(body).encode()
        self.closed = False

    def iter_content(self, chunk_size=65536):
        yield self._raw

    @property
    def content(self):
        return self._raw

    def json(self):
        return json.loads(self._raw)

    def close(self):
        self.closed = True


def _audio_body():
    return {"candidates": [{"content": {"parts": [{"inlineData": {"data": base64.b64encode(PCM).decode()}}]}}],
            "usageMetadata": USAGE}


@pytest.fixture
def google(monkeypatch):
    """Stub ``_post_json`` for the sync path. ``statuses`` is consumed one per request (then 200)."""
    import tools.tts_tool_providers as prov
    state = {"keys": [], "urls": [], "statuses": []}

    def _post(url, payload, headers, **extra):
        state["urls"].append(url)
        state["keys"].append(headers.get("x-goog-api-key"))
        status = state["statuses"].pop(0) if state["statuses"] else 200
        return _Resp(status, _audio_body() if status == 200 else {"error": {"message": "API key not valid"}})

    monkeypatch.setattr(prov, "_post_json", _post)
    monkeypatch.setattr(prov, "_write_wav_bytes_as", lambda wav, path: path)
    return state


def _speak(tmp_path, tts_config=None):
    from tools.tts_tool import _generate_gemini_tts
    return _generate_gemini_tts("Hello there.", str(tmp_path / "out.wav"), tts_config or {})


def _ledger_rows():
    from agent.gemini_ledger import _rows
    return _rows("SELECT kind, model, input_tokens, output_tokens, estimated_cost_usd FROM gemini_api_calls", ())


# ── route off: the legacy env key keeps working, unmetered ─────────────────────────────────────

def test_route_off_uses_an_existing_env_key_and_writes_no_ledger_row(tmp_path, monkeypatch, route_config, google):
    route_config()
    monkeypatch.setattr(gemini_route, "_connect_client", lambda: pytest.fail("asked 1Password with the route off"))
    monkeypatch.setenv("GOOGLE_API_KEY", ENV_KEY)
    _speak(tmp_path)
    assert google["keys"] == [ENV_KEY]
    assert _ledger_rows() == []


def test_route_off_without_an_env_key_says_how_to_set_it_up(tmp_path, route_config, google):
    route_config()
    from tools import tts_gemini_route
    from tools.tts_tool import _BUILTIN_REQUIREMENTS
    assert tts_gemini_route.available() is False
    assert _BUILTIN_REQUIREMENTS["gemini"]() is False
    with pytest.raises(ValueError, match="1Password") as refused:
        _speak(tmp_path)
    assert "GEMINI_API_KEY" in str(refused.value) and "background" in str(refused.value)
    assert google["urls"] == []


# ── route on: background switch, 1Password key, budget, ledger ────────────────────────────────

def test_route_on_refuses_while_background_use_is_off_even_with_an_env_key(tmp_path, monkeypatch, route_config,
                                                                           connect, google):
    _route_on(route_config)  # allow.background defaults to false
    monkeypatch.setenv("GEMINI_API_KEY", ENV_KEY)
    from tools.tts_tool import _BUILTIN_REQUIREMENTS
    assert _BUILTIN_REQUIREMENTS["gemini"]() is False
    with pytest.raises(GeminiRouteUnavailable, match="not allowed for background tasks"):
        _speak(tmp_path)
    assert google["urls"] == [] and connect.reads == 0


def test_route_on_sends_the_1password_key_and_records_a_tts_ledger_row(tmp_path, monkeypatch, route_config,
                                                                       connect, google):
    _route_on(route_config, background=True)
    monkeypatch.setenv("GEMINI_API_KEY", ENV_KEY)  # ignored while the route is on
    from tools.tts_tool import _BUILTIN_REQUIREMENTS
    assert _BUILTIN_REQUIREMENTS["gemini"]() is True and connect.reads == 0  # the check asks nobody
    _speak(tmp_path)
    _speak(tmp_path)
    assert google["keys"] == [connect.keys[0]] * 2 and connect.reads == 1  # read once, kept in memory
    rows = _ledger_rows()
    assert len(rows) == 2 and {r["kind"] for r in rows} == {"tts"}
    assert rows[0]["model"] == "gemini-2.5-flash-preview-tts"
    assert rows[0]["input_tokens"] == 120 and rows[0]["output_tokens"] == 900
    assert rows[0]["estimated_cost_usd"] > 0
    assert gemini_route.key_state() == "works"
    from agent.redact import redact_sensitive_text
    assert connect.keys[0] not in redact_sensitive_text(f"key={connect.keys[0]}", force=True)


def test_budget_reached_sends_nothing(tmp_path, route_config, connect, google):
    _route_on(route_config, background=True)
    route_config(enabled=True, key_ref=gemini_route.DEFAULT_KEY_REF, allow={"background": True},
                 budget={"monthly_usd": 1})
    from agent.gemini_ledger import record_call
    record_call(session_id="old", kind="chat", model="gemini-4-neon", input_tokens=0, cached_tokens=0,
                output_tokens=0, thinking_tokens=0, estimated_cost_usd=2.0, cost_source="test")
    with pytest.raises(GeminiBudgetReached):
        _speak(tmp_path)
    assert google["urls"] == [] and connect.reads == 0


def test_a_refused_key_is_reread_once_then_marked_refused(tmp_path, route_config, google, monkeypatch):
    _route_on(route_config, background=True)
    stub = StubConnect("stale-key-0000", "fresh-key-1111")
    monkeypatch.setattr(gemini_route, "_connect_client", lambda: stub)
    google["statuses"] = [401]
    _speak(tmp_path)
    assert google["keys"] == ["stale-key-0000", "fresh-key-1111"] and stub.reads == 2

    google["keys"].clear()
    google["statuses"] = [403, 403]
    with pytest.raises(GeminiRouteUnavailable, match="refused"):
        _speak(tmp_path)
    assert len(google["keys"]) == 2 and stub.reads == 3
    assert gemini_route.key_state() == "refused"
    from tools import tts_gemini_route
    assert tts_gemini_route.available() is False


def test_the_1password_key_is_never_sent_to_a_configured_proxy(tmp_path, route_config, connect, google):
    _route_on(route_config, background=True)
    with pytest.raises(ValueError, match="only to Google"):
        _speak(tmp_path, {"gemini": {"base_url": "https://proxy.example.com/gemini"}})
    assert google["urls"] == []


def test_the_key_is_in_no_file_the_gateway_wrote(tmp_path, isolated_home, route_config, connect, google):
    _route_on(route_config, background=True)
    _speak(tmp_path)
    secret = connect.keys[0].encode()
    files = [p for p in isolated_home.rglob("*") if p.is_file()]
    assert files, "expected the session database at least"
    assert not [p for p in files if secret in p.read_bytes()]


# ── streaming ─────────────────────────────────────────────────────────────────────────────────

class _SSE:
    def __init__(self, status=200):
        self.status_code = status

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def close(self):
        pass

    def raise_for_status(self):
        if self.status_code >= 400:
            raise RuntimeError(f"HTTP {self.status_code}")

    def iter_lines(self, decode_unicode=True):
        yield "data: " + json.dumps(_audio_body())


@pytest.fixture
def sse(monkeypatch):
    state = {"keys": [], "statuses": []}

    def _post(url, **kwargs):
        state["keys"].append(kwargs["headers"]["x-goog-api-key"])
        return _SSE(state["statuses"].pop(0) if state["statuses"] else 200)

    fake = types.ModuleType("requests")
    fake.post = _post
    monkeypatch.setitem(sys.modules, "requests", fake)
    return state


def test_streaming_uses_the_1password_key_and_records_the_reported_usage(route_config, connect, sse):
    _route_on(route_config, background=True)
    from tools import tts_streaming as ts
    assert ts.GeminiStreamer.available() is True
    assert list(ts.GeminiStreamer({}, {}).stream("Hi.")) == [PCM]
    assert sse["keys"] == [connect.keys[0]]
    rows = _ledger_rows()
    assert len(rows) == 1 and rows[0]["kind"] == "tts" and rows[0]["output_tokens"] == 900


def test_streaming_refuses_without_the_background_switch(route_config, connect, sse):
    _route_on(route_config)
    from tools import tts_streaming as ts
    assert ts.GeminiStreamer.available() is False
    with pytest.raises(GeminiRouteUnavailable):
        list(ts.GeminiStreamer({}, {}).stream("Hi."))
    assert sse["keys"] == []


def test_streaming_auto_never_picks_the_metered_route(route_config, connect, monkeypatch):
    from tools import tts_streaming as ts
    monkeypatch.setattr(ts, "_PROVIDER_PRIORITY", ["gemini"])
    _route_on(route_config, background=True)
    assert ts.resolve_streaming_provider({"streaming": {"provider": "auto"}}) is None
    pinned = ts.resolve_streaming_provider({"streaming": {"provider": "gemini"}})
    assert isinstance(pinned, ts.GeminiStreamer)  # named explicitly, it runs
    route_config()
    monkeypatch.setenv("GEMINI_API_KEY", ENV_KEY)  # route off: the legacy key stays auto-eligible
    assert isinstance(ts.resolve_streaming_provider({"streaming": {"provider": "auto"}}), ts.GeminiStreamer)


# ── setup flows ───────────────────────────────────────────────────────────────────────────────

def test_setup_selects_gemini_when_the_route_is_ready_and_never_prompts_for_a_key(monkeypatch, route_config,
                                                                                    connect, capsys):
    from hermes_cli import setup_tts
    monkeypatch.setattr(setup_tts._setup, "prompt", lambda *a, **k: pytest.fail("prompted for a Gemini key"))
    monkeypatch.setattr(setup_tts._setup, "save_env_value", lambda *a, **k: pytest.fail("wrote .env"))
    assert "gemini" not in setup_tts._TTS_API_KEY_PROVIDERS

    _route_on(route_config)
    assert setup_tts._tts_gemini_step() == "edge"
    assert "not allowed for background tasks" in capsys.readouterr().out

    _route_on(route_config, background=True)
    assert setup_tts._tts_gemini_step() == "gemini"
    assert "metered" in capsys.readouterr().out
    assert connect.reads == 0


def test_tools_picker_row_has_no_key_prompt_and_reports_route_readiness(route_config, connect):
    from hermes_cli.tools_config import TOOL_CATEGORIES
    from hermes_cli.tools_config_providers import provider_readiness_status
    row = next(p for p in TOOL_CATEGORIES["tts"]["providers"] if p.get("tts_provider") == "gemini")
    assert row["env_vars"] == [] and row["post_setup"] == "gemini_route"
    route_config()
    assert provider_readiness_status(row, {}) == "needs_auth"
    _route_on(route_config, background=True)
    assert provider_readiness_status(row, {}) == "ready"
