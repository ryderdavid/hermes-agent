"""The fork's side of the ``google-ai-ultra`` provider (spec: google-ai-ultra): it registers beside
the fork's own ``gemini`` and ``solstice`` plugins without touching them, it is off until the owner
turns it on, the client id is never embedded, each model clamps to its own thinking levels, and a
monthly-allowance 429 pauses the provider while an RPM 429 is retried.

Everything is offline: the Portal config route and Google's endpoints are the fakes in
``_google_ai_ultra_fakes``; inference responses are canned ``httpx.MockTransport`` replies.
"""

from __future__ import annotations

import httpx
import pytest

import providers
from tests.plugins.model_providers import _google_ai_ultra_fakes as fakes

MONTHLY = {"error": {"code": "too_many_requests",
                     "message": "You've reached your monthly Google AI Ultra allowance in third-party apps."}}
BUSY = {"error": {"code": "too_many_requests", "message": "Busy"}}
OK = {"id": "i1", "status": "completed",
      "steps": [{"type": "model_output", "content": [{"type": "text", "text": "hello"}]}],
      "usage": {"total_input_tokens": 1, "total_output_tokens": 1, "total_tokens": 2}}


@pytest.fixture
def home(tmp_path, monkeypatch):
    home = tmp_path / "hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    yield home
    fakes.plugin("fork").clear_pause()


def _profile():
    return providers.get_provider_profile("google-ai-ultra")


def _client(handler, sleeps):
    ac = fakes.plugin("account_client")
    ep = fakes.plugin("error_policy")
    return ac.GoogleAccountClient(
        api_key=fakes.FAKE_ACCESS, http_client=httpx.Client(transport=httpx.MockTransport(handler)),
        cooldown_tracker=ep.QuotaCooldownTracker(), account_scope="acct", sleep=sleeps.append, jitter=lambda: 0.0)


def _ask(client, model="gemini-4-hydrogen"):
    return client.chat.completions.create(model=model, messages=[{"role": "user", "content": "hi"}])


# ── registration ─────────────────────────────────────────────────────────────────────────────────

def test_it_registers_beside_the_forks_gemini_and_solstice_without_replacing_them(home):
    ultra = _profile()
    assert ultra.name == "google-ai-ultra" and ultra.display_name == "Google AI Ultra plan"
    assert providers.get_provider_profile("google-account") is ultra
    # The fork's own providers keep their names, aliases and code.
    gemini, solstice = providers.get_provider_profile("gemini"), providers.get_provider_profile("solstice")
    assert type(gemini).__module__ == "plugins.model_providers.gemini"
    assert solstice.name == "solstice" and providers.get_provider_profile("solstice-oauth") is solstice
    assert type(solstice).__module__ == "plugins.model_providers.solstice"
    assert providers.get_provider_profile("antigravity") is not None
    # Upstream's second profile (the Gemini API key one) did not come along.
    owners = {p.name for p in providers.list_providers()
              if type(p).__module__.startswith("plugins.model_providers.google_ai_ultra")}
    assert owners == {"google-ai-ultra"}


def test_the_five_models_and_flash_lite_for_background_work(home):
    from agent.auxiliary_client import _get_aux_model_for_provider
    ultra = _profile()
    assert tuple(ultra.fallback_models) == (
        "gemini-4-hydrogen", "gemini-4-neon", "gemini-4-carbon", "gemini-3.5-flash-lite", "gemini-flash-lite-latest")
    assert _get_aux_model_for_provider("google-ai-ultra") == "gemini-flash-lite-latest"
    # Only for this provider: the fork's Gemini API route keeps its own auxiliary model.
    assert _get_aux_model_for_provider("gemini") == providers.get_provider_profile("gemini").default_aux_model
    assert providers.get_provider_profile("gemini").default_aux_model != ""


# ── the owner's switch ───────────────────────────────────────────────────────────────────────────

def test_off_by_default_nothing_is_listed_or_contacted(home, monkeypatch):
    from hermes_cli.auth_constants import AuthError
    from hermes_cli.config import load_config
    from hermes_cli.google_ai_ultra import enabled
    fake = fakes.install(monkeypatch, home, enabled=False)
    (home / "config.yaml").unlink()  # a fresh install: the default itself is off

    assert load_config()["google_ai_ultra"] == {"enabled": False} and enabled() is False
    ultra = _profile()
    assert "google-ai-ultra" in providers.unlisted_provider_names()
    assert ultra.account_status() == {"logged_in": False, "source": None}
    from types import SimpleNamespace
    for refused in (ultra.start_pkce_login, lambda: ultra.create_client(api_key="x"),
                    lambda: ultra.refresh_credential(SimpleNamespace(refresh_token="1//x", extra={})),
                    lambda: ultra.disconnect_account(mode="disconnect"),
                    lambda: ultra.auth_handler("add", SimpleNamespace(provider="google-ai-ultra", no_browser=True))):
        with pytest.raises(AuthError) as err:
            refused()
        assert err.value.code == "google_ai_ultra_off" and "google_ai_ultra.enabled" in str(err.value)
    assert fake.gets == [] and fake.posts == []


