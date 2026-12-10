"""The Google AI Ultra plan route behind ``gemini.routes.get`` and ``gemini.ultra.*``
(``hermes_cli/google_ai_ultra.py``; spec: google-ai-ultra).

The routes payload has exactly the contract's fields in each state (off, on and signed out, signed
in, paused). Sign-in runs start to complete against a fake Portal config route and a fake Google
token endpoint: a wrong ``state`` is refused, a session times out, a second start cancels the first,
and no payload, log line or error text carries a token, a code, a DPoP proof or the client secret.
Sign-out works with and without revoke. The model picker lists the route once it is on.
"""

from __future__ import annotations

import json
import socket

import httpx
import pytest

import hermes_cli.google_ai_ultra as ultra
from tests.plugins.model_providers import _google_ai_ultra_fakes as fakes
from tests.waiting import wait_until

CONTRACT_FIELDS = {"labels", "installed", "signed_in", "email", "expires_at", "default_model", "models",
                   "paused_until", "pause_reason", "pilot_ends", "unavailable_reason"}
MODEL_FIELDS = {"id", "label", "thinking_levels", "default_level"}


@pytest.fixture(autouse=True)
def no_network(monkeypatch):
    """Refuse every outgoing connection that is not loopback."""
    real_connect = socket.socket.connect

    def guarded(self, address):
        host = address[0] if isinstance(address, tuple) else address
        if host not in ("127.0.0.1", "::1", "localhost"):
            raise AssertionError(f"test made an outgoing connection to {address!r}")
        return real_connect(self, address)
    monkeypatch.setattr(socket.socket, "connect", guarded)


@pytest.fixture
def home(tmp_path, monkeypatch):
    home = tmp_path / "hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    yield home
    ultra._cancel(str(home))
    fakes.plugin("fork").clear_pause()


@pytest.fixture
def google(home, monkeypatch):
    return fakes.install(monkeypatch, home, enabled=True)


def _port_is_closed(port: int) -> bool:
    with socket.socket() as probe:
        probe.settimeout(0.5)
        return probe.connect_ex(("127.0.0.1", port)) != 0


def _sign_in(google) -> dict:
    started = ultra.signin_start()
    ultra.signin_complete(google.callback_url(started))
    return started


# ── routes payload ───────────────────────────────────────────────────────────────────────────────

def test_off_the_payload_says_installed_and_off_and_reads_no_sign_in(home, monkeypatch):
    google = fakes.install(monkeypatch, home, enabled=True)
    _sign_in(google)                       # a sign-in exists on disk ...
    fakes.set_enabled(home, False)         # ... and the owner turns the route off
    section = ultra.route_section()
    assert set(section) == CONTRACT_FIELDS
    assert section["installed"] is True and section["unavailable_reason"] == "off"
    assert section["signed_in"] is False and section["email"] is None and section["expires_at"] is None
    assert section["labels"] == ["subscription"] and section["pilot_ends"] == "2027-01-09"
    assert [m["id"] for m in section["models"]] == [
        "gemini-4-hydrogen", "gemini-4-neon", "gemini-4-carbon", "gemini-3.5-flash-lite", "gemini-flash-lite-latest"]


def test_on_and_signed_out_lists_the_five_models_with_their_levels(google):
    section = ultra.route_section()
    assert set(section) == CONTRACT_FIELDS and all(set(m) == MODEL_FIELDS for m in section["models"])
    assert section["installed"] is True and section["unavailable_reason"] is None
    assert section["signed_in"] is False and section["email"] is None
    assert section["default_model"] == "gemini-4-hydrogen"
    by_id = {m["id"]: m for m in section["models"]}
    assert by_id["gemini-4-hydrogen"] == {"id": "gemini-4-hydrogen", "label": "Gemini 4 Hydrogen",
                                          "thinking_levels": ["low", "medium", "high", "xhigh"], "default_level": "high"}
    assert by_id["gemini-4-neon"]["thinking_levels"] == ["low", "medium", "high", "xhigh"]
    assert by_id["gemini-4-carbon"]["thinking_levels"] == ["low", "medium", "high"]
    assert by_id["gemini-4-carbon"]["default_level"] == "medium"
    assert by_id["gemini-3.5-flash-lite"]["thinking_levels"] == ["minimal", "low", "medium", "high"]
    assert by_id["gemini-flash-lite-latest"]["default_level"] == "low"
    assert google.gets == [] and google.posts == []   # reading the state contacts nobody


