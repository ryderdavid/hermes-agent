"""An Ollama run route loads at its context cap, and a cap change withdraws the route
(hermes-agent-dkt.70).

dkt.59 sends the cap as ``options.num_ctx``, which Ollama ignores on its OpenAI-compatible endpoint:
the model loaded at 262144 tokens. Qualification now loads the model the way a worker would (one
``/v1`` request) and reads Ollama's ``/api/ps``; a load at any other window fails the route, with
the capped-variant fix. A route's cap is recorded in its qualification evidence and compared at
admission, so changing it needs a requalification. Ollama itself is faked here; the live check is
in the bead report.
"""

from __future__ import annotations

import json

import pytest

from agent.route_context_cap import clear_route_context_lengths
from hermes_cli import kanban_db as kb
from hermes_cli import kanban_epic_routes as registry
from hermes_cli import kanban_route_ollama_cap as cap
from hermes_cli import kanban_route_qualification as q
from tests.hermes_cli.test_kanban_route_context_cap import OLLAMA_URL, _config, _spec
from tests.hermes_cli.test_kanban_epic_run_routes import conn, kanban_home
from tests.hermes_cli.test_kanban_route_qualification import FakeHarness, fake_bin

pytestmark = pytest.mark.usefixtures("epic_beads_healthy")


@pytest.fixture(autouse=True)
def _clean_registry():
    clear_route_context_lengths()
    yield
    clear_route_context_lengths()


class FakeOllama:
    """Ollama's ``/v1/chat/completions`` and ``/api/ps``: a request loads the model at ``loads_at``."""

    def __init__(self, loads_at, *, ollama=True):
        self.loads_at, self.ollama, self.posts, self.loaded = loads_at, ollama, [], {}

    def post(self, url, payload, timeout):
        self.posts.append((url, payload))
        self.loaded[payload["model"]] = self.loads_at
        return {"choices": [{"message": {"content": ""}}]}

    def get(self, url, timeout):
        assert url == "http://127.0.0.1:11434/api/ps"
        return {"models": [{"name": m, "model": m, "context_length": c} for m, c in self.loaded.items()]}

    def check(self, endpoint, model, context_length):
        return cap.served_context(endpoint, model, context_length, post=self.post, get=self.get,
                                  is_ollama=lambda _endpoint: self.ollama)


class ServedHarness(FakeHarness):
    """A host-tools factory with the served-context check, as ``harness_for`` builds it."""

    def __init__(self, ollama, **kw):
        super().__init__(**kw)
        self.served_context = ollama.check


# --------------------------------------------------------------------------
# Acceptance: an Ollama run route qualifies only when Ollama loads it at its cap
# --------------------------------------------------------------------------

def test_a_model_ollama_loads_past_the_cap_fails_qualification_with_the_fix(conn, kanban_home, fake_bin):
    ollama = FakeOllama(262144)
    harness = ServedHarness(ollama)
    result = q.run_suite(conn, _spec(_config(), "ollama"), None, harness)

    assert not result.passed and not harness.entered  # nothing else runs on a model loaded uncapped
    (url, payload), = ollama.posts
    assert url == "http://127.0.0.1:11434/v1/chat/completions" and payload["model"] == "ornith:9b"
    assert payload["max_tokens"] == 1
    assert "loaded ornith:9b at 262144 tokens, not the route's context_length 65536" in result.problem
    assert "PARAMETER num_ctx 65536" in result.problem and "ollama create ornith:9b-ctx64k" in result.problem
    assert "OLLAMA_CONTEXT_LENGTH=65536" in result.problem
    row = conn.execute("SELECT result, evidence FROM epic_run_route_qualifications ORDER BY id DESC LIMIT 1").fetchone()
    evidence = json.loads(row["evidence"])
    assert row["result"] == "failed" and evidence["served_context_length"] == 262144
    assert "loaded by the server at: 262144" in q.format_report(result)
    assert not registry.load_catalog(conn, _config()).status("local-ollama", "ornith:9b").offered


def test_a_capped_variant_that_loads_at_the_cap_qualifies(conn, kanban_home, fake_bin):
    config = _config(plan_models=["ornith:9b-ctx64k"])
    ollama = FakeOllama(65536)
    harness = ServedHarness(ollama)
    result = q.run_suite(conn, _spec(config, "ollama"), None, harness)
    assert result.passed and harness.entered and result.served_context_length == 65536
    assert registry.load_catalog(conn, config).status("local-ollama", "ornith:9b-ctx64k").offered


def test_routes_that_are_not_on_ollama_or_uncapped_are_not_probed():
    other = FakeOllama(262144, ollama=False)
    assert other.check(OLLAMA_URL, "m", 65536) == (None, None) and other.posts == []
    ollama = FakeOllama(262144)
    assert ollama.check(OLLAMA_URL, "m", None) == (None, None)
    assert ollama.check("process://claude", "m", 65536) == (None, None) and ollama.posts == []


def test_a_model_ollama_does_not_list_after_the_request_fails_the_check():
    ollama = FakeOllama(65536)
    ollama.get = lambda url, timeout: {"models": []}
    loaded, problem = ollama.check(OLLAMA_URL, "ornith:9b", 65536)
    assert loaded is None and "does not list it as loaded" in problem


def test_harness_for_gives_host_tools_routes_the_served_context_check(monkeypatch):
    from hermes_cli import kanban_route_qualification_host as host

    def factory(spec, model):
        raise AssertionError("not built here")
    monkeypatch.setattr(host, "host_tools_factory", lambda config, driver: factory)
    built = q.harness_for(_spec(_config(), "ollama"), {}, "scripted")
    assert built.served_context is cap.served_context


# --------------------------------------------------------------------------
# Acceptance: a cap change requires requalification
# --------------------------------------------------------------------------

def test_changing_a_routes_context_length_withdraws_it_until_requalified(conn, kanban_home, fake_bin):
    assert q.run_suite(conn, _spec(_config(), "ollama"), None, FakeHarness()).passed
    assert registry.load_catalog(conn, _config()).status("local-ollama", "ornith:9b").offered

    raised = _config(context_length=98304)
    status = registry.load_catalog(conn, raised).status("local-ollama", "ornith:9b")
    assert not status.offered and status.reason == registry.VERSION_MISMATCH
    assert "qualified with context_length 65536, and the allowlist now gives 98304" in status.detail
    assert "requalify with `hermes kanban qualify-route ollama --model ornith:9b`" in status.detail

    assert q.run_suite(conn, _spec(raised, "ollama"), None, FakeHarness()).passed
    assert registry.load_catalog(conn, raised).status("local-ollama", "ornith:9b").offered
    assert not registry.load_catalog(conn, _config()).status("local-ollama", "ornith:9b").offered


def test_a_record_from_before_caps_were_recorded_does_not_qualify_a_capped_route(conn, kanban_home, fake_bin):
    q.run_suite(conn, _spec(_config(), "ollama"), None, FakeHarness())
    with kb.write_txn(conn):  # the evidence an uncapped (pre-dkt.59) qualification wrote
        row = conn.execute("SELECT id, evidence FROM epic_run_route_qualifications ORDER BY id DESC LIMIT 1").fetchone()
        evidence = json.loads(row["evidence"])
        evidence.pop("context_length")
        conn.execute("UPDATE epic_run_route_qualifications SET evidence = ? WHERE id = ?",
                     (json.dumps(evidence), row["id"]))
    status = registry.load_catalog(conn, _config()).status("local-ollama", "ornith:9b")
    assert not status.offered and "qualified with context_length no cap" in status.detail
