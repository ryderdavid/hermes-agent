"""Credential slots derived from config (keys-settings D2) and their status from real use (D3).

Fake config and fake values only; nothing leaves the machine.
"""

from __future__ import annotations

from types import SimpleNamespace

import httpx
import pytest

from agent import credential_slots, credential_status


@pytest.fixture
def home(tmp_path, monkeypatch):
    home = tmp_path / "hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    credential_status.clear_memory()
    yield home
    credential_status.clear_memory()


def _by_id(cfg):
    return {s.id: s for s in credential_slots.derive_slots(cfg)}


def test_url_mcp_header_reference_is_a_key_slot():
    cfg = {"mcp_servers": {"fastmail": {
        "url": "https://api.example.test/mcp",
        "headers": {"Authorization": "Bearer ${MCP_FASTMAIL_API_KEY}"},
        # env is ignored for URL servers (the 2026-12-08 Fastmail 401: key under env, not headers)
        "env": {"MCP_OTHER_API_KEY": "${MCP_OTHER_API_KEY}"}}}}
    slots = _by_id(cfg)
    assert set(slots) == {"MCP_FASTMAIL_API_KEY"}
    slot = slots["MCP_FASTMAIL_API_KEY"]
    assert (slot.kind, slot.owner, slot.owner_kind, slot.display_name) == ("key", "fastmail", "mcp_server", "Fastmail key")


def test_env_colon_reference_form_is_recognised():
    cfg = {"mcp_servers": {"x": {"url": "https://x.test/mcp", "headers": {"X-Api-Key": "${env:X_API_KEY}"}}}}
    assert set(_by_id(cfg)) == {"X_API_KEY"}


def test_stdio_env_credentials_only():
    cfg = {"mcp_servers": {"github": {
        "command": "npx", "args": ["server-github"],
        "env": {"GITHUB_PERSONAL_ACCESS_TOKEN": "${GH_PAT}",   # credential-looking key, referenced var
                "LINEAR_API_KEY": "",                          # inherits LINEAR_API_KEY
                "HOME_DIR": "${HOME}",                          # not a credential
                "LOG_LEVEL": "debug"}}}}
    slots = _by_id(cfg)
    assert set(slots) == {"GH_PAT", "LINEAR_API_KEY"}
    assert all(s.kind == "key" and s.owner == "github" for s in slots.values())
    assert slots["GH_PAT"].display_name == "Github key (GH_PAT)"


def test_oauth_server_is_a_sign_in_slot():
    cfg = {"mcp_servers": {"notion": {"url": "https://mcp.notion.test/mcp", "auth": "oauth"}}}
    slot = _by_id(cfg)["oauth:notion"]
    assert (slot.kind, slot.owner, slot.owner_kind) == ("sign_in", "notion", "mcp_server")


def test_disabled_server_has_no_slots():
    cfg = {"mcp_servers": {"off": {"url": "https://x.test", "enabled": False,
                                   "headers": {"Authorization": "Bearer ${OFF_KEY}"}}}}
    assert _by_id(cfg) == {}


def test_known_provider_keys():
    cfg = {"tts": {"provider": "elevenlabs"}, "stt": {"provider": "local"},
           "providers": {"gemini": {"enabled": True, "key_ref": "op://Vault/item/credential"}}}
    slots = _by_id(cfg)
    assert slots["ELEVENLABS_API_KEY"].owner_kind == "provider"
    assert slots["ELEVENLABS_API_KEY"].display_name == "ElevenLabs key"
    assert slots[credential_slots.GEMINI_SLOT_ID].display_name == "Gemini API key"


def test_shared_key_is_one_slot_with_both_owners():
    hdr = {"Authorization": "Bearer ${SHARED_API_KEY}"}
    cfg = {"mcp_servers": {"a": {"url": "https://a.test", "headers": hdr},
                           "b": {"url": "https://b.test", "headers": hdr}}}
    slots = credential_slots.derive_slots(cfg)
    assert [s.id for s in slots] == ["SHARED_API_KEY"]
    assert slots[0].owners == ["mcp_server:a", "mcp_server:b"]


def test_plugin_declares_a_slot_and_unload_removes_it():
    release = credential_slots.register_plugin_slot("weather", "WEATHER_API_KEY")
    try:
        slot = _by_id({})["WEATHER_API_KEY"]
        assert (slot.owner, slot.owner_kind, slot.kind) == ("weather", "plugin", "key")
    finally:
        release()
    assert "WEATHER_API_KEY" not in _by_id({})


def test_plugin_slot_name_must_be_an_env_name():
    with pytest.raises(ValueError):
        credential_slots.register_plugin_slot("weather", "not a name")


def test_plugin_context_register_credential_slot(monkeypatch):
    from hermes_cli.plugins_context import PluginContext
    released = []
    ctx = SimpleNamespace(plugin_id="weather", _refuse=lambda what: ValueError(what),
                          _track=lambda kind, key, release: released.append((kind, key, release)) or "handle")
    assert PluginContext.register_credential_slot(ctx, "WEATHER_API_KEY") == "handle"
    assert "WEATHER_API_KEY" in _by_id({})
    released[0][2]()
    assert "WEATHER_API_KEY" not in _by_id({})


