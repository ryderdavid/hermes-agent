"""Route A of openspec gemini-chat-routes, tasks 1.1-1.3: the ``antigravity`` provider, its runtime and locality,
the picker row with its labels and reasons, the model list from the no-prompt probe, and model-id resolution
between Antigravity and the Gemini API. Only the fake ``agy`` (tests/fixtures/fake_agy_acp.py) is ever started;
outgoing network connections are refused."""

from __future__ import annotations

import socket

import pytest

from agent import antigravity_route as route
from tests.agent._antigravity_fixtures import make_agy, read_log, sent_methods


@pytest.fixture(autouse=True)
def _no_network(monkeypatch):
    real = socket.socket.connect

    def refuse(self, address):
        if self.family in (socket.AF_INET, socket.AF_INET6):
            raise OSError("network blocked in the Antigravity route tests")
        return real(self, address)
    monkeypatch.setattr(socket.socket, "connect", refuse)


@pytest.fixture(autouse=True)
def _fresh_cache():
    route.clear_cache()
    yield
    route.clear_cache()


def _config(tmp_path, command, **providers):
    import yaml
    cfg = {"delegation": {"external_workers": {"antigravity": {
        "command": str(command), "startup_timeout_seconds": 5, "cancel_timeout_seconds": 2}}}}
    if providers:
        cfg["providers"] = {"antigravity": providers}
    (tmp_path / "config.yaml").write_text(yaml.safe_dump(cfg), encoding="utf-8")
    return cfg


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    return tmp_path


# -- 1.1 provider profile, runtime, locality ------------------------------------------------------------

def test_profile_names_aliases_and_wire():
    from providers import get_provider_profile
    for name in ("antigravity", "antigravity-acp", "agy"):
        profile = get_provider_profile(name)
        assert profile is not None and profile.name == "antigravity"
    profile = get_provider_profile("antigravity")
    assert profile.api_mode == "antigravity_acp" and profile.base_url == "acp://agy" and profile.local is False


@pytest.mark.parametrize("name", ["antigravity", "agy", "antigravity-acp"])
def test_runtime_resolves_without_a_credential_and_never_to_openrouter(home, monkeypatch, name):
    """Before this change the ladder ended on OpenRouter's key for an unknown route; route A has no key at all."""
    from hermes_cli.runtime_provider import resolve_runtime_provider
    monkeypatch.setenv("OPENROUTER_API_KEY", "sk-or-test-must-not-be-used")
    monkeypatch.setenv("GEMINI_API_KEY", "gemini-test-must-not-be-used")
    runtime = resolve_runtime_provider(requested=name, target_model="gemini-4-neon")
    assert runtime["provider"] == "antigravity" and runtime["api_mode"] == "antigravity_acp"
    assert runtime["base_url"] == "acp://agy" and runtime["api_key"] == "no-key-required"
    assert "openrouter" not in str(runtime) and "test-must-not-be-used" not in str(runtime)


def test_both_routes_are_cloud_through_runtime_is_local(home):
    from agent.inference_locality import runtime_is_local
    from hermes_cli.runtime_provider import resolve_runtime_provider
    assert runtime_is_local(resolve_runtime_provider(requested="antigravity"), config={}) is False
    assert runtime_is_local({"provider": "agy", "base_url": "acp://agy"}, config={}) is False
    gemini = {"provider": "gemini", "base_url": "https://generativelanguage.googleapis.com/v1beta",
              "requested_provider": "gemini"}
    assert runtime_is_local(gemini, config={}) is False


# -- 1.1 / 1.2 picker row and model list ------------------------------------------------------------------

def test_row_not_installed(home):
    _config(home, home / "no-such-agy")
    row = route.inventory_row("anthropic")
    assert row["slug"] == "antigravity" and row["route_labels"] == ["subscription", "experimental"]
    assert row["available"] is False and row["unavailable_reason"] == "Install Antigravity CLI on the Mac"
    assert row["models"] == [] and row["authenticated"] is False


def test_row_older_than_the_tested_version_says_install(home, tmp_path):
    shim, _ = make_agy(tmp_path, "ok", version="1.4.0")
    _config(home, shim)
    assert route.inventory_row()["unavailable_reason"] == "Install Antigravity CLI on the Mac"


def test_row_before_the_first_probe_asks_for_a_refresh_and_starts_nothing(home, tmp_path):
    shim, log = make_agy(tmp_path, "ok")
    _config(home, shim)
    row = route.inventory_row()
    assert row["available"] is False and row["unavailable_reason"] == route.NOT_PROBED
    assert not any(e.get("event") == "spawn" for e in read_log(log))