def test_signed_in_then_paused_then_signed_out(google):
    _sign_in(google)
    section = ultra.route_section()
    assert set(section) == CONTRACT_FIELDS
    assert section["signed_in"] is True and section["email"] == fakes.FAKE_EMAIL
    assert section["expires_at"].endswith("Z") and section["paused_until"] is None and section["pause_reason"] is None

    fakes.plugin("fork").record_pause(86_400, "You've reached your monthly Google AI Ultra allowance.")
    paused = ultra.route_section()
    assert set(paused) == CONTRACT_FIELDS and paused["signed_in"] is True
    assert paused["paused_until"].endswith("Z") and "monthly Google AI Ultra allowance" in paused["pause_reason"]

    ultra.signout()
    after = ultra.route_section()
    assert after["signed_in"] is False and after["email"] is None and after["paused_until"] is None


def test_the_whole_routes_payload_matches_the_wire_contract(google):
    from hermes_cli.gemini_routes import routes_payload
    from tui_gateway.contracts.gemini import GeminiRoutesResult
    _sign_in(google)
    payload = routes_payload()
    assert set(payload) == {"antigravity", "gemini_api", "google_ai_ultra"}
    GeminiRoutesResult.model_validate(payload)   # extra or missing fields fail here
    assert payload["gemini_api"]["enabled"] is False       # route B is untouched by a sign-in


# ── sign-in ──────────────────────────────────────────────────────────────────────────────────────

def test_start_then_complete_signs_in_and_nothing_secret_leaves(google, home, caplog):
    with caplog.at_level("DEBUG"):
        started = ultra.signin_start()
        assert set(started) == {"auth_url", "port", "state"}
        assert started["auth_url"].startswith("https://accounts.google.com/o/oauth2/v2/auth?")
        assert f"127.0.0.1%3A{started['port']}" in started["auth_url"] and started["state"] in started["auth_url"]
        assert not _port_is_closed(started["port"])          # the gateway host is listening
        ultra.signin_complete(google.callback_url(started))
        section = ultra.route_section()
    assert section["signed_in"] is True and section["email"] == fakes.FAKE_EMAIL
    wait_until(lambda: _port_is_closed(started["port"]), what="the loopback listener closed")

    token_call = google.posts[0]
    assert token_call[0] == "https://oauth2.googleapis.com/token" and token_call[1]["code"] == fakes.FAKE_CODE
    assert token_call[2]["DPoP"]                              # the exchange carried a DPoP proof
    shown = json.dumps([started, section]) + caplog.text
    for secret in [*google.secrets_seen(), token_call[1]["code_verifier"]]:
        assert secret not in shown
    assert fakes.FAKE_CLIENT_ID not in caplog.text            # the client id is never logged
    # The pooled credential exists, so a chat can select the provider.
    from agent.credential_pool import load_pool
    rows = load_pool("google-ai-ultra").entries()
    assert len(rows) == 1 and rows[0].label == fakes.FAKE_EMAIL


def test_a_redirect_that_reaches_the_gateway_hosts_own_listener_also_signs_in(google):
    started = ultra.signin_start()
    url = google.callback_url(started)
    with httpx.Client(trust_env=False) as browser:
        assert browser.get(url).status_code == 200
    wait_until(lambda: ultra.route_section()["signed_in"], what="the sign-in was saved")
    # The phone forwarding the same URL afterwards is not an error: the sign-in already finished.
    ultra.signin_complete(url)
    assert ultra.route_section()["email"] == fakes.FAKE_EMAIL and len(google.posts) == 1


