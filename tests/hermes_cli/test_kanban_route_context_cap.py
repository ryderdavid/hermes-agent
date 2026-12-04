"""A run route's context cap: config, default, and qualification (hermes-agent-dkt.59).

``kanban.run_routes.<route>.context_length`` caps the window of the agent a run worker builds for
that route; a local route defaults to 65536 and a hosted one is uncapped unless it sets one. The
qualification suite runs under the same cap and records it. The agent side is in
``tests/agent/test_route_context_cap.py``; the run worker's policy in
``tests/gateway/test_kanban_run_route_context.py``.
"""

from __future__ import annotations

import copy
import json

import pytest

from agent.route_context_cap import clear_route_context_lengths, route_context_length
from hermes_cli import kanban_epic_routes as registry
from hermes_cli import kanban_route_qualification as q
from tests.hermes_cli.test_kanban_epic_run_routes import KANBAN_CONFIG, conn, kanban_home
from tests.hermes_cli.test_kanban_route_qualification import FakeHarness, fake_bin

pytestmark = pytest.mark.usefixtures("epic_beads_healthy")

OLLAMA_URL = "http://localhost:11434/v1"


def _config(**ollama):
    config = copy.deepcopy(KANBAN_CONFIG)
    config["run_routes"]["ollama"] = {
        "provider": "local-ollama", "lane": "host-tools", "adapter": "chat_completions",
        "api_mode": "chat_completions", "approved": True, "endpoint": OLLAMA_URL,
        "credential_sources": ["*"], "plan_models": ["ornith:9b"], **ollama}
    return config


def _spec(config, name):
    specs, errors = registry.parse_allowlist(config)
    assert not errors, errors
    return next(s for s in specs if s.name == name)


@pytest.fixture(autouse=True)
def _clean_registry():
    clear_route_context_lengths()
    yield
    clear_route_context_lengths()


def test_a_local_route_defaults_to_65536_and_an_explicit_value_wins():
    assert _spec(_config(), "ollama").effective_context_length() == registry.DEFAULT_LOCAL_CONTEXT_LENGTH == 65536
    assert _spec(_config(), "lmstudio").effective_context_length() == 65536
    assert _spec(_config(context_length=98304), "ollama").effective_context_length() == 98304


def test_hosted_and_plugin_routes_are_uncapped_unless_set():
    config = _config()
    assert _spec(config, "codex").effective_context_length() is None
    # process://<plugin> has a dotless "host", which is_local_endpoint alone would call local.
    assert _spec(config, "claude").effective_context_length() is None
    config["run_routes"]["codex"]["context_length"] = 128000
    assert _spec(config, "codex").effective_context_length() == 128000


@pytest.mark.parametrize("bad", [32768, "64K", True, 65536.0])
def test_a_context_length_below_the_floor_or_not_an_integer_makes_the_entry_invalid(bad):
    specs, errors = registry.parse_allowlist(_config(context_length=bad))
    assert "local-ollama" in errors and "context_length" in errors["local-ollama"]
    assert all(s.provider != "local-ollama" for s in specs)


def test_route_context_names_the_endpoint_model_and_cap():
    assert registry.route_context(_config(), "local-ollama", "ornith:9b") == {
        "endpoint": OLLAMA_URL, "model": "ornith:9b", "context_length": 65536}
    assert registry.route_context(_config(), "openai-codex", "gpt-6.2-sol") is None
    assert registry.route_context(_config(), "not-a-route", "m") is None
    assert registry.route_context(_config(), None, None) is None


def test_qualification_runs_under_the_routes_cap_and_records_it(conn, kanban_home, fake_bin):
    seen = []

    class CapHarness(FakeHarness):
        def check(self, name):
            seen.append(route_context_length(OLLAMA_URL, "ornith:9b"))
            return super().check(name)

    spec = _spec(_config(), "ollama")
    result = q.run_suite(conn, spec, None, CapHarness())
    assert result.passed and result.context_length == 65536
    assert seen == [65536] * len(q.CHECKS)
    assert route_context_length(OLLAMA_URL, "ornith:9b") is None  # restored after the suite
    row = conn.execute("SELECT evidence FROM epic_run_route_qualifications WHERE provider = 'local-ollama' "
                       "ORDER BY id DESC LIMIT 1").fetchone()
    assert json.loads(row["evidence"])["context_length"] == 65536
    assert "context length: 65536" in q.format_report(result)


def test_qualifying_a_hosted_route_records_no_cap(conn, kanban_home, fake_bin):
    result = q.run_suite(conn, _spec(_config(), "codex"), None, FakeHarness())
    assert result.passed and result.context_length is None
    assert "context length" not in q.format_report(result)