@pytest.mark.parametrize("value", ["yes", "1", '"true"'])
def test_only_a_literal_true_turns_it_on(home, value):
    from hermes_cli.google_ai_ultra import enabled
    (home / "config.yaml").write_text(f"google_ai_ultra:\n  enabled: {value}\n")
    assert enabled() is (value == "yes")  # YAML reads a bare yes as true; quoted or numeric values stay off


def test_turned_on_it_is_listed(home, monkeypatch):
    fakes.install(monkeypatch, home, enabled=True)
    assert "google-ai-ultra" not in providers.unlisted_provider_names()


# ── the client id is fetched, never embedded ─────────────────────────────────────────────────────

def test_the_client_id_comes_from_the_portal_fetch_in_memory_only(home, monkeypatch, caplog):
    fake = fakes.install(monkeypatch, home, enabled=True)
    auth, fork = fakes.plugin("account_auth"), fakes.plugin("fork")
    assert auth.DEFAULT_GOOGLE_DESKTOP_CLIENT_ID == ""
    with caplog.at_level("DEBUG"):
        fork.prime_client_default()
        fork.prime_client_default()
    assert auth.DEFAULT_GOOGLE_DESKTOP_CLIENT_ID == fakes.FAKE_CLIENT_ID
    assert len(fake.gets) == 1 and fake.gets[0] == auth.DEFAULT_GOOGLE_DESKTOP_CONFIG_URL
    assert fakes.FAKE_CLIENT_ID not in caplog.text and fakes.FAKE_CLIENT_SECRET not in caplog.text
    written = "".join(p.read_text(errors="ignore") for p in home.rglob("*") if p.is_file())
    assert fakes.FAKE_CLIENT_ID not in written and fakes.FAKE_CLIENT_SECRET not in written


def test_an_owner_supplied_client_is_used_and_the_portal_is_not_asked(home, monkeypatch):
    fake = fakes.install(monkeypatch, home, enabled=True)
    monkeypatch.setenv("GOOGLE_OAUTH_CLIENT_ID", "owner-client.apps.example.test")
    monkeypatch.setenv("GOOGLE_OAUTH_CLIENT_SECRET", "GOCSPX-owner-secret-for-tests")
    auth = fakes.plugin("account_auth")
    fakes.plugin("fork").prime_client_default()
    assert auth.DEFAULT_GOOGLE_DESKTOP_CLIENT_ID == "" and fake.gets == []
    started = _profile().start_pkce_login()
    try:
        assert "client_id=owner-client.apps.example.test" in started["session"].auth_url and fake.gets == []
    finally:
        started["session"].close()


# ── thinking levels ──────────────────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("model, levels, default", [
    ("gemini-4-hydrogen", ("low", "medium", "high", "xhigh"), "high"),
    ("gemini-4-neon", ("low", "medium", "high", "xhigh"), "high"),
    ("gemini-4-carbon", ("low", "medium", "high"), "medium"),
    ("gemini-3.5-flash-lite", ("minimal", "low", "medium", "high"), "low"),
    ("gemini-flash-lite-latest", ("minimal", "low", "medium", "high"), "low"),
])
def test_each_model_offers_and_sends_only_its_own_thinking_levels(home, model, levels, default):
    ultra = _profile()
    assert tuple(ultra.setup_reasoning_efforts(model)) == levels

    def sent(effort):
        config = {"effort": effort} if effort else None
        return ultra.build_extra_body(model=model, reasoning_config=config)["thinking_config"]["thinkingLevel"]

    assert sent(None) == default
    for effort in ("minimal", "low", "medium", "high", "xhigh", "max"):
        assert sent(effort) in levels
    assert sent("minimal") == levels[0]                      # below the floor: the lowest level
    assert sent("max") == sent("xhigh") == levels[-1]        # above the ceiling: the highest level
    assert sent("medium") == "medium"
    assert ultra.build_extra_body(model=model, reasoning_config={"enabled": False})["thinking_config"] == {
        "includeThoughts": False, "thinkingLevel": levels[0]}