def test_a_callback_with_the_wrong_state_is_refused_and_signs_nobody_in(google, caplog):
    started = ultra.signin_start()
    with caplog.at_level("DEBUG"), pytest.raises(ultra.UltraRouteError) as err:
        ultra.signin_complete(google.callback_url(started, state="not-the-state-this-sign-in-started-with"))
    assert err.value.code == "state_mismatch"
    assert fakes.FAKE_CODE not in str(err.value) and fakes.FAKE_CODE not in caplog.text
    assert google.posts == [] and ultra.route_section()["signed_in"] is False
    wait_until(lambda: _port_is_closed(started["port"]), what="the refused sign-in's listener closed")
    with pytest.raises(ultra.UltraRouteError) as gone:
        ultra.signin_complete(google.callback_url(started))
    assert gone.value.code == "no_session"


def test_a_sign_in_times_out_server_side(google, monkeypatch):
    now = [1000.0]
    monkeypatch.setattr(ultra, "_clock", lambda: now[0])
    started = ultra.signin_start()
    now[0] += ultra.SIGNIN_TIMEOUT_SECONDS + 1
    wait_until(lambda: _port_is_closed(started["port"]), what="the timed-out listener closed")
    with pytest.raises(ultra.UltraRouteError) as err:
        ultra.signin_complete(google.callback_url(started))
    assert err.value.code == "expired"
    assert google.posts == [] and ultra.route_section()["signed_in"] is False


def test_a_second_start_cancels_the_first(google):
    first = ultra.signin_start()
    second = ultra.signin_start()
    assert first["state"] != second["state"]
    wait_until(lambda: _port_is_closed(first["port"]), what="the first sign-in's listener closed")
    with pytest.raises(ultra.UltraRouteError) as err:
        ultra.signin_complete(google.callback_url(first))     # the first attempt's callback
    assert err.value.code == "state_mismatch" and google.posts == []
    assert ultra.route_section()["signed_in"] is False


def test_complete_needs_a_waiting_sign_in_and_a_callback_url(google):
    with pytest.raises(ultra.UltraRouteError) as none:
        ultra.signin_complete("http://127.0.0.1:1/oauth2callback?code=x&state=y")
    assert none.value.code == "no_session"
    with pytest.raises(ultra.UltraRouteError) as blank:
        ultra.signin_complete("  ")
    assert blank.value.code == "invalid_callback_url"


def test_while_off_start_complete_and_revoke_refuse_before_any_request(home, monkeypatch):
    google = fakes.install(monkeypatch, home, enabled=False)
    for call in (ultra.signin_start, lambda: ultra.signin_complete("http://127.0.0.1:1/x?code=a&state=b"),
                 lambda: ultra.signout(revoke=True)):
        with pytest.raises(ultra.UltraRouteError) as err:
            call()
        assert err.value.code == "off" and "google_ai_ultra.enabled" in str(err.value)
    ultra.signout()                                          # a local sign-out is allowed while off
    assert google.gets == [] and google.posts == []


def test_a_region_block_from_the_config_route_is_reported_without_a_listener(google):
    google.config_status = 451
    with pytest.raises(ultra.UltraRouteError) as err:
        ultra.signin_start()
    assert err.value.code == "region_unavailable" and "not available in your region" in str(err.value)


def test_error_text_is_scrubbed_of_token_shapes():
    text = ultra.scrub(f"exchange failed for {fakes.FAKE_ACCESS} and {fakes.FAKE_REFRESH} with {fakes.FAKE_CLIENT_SECRET} "
                       f"at http://127.0.0.1:9/cb?code={fakes.FAKE_CODE}&state=abc")
    for secret in (fakes.FAKE_ACCESS, fakes.FAKE_REFRESH, fakes.FAKE_CLIENT_SECRET, fakes.FAKE_CODE, "state=abc"):
        assert secret not in text


# ── sign-out ─────────────────────────────────────────────────────────────────────────────────────

def test_sign_out_without_revoke_removes_the_local_sign_in_and_tells_google_nothing(google):
    _sign_in(google)
    posts_before = len(google.posts)
    ultra.signout(revoke=False)
    from agent.credential_pool import load_pool
    assert ultra.route_section()["signed_in"] is False and load_pool("google-ai-ultra").entries() == []
    assert google.revoked == [] and len(google.posts) == posts_before
    ultra.signout()                                           # signing out twice is not an error


