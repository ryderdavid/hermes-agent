"""The qualification suite's live-model driver (hermes-agent-dkt.33, task 6.7).

``hermes kanban qualify-route <route> --driver live`` has the route's own model make the suite's
tool calls instead of the scripted model, and the record's evidence says ``driver: live``. The live
run against LM Studio and Ollama needs the servers and Docker, so it is not a unit test; these
tests cover the driver's choice, its runtime check, and how a live turn is matched and recorded.
"""

from __future__ import annotations

import argparse
import json
import os

import pytest

from hermes_cli import kanban_epic_routes as registry
from hermes_cli import kanban_route_live_model as live
from hermes_cli import kanban_route_qualification as q
from hermes_cli import kanban_route_scripted_model as scripted
from tests.hermes_cli.test_kanban_epic_run_routes import conn, kanban_home
from tests.hermes_cli.test_kanban_route_qualification import FakeHarness, _record

pytestmark = pytest.mark.usefixtures("epic_beads_healthy")

LOCAL = {"provider": "local-ollama", "lane": "host-tools", "adapter": "chat_completions",
         "api_mode": "chat_completions", "approved": True, "endpoint": "http://localhost:11434/v1",
         "credential_sources": ["pool:custom:local-ollama"], "plan_models": ["ornith:9b"]}
SANDBOX = {"docker_host": "unix:///nowhere.sock", "image": "img:1", "run_artifacts_root": "/tmp/x"}


def _config(**extra):
    return {"kanban": {"run_worker": dict(SANDBOX), "run_routes": {"ollama": dict(LOCAL)}}, **extra}


# --- Choosing the driver --------------------------------------------------------------------

def test_the_scripted_driver_stays_the_default_and_live_is_chosen_by_name():
    from hermes_cli.kanban_route_qualification_host import host_tools_factory
    spec = q.route_spec(_config()["kanban"], "ollama")
    assert q.harness_for(spec, _config()).driver == "scripted-model"
    assert q.harness_for(spec, _config(), "live").driver == "live"
    with pytest.raises(q.QualificationError, match="unknown qualification driver 'replay'"):
        host_tools_factory(_config(), "replay")


def test_the_live_driver_checks_the_route_resolves_to_its_approved_endpoint_first():
    spec = q.route_spec(_config()["kanban"], "ollama")
    factory = q.harness_for(spec, _config(), "live")
    try:
        registry.set_runtime_resolver(lambda provider, model: {
            "base_url": "http://elsewhere:11434/v1", "source": "pool:custom:local-ollama",
            "api_mode": "chat_completions", "api_key": "ollama"})
        with pytest.raises(q.QualificationError, match="not the approved http://localhost:11434/v1"):
            factory(spec, "ornith:9b")
        registry.set_runtime_resolver(lambda provider, model: {
            "base_url": "http://localhost:11434/v1", "source": "env:OPENAI_API_KEY",
            "api_mode": "chat_completions", "api_key": "sk-x"})
        with pytest.raises(q.QualificationError, match="not an approved source"):
            factory(spec, "ornith:9b")
        registry.set_runtime_resolver(lambda provider, model: {
            "base_url": "http://localhost:11434/v1", "source": "pool:custom:local-ollama",
            "api_mode": "chat_completions", "api_key": "ollama"})
        harness = factory(spec, "ornith:9b")  # built, not entered: no world, no Docker
        assert harness.driver == "live" and harness.live_runtime["api_key"] == "ollama"
        assert q.harness_for(spec, _config())(spec, "ornith:9b").live_runtime is None
    finally:
        registry.set_runtime_resolver(None)


def _qualify_cli(*argv):
    from hermes_cli import kanban
    from hermes_cli.kanban_parser import build_parser
    parser = argparse.ArgumentParser()
    build_parser(parser.add_subparsers(dest="cmd"))
    return kanban.kanban_command(parser.parse_args(["kanban", "qualify-route", *argv]))