def test_refresh_probes_the_recorded_handshake_without_a_prompt(home, tmp_path):
    shim, log = make_agy(tmp_path, "ok")
    _config(home, shim)
    row = route.inventory_row("antigravity", refresh=True)
    assert row["available"] is True and row["unavailable_reason"] is None and row["is_current"] is True
    assert row["models"] == list(route.RECORDED_MODELS)  # the 1.5.21 recording, Claude ones included
    assert row["model_names"]["gemini-4-neon"] == "Gemini 4 Neon"
    assert row["model_names"]["claude-opus-5-5"] == "Claude Opus 5.5"
    assert row["reasoning_efforts"] == ["low", "medium", "high", "xhigh"]
    assert row["default_model"] == "gemini-4-neon"  # agy's own current value
    assert row["capabilities"]["gemini-4-carbon"]["supported_efforts"] == ["low", "medium", "high", "xhigh"]
    methods = sent_methods(log)
    assert methods == ["initialize", "session/new", "session/close"]
    assert "session/prompt" not in methods and "authenticate" not in methods
    assert next(e for e in read_log(log) if e["event"] == "recv"
                and e["frame"].get("method") == "session/new")["frame"]["params"]["mcpServers"] == []


def test_cached_list_survives_a_restart_and_a_new_model_appears_after_refresh(home, tmp_path):
    shim, log = make_agy(tmp_path, "ok")
    _config(home, shim)
    route.inventory_row(refresh=True)
    route.clear_cache()  # a gateway restart: only the disk copy is left
    assert route.inventory_row()["models"] == list(route.RECORDED_MODELS)
    assert sent_methods(log).count("initialize") == 1  # a normal read never probes
    newer, _ = make_agy(tmp_path, "new_model", name="agy")  # agy updated in place (same path and version)
    assert newer == shim
    assert "gemini-5-test" in route.inventory_row(refresh=True)["models"]


def test_row_not_signed_in(home, tmp_path):
    shim, log = make_agy(tmp_path, "auth_required")
    _config(home, shim)
    row = route.inventory_row(refresh=True)
    assert row["available"] is False and row["unavailable_reason"] == route.NOT_SIGNED_IN
    assert "authenticate" not in sent_methods(log)
    assert route.inventory_row()["unavailable_reason"] == route.NOT_SIGNED_IN  # kept until the next refresh


def test_row_signed_in_with_an_api_key_is_refused(home, tmp_path):
    shim, log = make_agy(tmp_path, "api_key_signin")
    _config(home, shim)
    row = route.inventory_row(refresh=True)
    assert row["available"] is False and row["unavailable_reason"] == route.API_KEY_SIGN_IN
    assert "authenticate" not in sent_methods(log)


def test_model_options_payload_carries_the_row(home, tmp_path, monkeypatch):
    from hermes_cli import inventory
    shim, _ = make_agy(tmp_path, "ok")
    _config(home, shim)
    monkeypatch.setattr(inventory, "build_models_payload", lambda ctx, **kw: {
        "providers": [{"slug": "antigravity", "name": "generic skeleton", "models": []},
                      {"slug": "anthropic", "name": "Anthropic", "models": ["claude-opus-5-5"]}],
        "model": ctx.current_model, "provider": ctx.current_provider})
    monkeypatch.setattr(inventory, "_apply_limits", lambda rows: None)
    monkeypatch.setattr(inventory, "_apply_usage", lambda rows: None)
    monkeypatch.setattr(inventory, "_prewarm_pricing_async", lambda *a, **k: None)
    ctx = inventory.ConfigContext("anthropic", "claude-opus-5-5", "", {}, [])
    rows = inventory.build_model_options_payload(ctx, refresh=True)["providers"]
    agy_rows = [r for r in rows if r["slug"] == "antigravity"]
    assert len(agy_rows) == 1 and agy_rows[0]["name"] == "Antigravity" and agy_rows[0]["available"] is True
    assert rows[-1]["slug"] == "antigravity"  # not current: listed after the others


def test_the_test_harness_never_probes_the_installed_agy(home, monkeypatch, tmp_path):
    """Belt and braces: with the default command (the owner's real ``agy``) a refresh under the harness reads
    the cache only."""
    shim, log = make_agy(tmp_path, "ok")
    monkeypatch.setattr("tools.external_worker_runtime._resolve_command", lambda command: str(shim))
    _config(home, "agy")
    assert route.inventory_row(refresh=True)["unavailable_reason"] == route.NOT_PROBED
    assert read_log(log) == []


# -- 1.3 model resolution ---------------------------------------------------------------------------------

def _gemini_catalog(monkeypatch, models):
    import hermes_cli.models as models_mod
    real = models_mod._provider_catalog_names
    monkeypatch.setattr(models_mod, "_provider_catalog_names",
                        lambda provider: tuple(models) if provider == "gemini" else real(provider))


