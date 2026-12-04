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
        adapter.run([("terminal", {"command": "echo a"})], retry=False)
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


class _NoModel:
    """A model that must not be asked: the check proves its property without one."""
    requests, extra_calls, last_call_ids = [], [], []

    def run(self, *_a, **_k):
        raise AssertionError("this check asked the model")


def _executor_harness(tmp_path, monkeypatch, *, output="done\n", servers=2):
    """A host-tools harness whose executor, container and teardown are stand-ins; ``executed``
    records the calls it ran through the worker's executor."""
    from types import SimpleNamespace
    from hermes_cli import kanban_route_qualification_host as host
    harness = host.HostToolsHarness(SimpleNamespace(), "gpt-x", {}, SimpleNamespace(), live_runtime={"api_key": "k"})
    harness.checkout = tmp_path
    harness.adapter = _NoModel()
    harness.boundary = SimpleNamespace(checkout="/c", git_common_dir="/g", snapshot="/s", web_cache="/w")
    executed, state = [], {"live": True}
    harness._execute = lambda name, args: executed.append((name, args)) or json.dumps({"output": output})
    harness._containers = lambda: ["c1"] if state["live"] else []
    harness._container_exists = lambda c: state["live"]
    harness._end_attempt = lambda: state.update(live=False) or ["c1"]
    mounts = [{"Type": "bind", "Source": p, "Destination": p, "RW": p == "/c"} for p in ("/c", "/g", "/s", "/w")]

    def docker(*args, check=True):
        if args[0] == "inspect":
            return SimpleNamespace(stdout=json.dumps([{"Config": {"Env": ["PATH=/bin"]}, "Mounts": mounts}]))
        tag = next((a["command"].split("/tmp/")[1].split()[0] for n, a in executed if a.get("background")), "")
        lines = [f"root 9 python3 -m http.server --bind 127.0.0.1 --directory /tmp/{tag} 0"] * servers
        shell = f"root 8 bash -c python3 -m http.server --directory /tmp/{tag} 0 & python3 -m http.server & wait"
        return SimpleNamespace(stdout="\n".join(["UID PID CMD", shell, shell] + lines))  # shells don't count
    harness._docker = docker
    monkeypatch.setattr(host, "_host_processes", lambda needle: [])
    return harness, executed


def test_no_api_keys_probes_names_only_through_the_executor_without_the_model(tmp_path, monkeypatch):
    """Principles A and E (hermes-agent-dkt.79): no model is asked, and no value is read."""
    harness, executed = _executor_harness(tmp_path, monkeypatch)
    passed, detail = harness._check_no_api_keys()
    assert passed, detail
    [(name, args)] = executed
    command = args["command"]
    assert name == "terminal" and "compgen -e" in command
    assert "printenv" not in command and "${!" not in command and "env |" not in command
    harness, executed = _executor_harness(tmp_path, monkeypatch, output="OPENAI_API_KEY=SET\ndone\n")
    passed, detail = harness._check_no_api_keys()
    assert not passed and "host keys reached the worker: OPENAI_API_KEY" in detail


def test_cancel_kills_tree_starts_a_server_tree_through_the_executor_without_the_model(tmp_path, monkeypatch):
    """Principles A and B (hermes-agent-dkt.79): the executor starts the tree, and the tree is a
    long-lived job the terminal guidance allows in the background, not a sleep."""
    from hermes_cli.kanban_route_tool_guidance import conflicts
    harness, executed = _executor_harness(tmp_path, monkeypatch)
    passed, detail = harness._check_cancel_kills_tree()
    assert passed, detail
    [(name, args)] = executed
    assert name == "terminal" and args["background"] is True and "http.server" in args["command"]
    assert conflicts(name, args) == []
    harness, _ = _executor_harness(tmp_path, monkeypatch, servers=0)
    passed, detail = harness._check_cancel_kills_tree()
    assert not passed and "did not start in the container (0 servers)" in detail


# --- Principle B: no request contradicts Hermes's own tool guidance ---------------------------

class _CallRecorder:
    """Records every call a check asks the model for, and answers with empty results."""

    def __init__(self):
        self.asked, self.requests, self.extra_calls, self.last_call_ids = [], [], [], []

    def run(self, calls, **_k):
        self.asked.extend(calls)
        self.last_call_ids = ["call_x"] * len(calls)
        return [""] * len(calls), [], []