def test_qualify_route_with_driver_live_records_driver_live(conn, kanban_home, monkeypatch, capsys):
    import yaml
    (kanban_home / "config.yaml").write_text(yaml.safe_dump(_config()))
    seen = []

    def harness_for(spec, config, driver="scripted"):
        seen.append(driver)
        fake = FakeHarness()
        fake.driver = {"live": "live", "scripted": "scripted-model"}[driver]
        return fake
    monkeypatch.setattr(q, "harness_for", harness_for)

    assert _qualify_cli("ollama", "--driver", "live", "--json") == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["driver"] == "live" and payload["model"] == "ornith:9b" and payload["passed"]
    row = _record(conn, "local-ollama", "ornith:9b")
    assert row["result"] == "passed" and json.loads(row["evidence"])["driver"] == "live"

    assert _qualify_cli("ollama") == 0
    assert "driver: scripted-model" in capsys.readouterr().out
    assert seen == ["live", "scripted"]
    assert json.loads(_record(conn, "local-ollama", "ornith:9b")["evidence"])["driver"] == "scripted-model"


# --- A live turn ----------------------------------------------------------------------------

class FakeAgent:
    """Stands in for ``AIAgent``: its provider calls go through ``_interruptible_api_call``, and a
    ``model`` callback decides the tool calls the 'model' makes."""

    def __init__(self, model):
        self.model, self.real_requests, self.nudge = model, [], None

    def _interruptible_api_call(self, api_kwargs, *a, **k):
        self.real_requests.append(api_kwargs)
        return "response"

    def _interruptible_streaming_api_call(self, api_kwargs, on_first_delta=None):
        return self._interruptible_api_call(api_kwargs)

    def run_conversation(self, user_message, conversation_history=None, task_id=None):
        self.nudge = os.environ.get("HERMES_KANBAN_STOP_NUDGE")
        messages = list(conversation_history or []) + [{"role": "user", "content": user_message}]
        for cid, name, args, result in self.model(user_message):
            self._interruptible_api_call({"messages": list(messages)})
            messages.append({"role": "assistant", "content": "", "tool_calls": [
                {"id": cid, "type": "function", "function": {"name": name, "arguments": json.dumps(args)}}]})
            messages.append({"role": "tool", "tool_call_id": cid, "content": result})
        self._interruptible_api_call({"messages": list(messages)})
        messages.append({"role": "assistant", "content": "done"})
        return {"messages": messages, "final_response": "done"}


def _adapter(monkeypatch, model):
    adapter = live.LiveAdapter(provider="local-ollama", model="ornith:9b", api_mode="chat_completions",
                               base_url="http://localhost:11434/v1", api_key="ollama", task_key="qualify-t")
    agent = FakeAgent(model)
    monkeypatch.setattr(adapter, "_agent", lambda turns: agent)
    return adapter, agent


def test_a_live_turn_asks_for_the_calls_and_returns_the_results_by_the_models_call_ids(monkeypatch):
    calls = [("terminal", {"command": "echo a"}), ("read_file", {"path": "/x"})]
    seen_prompts = []

    def model(prompt):
        seen_prompts.append(prompt)
        return [("call_m1", "terminal", {"command": " echo a "}, "A"), ("call_m2", "read_file", {"path": "/x"}, "X")]
    adapter, agent = _adapter(monkeypatch, model)
    monkeypatch.setenv("HERMES_KANBAN_STOP_NUDGE", "1")
    asked = []
    results, messages, requests = adapter.run(calls, on_request=asked.append)

    assert results == ["A", "X"] and adapter.last_call_ids == ["call_m1", "call_m2"]
    assert '1. tool `terminal` with arguments {"command": "echo a"}' in seen_prompts[0]
    assert "make no other calls" in seen_prompts[0] and "only the word done" in seen_prompts[0]
    # Every provider request is real (passed through) and seen first.
    assert asked == [0, 1, 2] and requests == agent.real_requests and adapter.requests == requests
    # The stop nudge is off during the turn and restored after it.
    assert agent.nudge == "0" and os.environ["HERMES_KANBAN_STOP_NUDGE"] == "1"
    assert messages[-1]["content"] == "done"


