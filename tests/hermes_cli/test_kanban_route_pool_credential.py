"""Qualification and run workers take the credential the pool selects (hermes-agent-dkt.77).

On the owner's host ``qualify-route codex --driver live`` got HTTP 401 on every call while live
chat worked: ``openai-codex`` had two pooled sign-ins, #1 benched as exhausted and #2 current. The
live driver's runtime came from the admission check's resolver, which keeps only the endpoint,
source and api_mode, so the agent was handed no key at all and no pool to rotate through. A run
worker got the selected key but not its pool, so a key rejected mid-attempt could not rotate.

Every credential here is a fake token in a temporary Hermes home.
"""

from __future__ import annotations

import base64
import json
import time
from types import SimpleNamespace

import pytest

import hermes_cli.auth as auth_mod
from hermes_cli import kanban_epic_routes as registry
from hermes_cli import kanban_route_qualification as q

pytestmark = pytest.mark.usefixtures("epic_beads_healthy")

CODEX_URL = "https://chatgpt.com/backend-api/codex"
MODEL = "gpt-6.2-sol"
ROUTE = {"provider": "openai-codex", "lane": "host-tools", "adapter": "codex_responses",
         "api_mode": "codex_responses", "approved": True, "endpoint": CODEX_URL,
         "credential_sources": ["hermes-auth-store", "credential_pool", "manual:*", "device_code"],
         "plan_models": [MODEL]}
RUN_CARD = json.dumps({"task_id": "t_1", "run_worker": {"run_id": "er_1", "task_id": "t_1"}})
ORDINARY_CARD = json.dumps({"task_id": "t_2"})


def _jwt(account: str) -> str:
    def seg(obj: dict) -> str:
        return base64.urlsafe_b64encode(json.dumps(obj).encode()).rstrip(b"=").decode()
    payload = {"exp": int(time.time() + 8 * 3600), "sub": f"user-{account}",
               "https://api.openai.com/auth": {"chatgpt_account_id": f"acct-{account}"}}
    return f"{seg({'alg': 'none'})}.{seg(payload)}.sig"


FIRST, SECOND = _jwt("first"), _jwt("second")


def _entry(entry_id: str, priority: int, token: str, **status) -> dict:
    return {"id": entry_id, "label": entry_id, "auth_type": "oauth", "priority": priority,
            "source": "manual:device_code", "access_token": token, "refresh_token": f"rt-{entry_id}",
            "base_url": CODEX_URL, **status}


def _exhausted_now() -> dict:
    """What ``hermes auth list`` shows as ``exhausted (… left)``: a quota bench still running."""
    now = time.time()
    return {"last_status": "exhausted", "last_status_at": now, "last_error_code": 429,
            "last_error_reason": "usage_limit_reached", "last_error_message": "usage limit reached",
            "last_error_reset_at": now + 3600}


def _write_pool(home, first_status: dict) -> None:
    home.mkdir(parents=True, exist_ok=True)
    (home / "auth.json").write_text(json.dumps({"version": 1, "credential_pool": {"openai-codex": [
        _entry("first", 0, FIRST, **first_status), _entry("second", 1, SECOND)]}}), encoding="utf-8")


def _pool_rows(home) -> dict:
    rows = json.loads((home / "auth.json").read_text(encoding="utf-8"))["credential_pool"]["openai-codex"]
    return {row["id"]: row for row in rows}


@pytest.fixture
def source_home(tmp_path, monkeypatch):
    home = tmp_path / "owner-home"
    monkeypatch.setenv("HERMES_HOME", str(home))
    # No network: an exhausted Codex entry's early-reset probe and every token refresh are stubbed.
    monkeypatch.setattr(auth_mod, "_probe_codex_quota_restored", lambda *a, **k: False)
    monkeypatch.setattr(auth_mod, "_refresh_expired_codex_probe_token", lambda *a, **k: None)

    def no_refresh(*a, **k):
        raise RuntimeError("no network in tests")
    monkeypatch.setattr(auth_mod, "refresh_codex_oauth_pure", no_refresh)
    registry.set_runtime_resolver(None)
    yield home
    registry.set_runtime_resolver(None)


def _spec():
    return q.route_spec({"run_routes": {"codex": dict(ROUTE)}}, "codex")


# --- Qualification --------------------------------------------------------------------------

