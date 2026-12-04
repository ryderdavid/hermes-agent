"""The test-only provider fault driver for a real run worker (hermes-agent-dkt.69).

It must never be selectable by a normal config (no ``test_only: true``, the default profile, a card
that is not on an epic run), and when it is installed a real agent's provider request fails the
way the Codex usage-limit 429 does, through the real worker path to a free provider outage.
"""

from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from gateway import session_kanban
from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_dispatch as kbd
from hermes_cli import kanban_route_test_fault as tf
from hermes_cli.kanban_interruptions import free_interruption_count
from tests.hermes_cli.test_kanban_provider_outages import (  # fixtures
    CODEX, _dead_pid, _end_cause, _kwargs, _qualify, _start, conn, installed, kanban_home, outages_installed, resolved, worker,
)

pytestmark = pytest.mark.usefixtures("epic_beads_healthy")

PROFILE = "/home/u/.hermes/profiles/epic-test"
FAULT = {"test_only": True, "kind": "provider_quota", "on_call": 3}


def _config(block):
    return {"kanban": {"run_worker": {"test_fault": block}}}


# --- Never selected by a normal config ----------------------------------------------------------

def test_no_block_means_no_fault():
    assert tf.resolve({}, PROFILE) == (None, None)
    assert tf.resolve({"kanban": {"run_worker": {"image": "x"}}}, PROFILE) == (None, None)


@pytest.mark.parametrize("block", [
    {k: v for k, v in FAULT.items() if k != "test_only"},  # the flag missing
    {**FAULT, "test_only": "yes"},  # only the literal true counts
    {**FAULT, "test_only": 1},
    "provider_quota",
])
def test_a_block_without_the_explicit_test_only_flag_is_refused(block):
    spec, refusal = tf.resolve(_config(block), PROFILE)
    assert spec is None and "test_only: true" in refusal


@pytest.mark.parametrize("home", ["/home/u/.hermes", None])
def test_the_default_profile_never_gets_a_fault(home):
    spec, refusal = tf.resolve(_config(FAULT), home)
    assert spec is None and "default profile" in refusal


@pytest.mark.parametrize("over", [{"kind": "other"}, {"on_call": 0}, {"on_call": "3"}, {"times": 0}])
def test_a_malformed_fault_is_refused(over):
    spec, refusal = tf.resolve(_config({**FAULT, **over}), PROFILE)
    assert spec is None and refusal


def test_the_default_config_carries_no_fault():
    from hermes_cli.config import DEFAULT_CONFIG
    assert tf.resolve(DEFAULT_CONFIG, PROFILE) == (None, None)


def test_an_accepted_fault():
    assert tf.resolve(_config(FAULT), PROFILE) == (tf.FaultSpec("provider_quota", 3, 1), None)


# --- The driver at the provider request -----------------------------------------------------------

class _Transport:
    def __init__(self):
        self.calls = 0

    def request(self, api_kwargs, *a, **k):
        self.calls += 1
        return f"answer {self.calls}"


def _agent():
    real = _Transport()
    return SimpleNamespace(_interruptible_api_call=real.request,
                           _interruptible_streaming_api_call=lambda api_kwargs, on_first_delta=None:
                           real.request(api_kwargs)), real


def test_requests_before_the_nth_reach_the_real_provider_and_the_nth_raises_the_quota_429(conn):
    tid = kb.create_task(conn, title="card")
    agent, real = _agent()
    assert tf.install(agent, tf.FaultSpec("provider_quota", 3), db=str(kb.kanban_db_path()), task_id=tid)

    assert agent._interruptible_api_call({}) == "answer 1"
    assert agent._interruptible_streaming_api_call({}) == "answer 2"
    for _ in range(2):  # a quota wall stays: the loop's own retry meets it again
        with pytest.raises(tf.TestFaultProviderError) as err:
            agent._interruptible_api_call({})
        assert err.value.status_code == 429 and err.value.body["error"]["code"] == "usage_limit_reached"
    assert real.calls == 2


def test_a_streaming_request_that_goes_through_the_plain_one_counts_once(conn):
    """The Codex passthrough: the streaming entry calls ``agent._interruptible_api_call`` inside."""
    tid = kb.create_task(conn, title="card")
    real = _Transport()
    agent = SimpleNamespace(_interruptible_api_call=real.request)
    agent._interruptible_streaming_api_call = lambda api_kwargs, on_first_delta=None: \
        agent._interruptible_api_call(api_kwargs)
    assert tf.install(agent, tf.FaultSpec("provider_quota", 3), db=str(kb.kanban_db_path()), task_id=tid)

    assert [agent._interruptible_streaming_api_call({}) for _ in range(2)] == ["answer 1", "answer 2"]
    with pytest.raises(tf.TestFaultProviderError):
        agent._interruptible_streaming_api_call({})
    assert real.calls == 2