# ── status (D3) ───────────────────────────────────────────────────────────────────────────────

FASTMAIL = {"mcp_servers": {"fastmail": {"url": "https://api.example.test/mcp",
                                         "headers": {"Authorization": "Bearer ${MCP_FASTMAIL_API_KEY}"}}}}


def _slot(home, cfg=FASTMAIL, sid="MCP_FASTMAIL_API_KEY"):
    return next(s for s in credential_slots.list_slots(cfg, home) if s["id"] == sid)


def test_missing_value_is_missing(home):
    slot = _slot(home)
    assert (slot["status"], slot["source"], slot["last4"]) == ("missing", "missing", None)


def test_dotenv_value_is_set_untested_with_last4(home):
    (home / ".env").write_text("MCP_FASTMAIL_API_KEY=fake-fastmail-0000-WXYZ\n")
    slot = _slot(home)
    assert (slot["status"], slot["source"], slot["last4"]) == ("set_untested", "dotenv", "WXYZ")


def test_short_value_gets_no_last4(home):
    (home / ".env").write_text("MCP_FASTMAIL_API_KEY=short1\n")
    assert _slot(home)["last4"] is None


def test_onepassword_mapped_value(home, monkeypatch):
    from hermes_cli import env_loader
    cfg = {**FASTMAIL, "secrets": {"onepassword": {"enabled": True,
                                                   "env": {"MCP_FASTMAIL_API_KEY": "op://V/fastmail/credential"}}}}
    monkeypatch.setattr(env_loader, "get_secret_source_values",
                        lambda h: {"MCP_FASTMAIL_API_KEY": "fake-from-1password-ABCD"})
    slot = _slot(home, cfg)
    assert (slot["source"], slot["last4"]) == ("1password", "ABCD")


def test_401_marks_failing_and_success_marks_working(home):
    (home / ".env").write_text("MCP_FASTMAIL_API_KEY=fake-fastmail-0000-WXYZ\n")
    credential_status.record_auth_failure("mcp_server:fastmail", "http_401", home=home)
    slot = _slot(home)
    assert (slot["status"], slot["last_error_class"]) == ("failing", "http_401")
    assert slot["last_used"] is not None and slot["last_checked"] is None
    credential_status.record_success("mcp_server:fastmail", checked=True, home=home)
    slot = _slot(home)
    assert (slot["status"], slot["last_error_class"]) == ("working", None)
    assert slot["last_checked"] is not None


def test_status_survives_a_restart(home):
    (home / ".env").write_text("MCP_FASTMAIL_API_KEY=fake-fastmail-0000-WXYZ\n")
    credential_status.record_auth_failure("mcp_server:fastmail", "http_403", home=home)
    credential_status.clear_memory()
    assert _slot(home)["status"] == "failing"
    assert "fake-fastmail" not in (home / credential_status.FILENAME).read_text()


def _http_error(code):
    request = httpx.Request("GET", "https://api.example.test/mcp")
    return httpx.HTTPStatusError("refused", request=request, response=httpx.Response(code, request=request))


def test_mcp_auth_park_records_the_401(home):
    """The MCP connection path: a 401 that parks the server marks its key failing."""
    from tools.mcp_tool import MCPServerTask
    (home / ".env").write_text("MCP_FASTMAIL_API_KEY=fake-fastmail-0000-WXYZ\n")
    fake_server = SimpleNamespace(name="fastmail", _auth_type="")
    MCPServerTask._arm_auth_park(fake_server, _http_error(401))
    slot = _slot(home)
    assert (slot["status"], slot["last_error_class"]) == ("failing", "http_401")


def test_mcp_non_auth_park_records_nothing(home):
    from tools.mcp_tool import MCPServerTask
    (home / ".env").write_text("MCP_FASTMAIL_API_KEY=fake-fastmail-0000-WXYZ\n")
    MCPServerTask._arm_auth_park(SimpleNamespace(name="fastmail", _auth_type=""), _http_error(500))
    assert _slot(home)["status"] == "set_untested"


def test_oauth_slot_needs_sign_in_without_token(home):
    cfg = {"mcp_servers": {"notion": {"url": "https://mcp.notion.test/mcp", "auth": "oauth"}}}
    slot = _slot(home, cfg, "oauth:notion")
    assert (slot["kind"], slot["status"], slot["source"], slot["last4"]) == ("sign_in", "needs_sign_in", None, None)


def test_oauth_slot_with_token_then_refused(home):
    cfg = {"mcp_servers": {"notion": {"url": "https://mcp.notion.test/mcp", "auth": "oauth"}}}
    tokens = home / "mcp-tokens"
    tokens.mkdir()
    (tokens / "notion.json").write_text("{}")
    assert _slot(home, cfg, "oauth:notion")["status"] == "set_untested"
    credential_status.record_auth_failure("mcp_server:notion", "oauth", home=home)
    assert _slot(home, cfg, "oauth:notion")["status"] == "needs_sign_in"