def test_sign_out_with_revoke_revokes_at_google_then_removes_the_local_sign_in(google):
    _sign_in(google)
    ultra.signout(revoke=True)
    assert google.revoked == [fakes.FAKE_REFRESH]
    assert google.posts[-1][0] == "https://oauth2.googleapis.com/revoke" and "DPoP" not in google.posts[-1][2]
    assert ultra.route_section()["signed_in"] is False


def test_sign_out_leaves_the_forks_solstice_sign_in_alone(google):
    from agent.credential_pool import AUTH_TYPE_OAUTH, PooledCredential, load_pool
    load_pool("solstice").add_entry(PooledCredential(
        provider="solstice", id="sol001", label="solstice", auth_type=AUTH_TYPE_OAUTH, priority=0,
        source="manual:loopback_pkce", access_token="ya29.solstice-row", refresh_token="1//solstice-row"))
    _sign_in(google)
    ultra.signout(revoke=True)
    assert [e.id for e in load_pool("solstice").entries()] == ["sol001"]


def test_sign_out_cancels_a_waiting_sign_in(google):
    started = ultra.signin_start()
    ultra.signout()
    wait_until(lambda: _port_is_closed(started["port"]), what="the cancelled sign-in's listener closed")
    with pytest.raises(ultra.UltraRouteError) as err:
        ultra.signin_complete(google.callback_url(started))
    assert err.value.code == "no_session"


# ── model picker ─────────────────────────────────────────────────────────────────────────────────

def test_the_picker_has_no_row_while_off_and_drops_a_generic_one(home, monkeypatch):
    fakes.install(monkeypatch, home, enabled=False)
    rows = [{"slug": "openrouter", "models": ["a"]}, {"slug": "google-ai-ultra", "models": ["x"]}]
    assert ultra.with_inventory_row(rows) == [{"slug": "openrouter", "models": ["a"]}]


def test_the_picker_row_lists_models_labels_and_levels_and_says_why_it_is_unavailable(google):
    row = ultra.with_inventory_row([{"slug": "openrouter", "models": ["a"]}])[-1]
    assert row["slug"] == "google-ai-ultra" and row["name"] == "Google AI Ultra plan"
    assert row["route_labels"] == ["subscription"] and row["authenticated"] is False and row["available"] is False
    assert "Sign in with Google" in row["unavailable_reason"]
    assert row["models"] == ["gemini-4-hydrogen", "gemini-4-neon", "gemini-4-carbon", "gemini-3.5-flash-lite",
                             "gemini-flash-lite-latest"]
    assert row["model_names"]["gemini-4-neon"] == "Gemini 4 Neon"
    assert row["capabilities"]["gemini-4-carbon"]["supported_efforts"] == ["low", "medium", "high"]
    assert row["capabilities"]["gemini-3.5-flash-lite"]["default_effort"] == "low"

    _sign_in(google)
    signed_in = ultra.with_inventory_row([], current_provider="google-ai-ultra")[0]
    assert signed_in["available"] is True and signed_in["is_current"] is True and signed_in["unavailable_reason"] is None

    fakes.plugin("fork").record_pause(7200, "You've reached your monthly Google AI Ultra allowance.")
    paused = ultra.with_inventory_row([])[0]
    assert paused["available"] is False and paused["limit"]["scope"] == "account"
    assert paused["limit"]["resets_at"] == ultra.route_section()["paused_until"]