# ── 429: monthly allowance pauses, RPM retries ───────────────────────────────────────────────────

def test_a_monthly_allowance_429_pauses_the_provider_and_never_switches_provider(home, monkeypatch):
    from agent.error_classifier import FailoverReason, classify_api_error
    fakes.install(monkeypatch, home, enabled=True)
    fork = fakes.plugin("fork")
    calls, sleeps = [], []

    def handler(request):
        calls.append(request)
        return httpx.Response(429, headers={"Retry-After": "86400"}, json=MONTHLY)
    client = _client(handler, sleeps)
    with pytest.raises(Exception) as err:
        _ask(client)
    assert len(calls) == 1 and sleeps == []                  # not retried
    verdict = classify_api_error(err.value, provider="google-ai-ultra", model="gemini-4-hydrogen")
    assert verdict.reason == FailoverReason.rate_limit
    assert verdict.retryable is False and verdict.should_fallback is False
    assert verdict.error_context["hook_declines_fallback"] is True
    assert "monthly Google AI Ultra allowance" in str(err.value) and "1 day" in str(err.value)
    until, reason = fork.pause_state()
    assert until and until.endswith("Z") and "monthly Google AI Ultra allowance" in reason
    assert _profile().subscription_route_state()["paused_until"] == until
    # The other models share the allowance: no request goes out for them while paused.
    with pytest.raises(Exception) as again:
        _ask(client, "gemini-4-carbon")
    assert again.value.details["from_cooldown"] is True and len(calls) == 1


def test_a_monthly_429_without_timing_stores_no_pause(home, monkeypatch):
    from agent.error_classifier import classify_api_error
    fakes.install(monkeypatch, home, enabled=True)
    client = _client(lambda request: httpx.Response(429, json=MONTHLY), [])
    with pytest.raises(Exception) as err:
        _ask(client)
    verdict = classify_api_error(err.value, provider="google-ai-ultra", model="gemini-4-hydrogen")
    assert verdict.retryable is False and verdict.error_context["hook_declines_fallback"] is True
    assert fakes.plugin("fork").pause_state() == (None, None)


def test_an_rpm_429_backs_off_and_retries_without_a_pause(home, monkeypatch):
    fakes.install(monkeypatch, home, enabled=True)
    replies = [httpx.Response(429, headers={"Retry-After": "3"}, json=BUSY),
               httpx.Response(429, headers={"Retry-After": "5"}, json=BUSY), httpx.Response(200, json=OK)]
    sleeps: list[float] = []
    client = _client(lambda request: replies.pop(0), sleeps)
    answer = _ask(client)
    assert answer.choices[0].message.content == "hello"
    assert sleeps == [3.0, 5.0] and replies == []
    assert fakes.plugin("fork").pause_state() == (None, None)


def test_an_rpm_429_that_outlasts_its_retries_stays_retryable_on_this_provider(home, monkeypatch):
    from agent.error_classifier import FailoverReason, classify_api_error
    fakes.install(monkeypatch, home, enabled=True)
    sleeps: list[float] = []
    client = _client(lambda request: httpx.Response(429, headers={"Retry-After": "2"}, json=BUSY), sleeps)
    with pytest.raises(Exception) as err:
        _ask(client)
    assert sleeps == [2.0, 2.0]
    verdict = classify_api_error(err.value, provider="google-ai-ultra", model="gemini-4-hydrogen")
    assert verdict.reason == FailoverReason.rate_limit and verdict.retryable is True
    assert verdict.error_context["hook_declines_fallback"] is True
    assert fakes.plugin("fork").pause_state() == (None, None)


@pytest.mark.parametrize("status", [402, 403])
def test_a_plan_eligibility_refusal_says_so_and_stays_on_this_provider(home, monkeypatch, status):
    from agent.error_classifier import FailoverReason, classify_api_error
    fakes.install(monkeypatch, home, enabled=True)
    body = {"error": {"code": "permission_denied", "message": "Google AI Ultra required"}}
    client = _client(lambda request: httpx.Response(status, json=body), [])
    with pytest.raises(Exception) as err:
        _ask(client)
    assert "Google AI Ultra" in str(err.value) and "https://ai.dev/ultra" in str(err.value)
    verdict = classify_api_error(err.value, provider="google-ai-ultra", model="gemini-4-hydrogen")
    assert verdict.reason == FailoverReason.billing and verdict.retryable is False
    assert verdict.should_fallback is False and verdict.error_context["hook_declines_fallback"] is True
