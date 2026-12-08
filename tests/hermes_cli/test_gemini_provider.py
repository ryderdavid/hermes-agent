"""Tests for Google AI Studio (Gemini) provider integration."""

import pytest
from unittest.mock import patch, MagicMock

from hermes_cli.auth import resolve_provider, resolve_api_key_provider_credentials
from hermes_cli.models import normalize_provider
from hermes_cli.model_normalize import normalize_model_for_provider, detect_vendor
from agent.models_dev import list_agentic_models


# ── Provider Registry ──



# ── Provider Aliases ──

PROVIDER_ENV_VARS = (
    "OPENROUTER_API_KEY", "OPENAI_API_KEY", "ANTHROPIC_API_KEY",
    "GOOGLE_API_KEY", "GEMINI_API_KEY", "GEMINI_BASE_URL",
    "GLM_API_KEY", "ZAI_API_KEY", "KIMI_API_KEY",
    "MINIMAX_API_KEY", "DEEPSEEK_API_KEY",
)

@pytest.fixture(autouse=True)
def _clean_provider_env(monkeypatch):
    for var in PROVIDER_ENV_VARS:
        monkeypatch.delenv(var, raising=False)


@pytest.fixture
def gemini_route_on(monkeypatch):
    """Route B turned on (agent/gemini_route.py); its key is a 1Password reference, never an env var."""
    from agent import gemini_route
    monkeypatch.setattr(gemini_route, "_load_config", lambda: {"providers": {"gemini": {"enabled": True}}})
    monkeypatch.setattr(gemini_route, "key_state", lambda: "unknown")
    return gemini_route


class TestGeminiAliases:
    def test_explicit_gemini(self):
        assert resolve_provider("gemini") == "gemini"



    def test_normalize_provider(self):
        assert normalize_provider("google") == "gemini"
        assert normalize_provider("gemini") == "gemini"
        assert normalize_provider("google-ai-studio") == "gemini"


# ── Auto-detection ──

class TestGeminiAutoDetection:
    def test_auto_skips_an_env_key_while_route_b_is_off(self, monkeypatch):
        """GR13: a disabled route is never auto-selected, whatever key the environment holds."""
        monkeypatch.setenv("GOOGLE_API_KEY", "test-google-key")
        monkeypatch.setenv("DEEPSEEK_API_KEY", "test-deepseek-key")
        assert resolve_provider("auto") == "deepseek"


    def test_env_keys_never_supply_the_route_b_key(self, monkeypatch, gemini_route_on):
        """Route B's key comes from 1Password Connect: env keys neither enable nor key it (GR13, GR14)."""
        monkeypatch.setenv("GOOGLE_API_KEY", "primary-key")
        monkeypatch.setenv("GEMINI_API_KEY", "alias-key")
        creds = resolve_api_key_provider_credentials("gemini")
        assert creds["api_key"] == gemini_route_on.ROUTE_KEY_PLACEHOLDER
        assert creds["source"] == "1password-connect"


# ── Credential Resolution ──

class TestGeminiCredentials:
    def test_route_off_resolves_no_key_even_with_env_keys(self, monkeypatch):
        monkeypatch.setenv("GOOGLE_API_KEY", "google-secret")
        monkeypatch.setenv("GEMINI_API_KEY", "gemini-secret")
        creds = resolve_api_key_provider_credentials("gemini")
        assert creds["provider"] == "gemini"
        assert creds["api_key"] == ""
        assert creds["base_url"] == "https://generativelanguage.googleapis.com/v1beta"

    def test_runtime_gemini(self, monkeypatch, gemini_route_on):
        monkeypatch.setenv("GOOGLE_API_KEY", "google-key")
        from hermes_cli.runtime_provider import resolve_runtime_provider
        result = resolve_runtime_provider(requested="gemini")
        assert result["provider"] == "gemini"
        assert result["api_mode"] == "chat_completions"
        assert result["api_key"] == gemini_route_on.ROUTE_KEY_PLACEHOLDER
        assert result["base_url"] == "https://generativelanguage.googleapis.com/v1beta"


# ── Model Catalog ──



# ── Model Normalization ──

class TestGeminiModelNormalization:


    def test_gemma_vendor_detection(self):
        assert detect_vendor("gemma-4-31b-it") == "google"


    def test_gemma_aggregator_prepends_vendor(self):
        result = normalize_model_for_provider("gemma-4-31b-it", "openrouter")
        assert result == "google/gemma-4-31b-it"


# ── Context Length ──



# ── Agent Init (no SyntaxError) ──

class TestGeminiAgentInit:

    def test_gemini_agent_uses_chat_completions(self, monkeypatch, gemini_route_on):
        """Gemini still reports chat_completions even though the transport is native."""
        with patch("agent.gemini_metered_client.MeteredGeminiClient") as mock_client:
            mock_client.return_value = MagicMock()
            from run_agent import AIAgent
            agent = AIAgent(
                model="gemini-2.5-flash",
                provider="gemini",
                api_key=gemini_route_on.ROUTE_KEY_PLACEHOLDER,
                base_url="https://generativelanguage.googleapis.com/v1beta",
            )
            assert agent.api_mode == "chat_completions"
            assert agent.provider == "gemini"



    def test_gemini_resolve_provider_client_uses_native_client(self, monkeypatch, gemini_route_on):
        """resolve_provider_client('gemini') should build route B's metered native client (background allowed)."""
        monkeypatch.setattr(gemini_route_on, "_load_config", lambda: {"providers": {"gemini": {
            "enabled": True, "allow": {"background": True}}}})
        with patch("agent.gemini_metered_client.MeteredGeminiClient") as mock_client, \
             patch("agent.auxiliary_client.OpenAI") as mock_openai:
            mock_client.return_value = MagicMock()
            from agent.auxiliary_client import resolve_provider_client
            resolve_provider_client("gemini")
        assert mock_client.called
        mock_openai.assert_not_called()


# ── models.dev Integration ──

class TestGeminiModelsDev:




    def test_list_agentic_models_with_mock_data(self):
        """list_agentic_models filters correctly from mock models.dev data."""
        mock_data = {
            "google": {
                "models": {
                    "gemini-3-flash-preview": {"tool_call": True},
                    "gemini-2.5-pro": {"tool_call": True},
                    "gemini-embedding-001": {"tool_call": False},
                    "gemini-2.5-flash-preview-tts": {"tool_call": False},
                    "gemini-live-2.5-flash": {"tool_call": True},
                    "gemini-2.5-flash-preview-04-17": {"tool_call": True},
                    "gemma-4-31b-it": {"tool_call": True},
                }
            }
        }
        with patch("agent.models_dev.fetch_models_dev", return_value=mock_data):
            result = list_agentic_models("gemini")
        assert "gemini-3-flash-preview" in result
        assert "gemini-2.5-pro" in result
        assert "gemma-4-31b-it" not in result
        # Filtered out:
        assert "gemini-embedding-001" not in result      # no tool_call
        assert "gemini-2.5-flash-preview-tts" not in result  # no tool_call
        assert "gemini-live-2.5-flash" not in result     # noise: live-
        assert "gemini-2.5-flash-preview-04-17" not in result  # noise: dated preview