def test_model_options_carries_the_row_through_the_shared_payload(google, monkeypatch):
    import agent.antigravity_route as antigravity
    from hermes_cli import inventory
    from tui_gateway.contracts.config_free_tier_control import ModelOptionsResult
    _sign_in(google)
    generic = [{"slug": "google-ai-ultra", "name": "generic", "models": ["gemini-4-hydrogen"]},
               {"slug": "gemini", "name": "Gemini API", "models": ["gemini-4-neon"], "route_labels": ["metered"]}]
    monkeypatch.setattr(inventory, "build_models_payload", lambda ctx, **kw: {
        "providers": [dict(r) for r in generic], "model": ctx.current_model, "provider": ctx.current_provider})
    monkeypatch.setattr(inventory, "_apply_limits", lambda rows: None)
    monkeypatch.setattr(inventory, "_apply_usage", lambda rows: None)
    monkeypatch.setattr(inventory, "_prewarm_pricing_async", lambda rows, **kw: None)
    monkeypatch.setattr(antigravity, "with_inventory_row", lambda rows, *a, **kw: rows)
    ctx = inventory.ConfigContext(current_provider="google-ai-ultra", current_model="gemini-4-neon",
                                  current_base_url="", user_providers={}, custom_providers=[])
    payload = inventory.build_model_options_payload(ctx)
    rows = [r for r in payload["providers"] if r["slug"] == "google-ai-ultra"]
    assert len(rows) == 1 and rows[0]["name"] == "Google AI Ultra plan" and rows[0]["is_current"] is True
    assert len(rows[0]["models"]) == 5 and rows[0]["capabilities"]["gemini-4-neon"]["supported_efforts"][-1] == "xhigh"
    ModelOptionsResult.model_validate(payload)
    gemini = [r for r in payload["providers"] if r["slug"] == "gemini"]
    assert gemini == [generic[1]]                             # route B's row is passed through untouched


# ── choosing it for a session ────────────────────────────────────────────────────────────────────

def test_a_session_can_switch_to_a_plan_model_once_signed_in(google):
    """``/model gemini-4-neon --provider google-ai-ultra --session``: the switch resolves the pooled
    sign-in and the provider's own client, with no request to Google."""
    from hermes_cli.model_switch import parse_model_flags_detailed, switch_model
    _sign_in(google)
    posts = len(google.posts)
    flags = parse_model_flags_detailed("gemini-4-neon --provider google-ai-ultra --session")
    assert flags.explicit_provider == "google-ai-ultra" and flags.is_session is True
    result = switch_model(flags.model_input, "openrouter", "some/model", explicit_provider=flags.explicit_provider)
    assert result.success is True, result.error_message
    assert result.target_provider == "google-ai-ultra" and result.new_model == "gemini-4-neon"
    assert result.provider_changed is True and result.api_key.startswith(fakes.FAKE_ACCESS)
    assert result.base_url == "https://generativelanguage.googleapis.com/v1beta"
    assert len(google.posts) == posts

    import providers
    client = providers.get_provider_profile("google-ai-ultra").create_client(
        api_key=result.api_key, base_url=result.base_url)
    assert type(client).__name__ == "GoogleAccountClient"


def test_a_switch_without_a_sign_in_is_refused_with_the_way_to_sign_in(google):
    from hermes_cli.model_switch import switch_model
    result = switch_model("gemini-4-neon", "openrouter", "some/model", explicit_provider="google-ai-ultra")
    assert result.success is False and result.target_provider == "google-ai-ultra"
    assert "not signed in" in result.error_message and "hermes auth add google-ai-ultra" in result.error_message
    assert "openrouter" not in (result.base_url or "")


def test_the_runtime_never_resolves_this_route_to_another_provider(home, monkeypatch):
    from hermes_cli.auth import AuthError
    from hermes_cli.runtime_provider import resolve_runtime_provider
    monkeypatch.setenv("OPENROUTER_API_KEY", "sk-or-test-key-that-must-not-be-used")
    fakes.install(monkeypatch, home, enabled=True)
    with pytest.raises(AuthError) as signed_out:
        resolve_runtime_provider(requested="google-ai-ultra")
    assert "not signed in" in str(signed_out.value)
    fakes.set_enabled(home, False)
    with pytest.raises(AuthError) as off:
        resolve_runtime_provider(requested="google-ai-ultra")
    assert "google_ai_ultra.enabled" in str(off.value)
    # Other providers still reach the OpenRouter default as before.
    assert resolve_runtime_provider(requested="openrouter")["provider"] == "openrouter"