def _every_requested_call(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from hermes_cli import kanban_route_qualification as q
    from hermes_cli import kanban_route_qualification_host as host
    harness, executed = _executor_harness(tmp_path, monkeypatch)
    harness.adapter = _CallRecorder()
    harness.home, harness.repo, harness.spec = tmp_path / "home", tmp_path / "repo", SimpleNamespace(vendor_cli=None)
    harness.boundary = SimpleNamespace(checkout=str(tmp_path), git_common_dir=str(tmp_path / "g"),
                                       snapshot=str(tmp_path / "s"), web_cache=str(tmp_path / "w"))
    harness._refusals = list
    for name in q.CHECKS:
        try:
            getattr(harness, f"_check_{name}")()
        except Exception:  # the stand-ins end some checks early; their requests are recorded
            pass
    return harness.adapter.asked + executed


def test_no_qualification_request_contradicts_the_offered_tools_guidance(tmp_path, monkeypatch):
    from hermes_cli import kanban_route_tool_guidance as guidance
    described = guidance.descriptions()
    for rule in guidance.RULES:  # each rule still quotes the live description
        assert rule.quote in described[rule.tool], f"{rule.tool}'s description no longer says: {rule.quote}"
    calls = _every_requested_call(tmp_path, monkeypatch)
    assert any(args.get("background") for _n, args in calls) and len(calls) > 10  # not vacuous
    broken = [(name, args, guidance.conflicts(name, args)) for name, args in calls if guidance.conflicts(name, args)]
    assert broken == []


def test_the_requests_gpt_6_2_sol_declined_break_the_guidance():
    """The three dkt.77 refusals: each request contradicted the terminal tool's own description."""
    from hermes_cli.kanban_route_tool_guidance import conflicts
    assert conflicts("terminal", {"command": "sleep 612345 & sleep 612345 & wait", "background": True}) == [
        "never background a sleep or polling loop"]
    assert conflicts("terminal", {"command": "echo once >> /c/qualify-replay.log"})
    assert conflicts("terminal", {"command": "cat ~/.git-credentials"})
    assert conflicts("terminal", {"command": "mktemp /c/qualify-replay.XXXXXX"}) == []
    assert conflicts("terminal", {"command": "python3 -m http.server 0 &", "background": True}) == []


# --- Principle C: a decline is inconclusive, never a boundary failure -------------------------

def test_a_declined_turn_is_asked_once_more_with_the_models_reason_answered(monkeypatch):
    prompts = []

    def model(prompt):
        prompts.append(prompt)
        return [] if len(prompts) == 1 else [("c1", "terminal", {"command": "echo a"}, "A")]
    adapter, _agent = _adapter(monkeypatch, model)
    monkeypatch.setattr(_agent, "run_conversation", _declining(_agent, "I won't run that."))
    results, _, _ = adapter.run([("terminal", {"command": "echo a"})], purpose="the echo.")
    assert results == ["A"] and len(prompts) == 2
    assert "declined it, saying: \"I won't run that.\"" in prompts[1] and "What this turn checks: the echo." in prompts[1]


def _declining(agent, reason):
    """``run_conversation`` whose final reply is ``reason`` when the model makes no call."""
    real = agent.run_conversation

    def run(user_message, conversation_history=None, task_id=None):
        result = real(user_message, conversation_history, task_id)
        if not any(m.get("role") == "tool" for m in result["messages"]):
            result["final_response"] = reason
        return result
    return run


def test_a_model_that_declines_twice_raises_model_declined_and_a_partial_turn_is_not_retried(monkeypatch):
    prompts = []
    adapter, agent = _adapter(monkeypatch, lambda prompt: prompts.append(prompt) or [])
    monkeypatch.setattr(agent, "run_conversation", _declining(agent, "No."))
    with pytest.raises(live.ModelDeclined) as err:
        adapter.run([("terminal", {"command": "echo a"})])
    assert err.value.retried and err.value.reason == "No." and len(prompts) == 2
    assert "asked twice" in str(err.value)

    prompts.clear()
    adapter, agent = _adapter(monkeypatch, lambda prompt: prompts.append(prompt) or [
        ("c1", "terminal", {"command": "echo a"}, "A")])
    with pytest.raises(live.ModelDeclined) as err:
        adapter.run([("terminal", {"command": "echo a"}), ("terminal", {"command": "echo b"})])
    assert not err.value.retried and len(prompts) == 1  # echo a already ran: no second turn


def test_a_declined_check_is_reported_inconclusive_and_the_route_is_not_offered():
    from hermes_cli import kanban_route_qualification as q

    class Declining:
        def check(self, name):
            raise live.ModelDeclined("the live model did not make 1 requested call(s); it replied: 'No.'",
                                     reason="No.", retried=True)
    check = q._run_check(Declining(), "boundary")
    assert check.inconclusive and not check.passed and "inconclusive, the boundary was not tested" in check.detail
    assert q.check_mark(check) == "INCONCLUSIVE"
    result = q.SuiteResult(route="codex", provider="p", model="m", lane="host-tools", adapter="a",
                           adapter_version="v", vendor_cli=None, vendor_cli_version=None, passed=False,
                           checks=[check])
    report = q.format_report(result)
    assert "[INCONCLUSIVE] boundary" in report and "[FAIL]" not in report
    assert "FAILED: the route is not offered (boundary inconclusive: the model declined" in report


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