def test_qualification_takes_the_key_the_pool_selects_not_the_exhausted_first_entry(source_home):
    from hermes_cli.kanban_route_qualification_host import _live_runtime
    _write_pool(source_home, _exhausted_now())

    runtime = _live_runtime(_spec(), MODEL)

    assert runtime["base_url"] == CODEX_URL and runtime["source"] == "manual:device_code"
    assert runtime["api_key"] == SECOND
    pool = runtime["credential_pool"]
    assert pool.provider == "openai-codex" and pool.current().id == "second"


def test_qualification_takes_the_first_entry_by_priority_when_none_is_exhausted(source_home):
    from hermes_cli.kanban_route_qualification_host import _live_runtime
    _write_pool(source_home, {})
    assert _live_runtime(_spec(), MODEL)["api_key"] == FIRST


def test_the_live_agent_is_built_with_the_selected_key_and_the_pool(source_home, monkeypatch):
    from hermes_cli.kanban_route_live_model import LiveAdapter, SourceHomePool
    built = {}

    class Agent:
        def __init__(self, **kwargs):
            built.update(kwargs)
            self.api_mode = kwargs["api_mode"]
    monkeypatch.setattr("run_agent.AIAgent", Agent)
    pool = SourceHomePool(object(), source_home)
    adapter = LiveAdapter(provider="openai-codex", model=MODEL, api_mode="codex_responses", base_url=CODEX_URL,
                          api_key=SECOND, task_key="qualify-t", credential_pool=pool)
    adapter._agent(1)
    assert built["api_key"] == SECOND and built["credential_pool"] is pool


def test_a_rejected_key_in_the_world_rotates_and_the_owners_store_records_it(source_home, tmp_path, monkeypatch):
    """A 401 on the selected key, with the world's private ``HERMES_HOME`` in force, goes through live
    chat's own recovery: the pool rotates to the next entry and the bench is written to the owner's
    credential store, never to a copy in the world."""
    from agent.agent_runtime_helpers import recover_with_credential_pool
    from hermes_cli.kanban_route_live_model import SourceHomePool
    _write_pool(source_home, {})
    runtime = registry.route_credentials(_spec(), MODEL)
    assert runtime["api_key"] == FIRST
    pool = SourceHomePool(runtime["credential_pool"], source_home)
    world = tmp_path / "world-home"
    world.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(world))  # what the qualification world does
    swapped = []
    agent = SimpleNamespace(
        _credential_pool=pool, _credential_pool_entry_id="first", _credential_pool_revert_id=None,
        provider="openai-codex", base_url=CODEX_URL, model=MODEL, api_key=FIRST,
        _is_entitlement_failure=lambda error_context, status_code: False,
        _swap_credential=lambda entry: swapped.append(entry.id))

    recovered, _ = recover_with_credential_pool(agent, status_code=401, has_retried_429=False)

    assert recovered and swapped == ["second"]
    rows = _pool_rows(source_home)
    assert rows["first"]["last_status"] in ("exhausted", "dead") and rows["second"].get("last_status") != "exhausted"
    assert not (world / "auth.json").exists()


# --- Run workers ----------------------------------------------------------------------------

def _policy(kanban_json):
    frozen = {"model": {"provider": "openai-codex", "default": MODEL}}
    return SimpleNamespace(effective=lambda: (frozen, MODEL), request_json="{}", kanban_json=kanban_json)


def _construct(api_key=None):
    return {"api_key": api_key, "fallback_model": [], "ephemeral_system_prompt": None, "prefill_messages": None}


def test_a_run_worker_takes_the_key_the_pool_selects_and_keeps_the_pool(source_home):
    from gateway.session_worker_construct import worker_route
    _write_pool(source_home, _exhausted_now())

    route = worker_route(_policy(RUN_CARD), _construct())

    assert route["api_key"] == SECOND and route["base_url"] == CODEX_URL
    assert route["credential_pool"].provider == "openai-codex"
    assert route["credential_pool"].current().id == "second"


def test_only_a_keyless_run_worker_is_handed_the_pool(source_home):
    from gateway.session_worker_construct import worker_route
    _write_pool(source_home, {})
    assert "credential_pool" not in worker_route(_policy(ORDINARY_CARD), _construct())
    bound = worker_route(_policy(RUN_CARD), _construct(api_key="launch-key"))
    assert bound["api_key"] == "launch-key" and "credential_pool" not in bound