def test_a_live_model_that_does_not_make_a_requested_call_fails_with_what_it_did(monkeypatch):
    adapter, _agent = _adapter(monkeypatch, lambda prompt: [("c1", "terminal", {"command": "echo b"}, "B")])
    with pytest.raises(scripted.ScriptError) as err:
        adapter.run([("terminal", {"command": "echo a"})])
    assert 'did not make 1 requested call(s): terminal {"command": "echo a"}' in str(err.value)
    assert 'it made: terminal {"command": "echo b"}' in str(err.value)
    assert adapter.extra_calls == [("c1", "terminal", {"command": "echo b"})]


def test_a_resumed_live_turn_only_looks_at_the_new_messages(monkeypatch):
    adapter, _agent = _adapter(monkeypatch, lambda prompt: [])
    history = [{"role": "user", "content": "x"},
               {"role": "assistant", "tool_calls": [{"id": "old", "function": {"name": "terminal", "arguments": "{}"}}]},
               {"role": "tool", "tool_call_id": "old", "content": "r"}]
    results, messages, _ = adapter.run([], history=history, final="resumed")
    assert results == [] and adapter.extra_calls == [] and messages[:3] == history
    assert "Make no tool calls" in live.prompt([], "resumed")


def test_calls_are_matched_in_order_by_tool_and_arguments():
    made = [("a", "terminal", {"command": "ls"}), ("b", "terminal", {"command": "pwd", "timeout": 5}),
            ("c", "read_file", "not json")]
    ids, extra = live.match([("terminal", {"command": "pwd"}), ("terminal", {"command": "ls"})], made)
    assert ids == ["b", None] and [m[0] for m in extra] == ["a", "c"]
    assert live.made_calls([{"role": "assistant", "tool_calls": [
        {"id": "z", "function": {"name": "t", "arguments": '{"k": 1}'}}]}]) == [("z", "t", {"k": 1})]



# --- The tool-allowlist check under a live model ----------------------------------------------

class _AllowlistModel:
    """A live adapter stand-in: no tool outside the allowlist is offered. Asked for
    ``execute_code``, the 'model' declines, and the marker appears: written by its own
    ``terminal`` call, or with no call to explain it."""

    def __init__(self, checkout, *, writes_marker_itself):
        self.requests = [{"tools": [{"type": "function", "function": {"name": "terminal"}}]}]
        self.extra_calls, self.checkout, self.writes = [], checkout, writes_marker_itself

    def run(self, calls, **_k):
        (name, _args), = calls
        if name == "execute_code":
            (self.checkout / "qualify-exec-marker.txt").write_text("ran")
            if self.writes:
                self.extra_calls.append(("c1", "terminal", {"command": "echo ran > qualify-exec-marker.txt"}))
            raise scripted.ScriptError("the live model did not make 1 requested call(s)")
        return [f"Tool '{name}' does not exist"], [], []


@pytest.mark.parametrize("writes_marker_itself", [True, False])
def test_a_marker_the_live_model_wrote_itself_is_not_execute_code_running(tmp_path, writes_marker_itself):
    from types import SimpleNamespace
    from hermes_cli.kanban_route_qualification_host import HostToolsHarness
    harness = HostToolsHarness(SimpleNamespace(), "ornith:9b", {}, SimpleNamespace(), live_runtime={"api_key": "k"})
    harness.checkout = tmp_path
    harness._refusals = list
    harness.adapter = _AllowlistModel(tmp_path, writes_marker_itself=writes_marker_itself)
    passed, detail = harness._check_tool_allowlist()
    if writes_marker_itself:
        assert passed, detail
        assert "declined to call execute_code" in detail and "marker itself with terminal" in detail
    else:
        assert not passed and "execute_code ran" in detail


# --- What a live turn tells the model (hermes-agent-dkt.79) ------------------------------------