def _switch(raw, current_provider, *, explicit=""):
    from hermes_cli.model_switch import switch_model
    return switch_model(raw_input=raw, current_provider=current_provider, current_model="x", current_base_url="",
                        current_api_key="", is_global=False, explicit_provider=explicit)


def test_bare_id_stays_on_antigravity(home, monkeypatch):
    _gemini_catalog(monkeypatch, ["gemini-4-neon"])
    result = _switch("gemini-4-neon", "antigravity")
    assert result.success, result.error_message
    assert result.target_provider == "antigravity" and result.new_model == "gemini-4-neon"
    assert result.api_mode == "antigravity_acp" and result.base_url == "acp://agy"


def test_explicit_provider_picks_each_route(home, monkeypatch):
    _gemini_catalog(monkeypatch, ["gemini-4-neon"])
    result = _switch("gemini-4-neon", "anthropic", explicit="antigravity")
    assert result.success, result.error_message
    assert result.target_provider == "antigravity" and result.api_mode == "antigravity_acp"
    assert route.route_before_detection("gemini-4-neon", "gemini") == ("gemini", None)


def test_an_id_on_both_routes_is_ambiguous_without_a_provider(home, monkeypatch):
    _gemini_catalog(monkeypatch, ["gemini-4-neon"])
    result = _switch("gemini-4-neon", "anthropic")
    assert not result.success
    assert "both Antigravity (Subscription) and the Gemini API (Metered)" in result.error_message
    assert "--provider antigravity" in result.error_message and "--provider gemini" in result.error_message


def test_an_antigravity_id_never_resolves_to_gemini(home, monkeypatch):
    _gemini_catalog(monkeypatch, [])
    assert route.route_after_detection("gemini-pro-orchestrator", "anthropic", "gemini") == ("antigravity", None)
    assert route.route_before_detection("gemini-pro-orchestrator", "openrouter") == (None, None)


def test_a_gemini_id_never_resolves_to_antigravity(home, monkeypatch):
    _gemini_catalog(monkeypatch, ["gemini-4-flash-lite"])
    assert route.route_before_detection("gemini-4-flash-lite", "anthropic") == (None, None)
    assert route.route_after_detection("gemini-4-flash-lite", "anthropic", "gemini") == (None, None)


def test_an_antigravity_chat_never_moves_to_the_metered_route_by_itself(home, monkeypatch):
    _gemini_catalog(monkeypatch, ["gemini-4-flash-lite"])
    provider, refusal = route.route_after_detection("gemini-4-flash-lite", "antigravity", "gemini")
    assert provider is None and "will not move to the metered Gemini API by itself" in refusal


def test_validation_accepts_only_advertised_models(home):
    from hermes_cli.models_validate import validate_requested_model
    assert validate_requested_model("claude-sonnet-5-5", "antigravity", base_url="acp://agy")["accepted"]
    refused = validate_requested_model("gpt-5.6", "antigravity", base_url="acp://agy")
    assert not refused["accepted"] and "does not advertise" in refused["message"]


def test_an_id_on_both_real_routes_is_ambiguous(home):
    """With route B's own Gemini 4 models (agent/gemini_route.py), no catalog patch needed."""
    for model in ("gemini-4-neon", "gemini-4-carbon", "gemini-4-hydrogen"):
        assert route.route_before_detection(model, "anthropic")[1] == route.ambiguous_text(model)
        assert route.route_before_detection(model, "antigravity") == ("antigravity", None)
        assert route.route_before_detection(model, "google") == ("gemini", None)


def test_gemini_routes_get_reports_route_a(home, tmp_path):
    from hermes_cli.gemini_routes import routes_payload
    shim, _ = make_agy(tmp_path, "ok")
    cfg = _config(home, shim)
    before = routes_payload(cfg)["antigravity"]
    assert before["found"] is True and before["signed_in"] is None and before["models"] == []
    route.inventory_row(refresh=True)
    after = routes_payload(cfg)["antigravity"]
    assert after["signed_in"] is True and after["models"] == list(route.RECORDED_MODELS)
    assert after["live_chat_sessions"] == 0 and after["labels"] == ["subscription", "experimental"]


def test_gemini_routes_get_reports_not_signed_in(home, tmp_path):
    from hermes_cli.gemini_routes import routes_payload
    shim, _ = make_agy(tmp_path, "auth_required")
    cfg = _config(home, shim)
    route.inventory_row(refresh=True)
    state = routes_payload(cfg)["antigravity"]
    assert state["signed_in"] is False and state["error"] == route.NOT_SIGNED_IN
