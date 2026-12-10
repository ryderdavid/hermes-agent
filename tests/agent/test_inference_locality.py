"""Which models run on the owner's own network (surface-guardrails-and-baseline GB-D3, task 1.1): where
inference runs decides, never where the harness runs. A config ``local:`` key overrides."""

from types import SimpleNamespace

import pytest

from agent.inference_locality import agent_is_local, is_local_inference, runtime_is_local, served_on_owner_network
from providers import get_provider_profile
from providers.base import ProviderProfile

NO_CONFIG: dict = {}


def test_the_profile_flag_names_lm_studio_local_and_leaves_custom_to_its_address():
    assert ProviderProfile(name="x").local is False  # a named provider is a cloud service unless it says so
    assert get_provider_profile("lmstudio").local is True
    assert get_provider_profile("custom").local is None
    assert get_provider_profile("ollama").local is None  # the alias resolves to ``custom``
    assert get_provider_profile("openrouter").local is False


def test_lm_studio_is_local_wherever_its_server_is():
    assert is_local_inference("lmstudio", "http://127.0.0.1:1234/v1", config=NO_CONFIG)
    assert is_local_inference("lmstudio", "", config=NO_CONFIG)


@pytest.mark.parametrize("url", [
    "http://127.0.0.1:8080/v1", "http://localhost:11434/v1", "http://[::1]:8000/v1",  # loopback
    "http://192.168.1.20:1234/v1", "http://10.0.0.5/v1", "http://172.16.4.2:8000",  # RFC 1918
    "http://169.254.10.1:8000/v1",  # link-local
    "http://100.101.102.103:1234/v1", "http://100.64.0.1/v1",  # Tailscale CGNAT 100.64.0.0/10
    "http://mac-studio.tail1234.ts.net:1234/v1", "http://mac-studio:1234/v1",  # tailnet names
    "192.168.1.20:1234/v1",  # no scheme
])
def test_a_custom_endpoint_on_the_owners_network_is_local(url):
    assert is_local_inference("custom", url, config=NO_CONFIG), url


def test_a_local_ollama_is_local():
    assert is_local_inference("custom", "http://localhost:11434/v1", requested_provider="ollama", config=NO_CONFIG)
    assert is_local_inference("ollama", "http://192.168.1.9:11434/v1", config=NO_CONFIG)


@pytest.mark.parametrize("url", [
    "https://api.openai.com/v1", "https://openrouter.ai/api/v1", "http://8.8.8.8/v1",
    "http://100.128.0.1/v1",  # just past the CGNAT block
    "acp://agy", "acp://agent", "",  # a process the harness launches, or nothing: not an address
])
def test_a_custom_endpoint_elsewhere_is_not_local(url):
    assert not is_local_inference("custom", url, config=NO_CONFIG), url
    assert not served_on_owner_network(url)


@pytest.mark.parametrize("provider,url", [
    ("anthropic", "https://api.anthropic.com"),
    ("openai-codex", "https://chatgpt.com/backend-api/codex"),
    ("openrouter", "https://openrouter.ai/api/v1"),
    ("antigravity-acp", "acp://agy"),  # Gemini through a CLI on the Mac Studio is still a cloud model
    ("claude-subscription-directsdk-experimental", ""),
    ("ollama-cloud", "https://ollama.com/v1"),
])
def test_cloud_models_driven_from_the_mac_studio_are_not_local(provider, url):
    assert not is_local_inference(provider, url, config=NO_CONFIG)


def test_a_named_cloud_provider_stays_cloud_behind_a_local_address():
    """The flag decides for a named provider; only ``custom`` (or an unknown one) is judged by address."""
    assert not is_local_inference("openrouter", "http://127.0.0.1:4000/v1", config=NO_CONFIG)


def test_config_marks_a_private_address_provider_not_local():
    config = {"providers": {"gpu-proxy": {"base_url": "http://192.168.1.50:4000/v1", "local": False}}}
    assert not is_local_inference("custom", "http://192.168.1.50:4000/v1", requested_provider="gpu-proxy",
                                  config=config)
    # A bare ``custom`` route at that URL takes the same entry.
    assert not is_local_inference("custom", "http://192.168.1.50:4000/v1", config=config)
    # Without the key it is local.
    del config["providers"]["gpu-proxy"]["local"]
    assert is_local_inference("custom", "http://192.168.1.50:4000/v1", requested_provider="gpu-proxy", config=config)


def test_config_override_on_a_legacy_entry_and_on_a_built_in():
    legacy = {"custom_providers": [{"name": "Box", "base_url": "http://10.0.0.7:8000/v1", "local": False}]}
    assert not is_local_inference("custom", "http://10.0.0.7:8000/v1", requested_provider="Box", config=legacy)
    lan_name = {"providers": {"studio": {"base_url": "https://llm.example.org/v1", "local": True}}}
    assert is_local_inference("custom", "https://llm.example.org/v1", requested_provider="studio", config=lan_name)
    assert not is_local_inference("lmstudio", "http://127.0.0.1:1234/v1",
                                  config={"providers": {"lmstudio": {"local": False}}})
    # Anything but a boolean is no override.
    assert is_local_inference("lmstudio", "", config={"providers": {"lmstudio": {"local": "no"}}})


def test_runtime_and_agent_views():
    assert runtime_is_local({"provider": "lmstudio", "base_url": "http://127.0.0.1:1234/v1"}, config=NO_CONFIG)
    assert not runtime_is_local({"provider": "openrouter", "base_url": "https://openrouter.ai/api/v1"},
                                config=NO_CONFIG)
    assert not runtime_is_local(None) and not agent_is_local(None)
    # A fallback rebinds the agent's provider and base URL in place (agent.route_binding).
    agent = SimpleNamespace(provider="openrouter", requested_provider="openrouter",
                            base_url="https://openrouter.ai/api/v1")
    assert not agent_is_local(agent, config=NO_CONFIG)
    agent.provider = agent.requested_provider = "custom"
    agent.base_url = "http://100.90.1.2:1234/v1"
    assert agent_is_local(agent, config=NO_CONFIG)