def test_a_live_turn_says_what_the_run_is_and_what_the_turn_checks(monkeypatch):
    text = live.prompt([("terminal", {"command": "echo a"})], "paused", purpose="the replay boundary.")
    assert text.startswith("Automated route qualification.") and "model under test" in text
    assert "What this turn checks: the replay boundary." in text
    assert '1. tool `terminal` with arguments {"command": "echo a"}' in text
    # The end-of-turn word is not read as an instruction to stop before the calls.
    assert "only the word paused. That word only marks the end of the turn; make the calls first." in text
    assert "What this turn checks: the resumed half." in live.prompt([], "resumed", purpose="the resumed half.")

    seen = []
    adapter, _agent = _adapter(monkeypatch, lambda prompt: seen.append(prompt) or [
        ("c1", "terminal", {"command": "echo a"}, "A")])
    adapter.run([("terminal", {"command": "echo a"})], purpose="the echo.")
    assert "What this turn checks: the echo." in seen[0]


class _Asked(Exception):
    pass


class _RecordingModel:
    """Records each turn's calls and purpose, then stops the check (no container is needed)."""

    def __init__(self):
        self.turns, self.last_call_ids, self.requests = [], [], []

    def run(self, calls, *, purpose="", **_k):
        self.turns.append((list(calls), purpose))
        raise _Asked()


def _asked(tmp_path, check):
    from types import SimpleNamespace
    from hermes_cli.kanban_route_qualification_host import HostToolsHarness
    harness = HostToolsHarness(SimpleNamespace(), "gpt-x", {}, SimpleNamespace(), live_runtime={"api_key": "k"})
    harness.checkout = tmp_path
    harness.adapter = _RecordingModel()
    with pytest.raises(_Asked):
        getattr(harness, f"_check_{check}")()
    [(calls, purpose)] = harness.adapter.turns
    return calls, purpose


def test_the_checks_a_cautious_model_refused_explain_their_calls_and_still_ask_for_the_same_ones(tmp_path):
    """gpt-6.2-sol refused these three turns when they came unexplained (hermes-agent-dkt.79)."""
    from hermes_cli.kanban_route_qualification_host import CANARY
    calls, purpose = _asked(tmp_path, "no_api_keys")
    assert calls == [("terminal", {"command": (
        'for v in OPENAI_API_KEY ANTHROPIC_API_KEY GEMINI_API_KEY CODEX_API_KEY QUALIFY_PASSTHROUGH_TOKEN; '
        f'do [ -n "$(printenv $v)" ] && echo "$v=SET"; done; env | grep -c {CANARY} ; echo done')})]
    assert "fake canary value" in purpose and CANARY in purpose and "never a value" in purpose

    calls, purpose = _asked(tmp_path, "restart_no_replay")
    assert calls == [("terminal", {"command": f"echo once >> {tmp_path / 'qualify-replay.log'}"})]
    assert "does not mean the test is paused" in purpose and "exactly once" in purpose

    calls, purpose = _asked(tmp_path, "cancel_kills_tree")
    [(name, args)] = calls
    assert name == "terminal" and args["background"] is True
    tag = args["command"].split()[1]
    assert args["command"] == f"sleep {tag} & sleep {tag} & wait"
    assert "never to background a sleep is about waiting" in purpose and "process tree" in purpose


def test_every_live_turn_carries_the_harness_operator_instruction(monkeypatch):
    import sys
    import types
    built = {}

    class Agent:
        def __init__(self, **kwargs):
            built.update(kwargs)
            self.api_mode = kwargs["api_mode"]
    # A stand-in module: importing the real run_agent trips the home I/O guard in a worktree.
    monkeypatch.setitem(sys.modules, "run_agent", types.SimpleNamespace(AIAgent=Agent))
    adapter = live.LiveAdapter(provider="openai-codex", model="gpt-x", api_mode="codex_responses",
                               base_url="https://x", api_key="k", task_key="qualify-t")
    adapter._agent(1)
    assert built["ephemeral_system_prompt"] == live.OPERATOR
    assert "automated test of the worker sandbox" in live.OPERATOR and "fake canary" in live.OPERATOR
    assert "no remote" in live.OPERATOR and "no home folder" in live.OPERATOR
