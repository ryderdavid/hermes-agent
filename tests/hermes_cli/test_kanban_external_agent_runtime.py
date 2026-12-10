"""An external-agent route resolves from its adapter, not the provider resolver (hermes-agent-0ee.9).

``antigravity-acp`` is not a Hermes provider, so ``resolve_runtime_provider`` refuses it. Before
this fix a qualified Antigravity ACP route was refused at dispatch ("does not resolve: Unknown
provider"); the dispatch tests had replaced the resolver, so nothing caught it.
"""

import pytest

from hermes_cli import kanban_epic_routes as routes

ACP_ENTRY = {"provider": "antigravity-acp", "lane": "external-agent", "adapter": "antigravity_acp",
             "approved": True, "endpoint": "acp://agy", "credential_sources": ["agy"], "vendor_cli": "agy",
             "plan_models": ["gemini-3.1-pro"]}


def _spec(**overrides):
    specs, errors = routes.parse_allowlist({"run_routes": {"antigravity": {**ACP_ENTRY, **overrides}}})
    assert not errors, errors
    return specs[0]


@pytest.fixture(autouse=True)
def _real_resolver():
    routes.set_runtime_resolver(None)
    yield
    routes.set_runtime_resolver(None)


def test_the_provider_resolver_does_not_know_the_acp_provider(monkeypatch):
    calls = []
    monkeypatch.setattr(routes, "_resolve_runtime", lambda p, m: calls.append(p) or {})
    monkeypatch.setattr(routes, "_RESOLVER", routes._resolve_runtime)
    monkeypatch.setattr("agent.transports.antigravity_acp_seal.available", lambda: None)
    assert routes.check_runtime(_spec(), "gemini-3.1-pro") is None
    assert calls == [], "the external-agent lane must not ask the provider resolver"


def test_a_configured_acp_route_is_admitted(monkeypatch):
    monkeypatch.setattr("agent.transports.antigravity_acp_seal.available", lambda: None)
    assert routes.check_runtime(_spec(), "gemini-3.1-pro") is None


def test_no_seal_admits_nothing(monkeypatch):
    monkeypatch.setattr("agent.transports.antigravity_acp_seal.available", lambda: "sandbox-exec is missing")
    problem = routes.check_runtime(_spec(), "gemini-3.1-pro")
    assert problem and "sandbox-exec is missing" in problem


def test_an_unknown_adapter_admits_nothing(monkeypatch):
    monkeypatch.setattr("agent.transports.antigravity_acp_seal.available", lambda: None)
    problem = routes.check_runtime(_spec(adapter="other_acp"), "gemini-3.1-pro")
    assert problem and "no runtime for adapter other_acp" in problem


def test_the_entry_must_still_name_the_approved_endpoint_and_source(monkeypatch):
    monkeypatch.setattr("agent.transports.antigravity_acp_seal.available", lambda: None)
    assert "not the approved acp://elsewhere" in routes.check_runtime(_spec(endpoint="acp://elsewhere"), "gemini-3.1-pro")
    assert "not an approved source" in routes.check_runtime(_spec(credential_sources=["pool:*"]), "gemini-3.1-pro")


def test_a_replaced_resolver_still_decides_in_tests():
    routes.set_runtime_resolver(lambda p, m: {"base_url": "acp://agy", "source": "agy"})
    assert routes.check_runtime(_spec(), "gemini-3.1-pro") is None
    routes.set_runtime_resolver(lambda p, m: {"base_url": "acp://other", "source": "agy"})
    assert routes.check_runtime(_spec(), "gemini-3.1-pro") is not None