def test_a_card_that_already_faulted_its_times_runs_clean(conn):
    tid = kb.create_task(conn, title="card")
    run_id = kb.claim_task(conn, tid, claimer="host:x").current_run_id
    with kb.write_txn(conn):
        kb._append_event(conn, tid, "provider_outage", {"outage_id": "o1"}, run_id=run_id)
    agent, _real = _agent()
    request = agent._interruptible_api_call

    assert not tf.install(agent, tf.FaultSpec("provider_quota", 1), db=str(kb.kanban_db_path()), task_id=tid)
    assert agent._interruptible_api_call is request


# --- Through the real worker path -------------------------------------------------------------------

def _real_codex_agent():
    """The run worker's agent on the Codex route, with the route's real adapter; its provider
    request is a tripwire, because the fault answers the first request."""
    import run_agent
    agent = run_agent.AIAgent(model=CODEX["model"], provider=CODEX["provider"], api_mode="codex_responses",
                              base_url="https://chatgpt.com/backend-api/codex", api_key="test-fault-driver",
                              quiet_mode=True, max_iterations=4, skip_context_files=True, skip_memory=True,
                              enabled_toolsets=[])
    agent._persist_session = lambda messages, history=None: None
    agent._save_trajectory = lambda *a, **k: None

    def provider(*_a, **_k):  # the fault answers first; reaching here means it was not installed
        raise AssertionError("the provider was reached")
    agent._interruptible_api_call = agent._interruptible_streaming_api_call = provider
    return agent


def _frame(context, home):
    return {"text": "work", "home": home, "policy": {"kanban_json": json.dumps(context)}}


def _profile(tmp_path, block) -> str:
    """A named profile home whose own config.yaml carries ``block`` as its test fault."""
    home = tmp_path / "root" / "profiles" / "epic-test"
    home.mkdir(parents=True)
    (home / "config.yaml").write_text(json.dumps(_config(block)), encoding="utf-8")  # JSON is YAML
    return str(home)


def test_a_real_workers_quota_fault_is_a_free_outage(conn, tmp_path, resolved, worker, outages_installed):
    home = _profile(tmp_path, {**FAULT, "on_call": 1})
    _qualify(conn, CODEX)
    _run_id, cards = _start(conn, _kwargs(tmp_path, issues=("bd-1",)))
    task = worker.claim(cards["bd-1"])
    context = {"db": str(kb.kanban_db_path()), "task_id": task.id, "run_id": task.current_run_id,
               "claim_lock": task.claim_lock, "skills": [], "context": "", "goal_mode": False,
               "goal_text": "g", "goal_max_turns": 2, "run_worker": {"run_id": "boundary"}}
    agent = _real_codex_agent()

    result = session_kanban.run_worker_turns(agent, _frame(context, home), [])

    assert result.get("failed") and "test fault" in str(result.get("error") or result.get("final_response"))
    assert session_kanban.worker_exit_code(kb.kanban_db_path(), {
        "task_id": task.id, "run_id": task.current_run_id, "claim_lock": task.claim_lock,
    }) == kb.KANBAN_RATE_LIMIT_EXIT_CODE
    kbd._set_worker_pid(conn, task.id, _dead_pid())
    kbd.detect_crashed_workers(conn)
    end = _end_cause(conn, task.current_run_id)
    assert end["cause"] == "confirmed_provider_outage" and end["charged"] is False
    assert free_interruption_count(conn, task.id) == 1 and kb.get_task(conn, task.id).consecutive_failures == 0


def test_without_the_flag_a_real_worker_is_untouched(conn, tmp_path, resolved, worker):
    home = _profile(tmp_path, {k: v for k, v in FAULT.items() if k != "test_only"})
    _qualify(conn, CODEX)
    _run_id, cards = _start(conn, _kwargs(tmp_path, issues=("bd-1",)))
    task = worker.claim(cards["bd-1"])
    context = {"db": str(kb.kanban_db_path()), "task_id": task.id, "run_id": task.current_run_id,
               "claim_lock": task.claim_lock}
    agent, _real = _agent()
    request = agent._interruptible_api_call

    assert not tf.install_for_worker(agent, _frame(context, home), context)
    assert agent._interruptible_api_call is request
