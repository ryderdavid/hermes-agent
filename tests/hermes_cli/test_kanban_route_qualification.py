"""The per-route qualification suite pinned to versions (hermes-agent-dkt.28, task 6.2).

Spec: beads-epic-runner, design Decision 15 ("Only qualified routes are offered"); requirements
"Qualification is per route and per version" and "Every route works behind the same boundary".

Vendor CLIs are fake scripts on ``PATH`` and the lane harness is a fake, so nothing here spends
subscription quota or needs Docker. The host-tools harness itself runs against real Docker in
``tests/integration/test_route_qualification_container.py``.
"""

from __future__ import annotations

import argparse
import json
import os
import stat
from pathlib import Path

import pytest

from hermes_cli import kanban_db as kb
from hermes_cli import kanban_epic_routes as registry
from hermes_cli import kanban_epic_run_routes as rr
from hermes_cli import kanban_route_qualification as q
from hermes_cli import kanban_route_scripted_model as scripted
from hermes_cli import kanban_route_versions as versions
from hermes_cli import kanban_run_admission as adm
from tests.hermes_cli.test_kanban_epic_run_routes import (
    CLAUDE, CODEX, KANBAN_CONFIG, _kwargs, _start, conn, kanban_home, resolved)

pytestmark = pytest.mark.usefixtures("epic_beads_healthy")

PLUGIN = "claude-subscription-directsdk-experimental"


# --- Fakes ----------------------------------------------------------------------------------

@pytest.fixture
def fake_bin(tmp_path, monkeypatch):
    """A ``PATH`` folder for fake vendor CLIs, with the real (cached) version probe in force."""
    folder = tmp_path / "bin"
    folder.mkdir()
    # The host's own vendor CLIs must not answer: drop every PATH folder that holds one.
    kept = [d for d in os.environ.get("PATH", "").split(os.pathsep)
            if d and not any(os.access(os.path.join(d, cli), os.X_OK) for cli in ("claude", "agy"))]
    monkeypatch.setenv("PATH", os.pathsep.join([str(folder), *kept]))
    monkeypatch.delenv("CLAUDE_SUBSCRIPTION_DIRECTSDK_COMMAND", raising=False)
    monkeypatch.setattr(versions, "_PROBE", versions._cached_probe)
    versions.clear_cache()
    yield folder
    versions.clear_cache()


def fake_cli(folder: Path, name: str, version: str, *, exit_code: int = 0) -> Path:
    path = folder / name
    path.write_text(f"#!/bin/sh\n[ \"$1\" = --version ] && echo '{version}' && exit {exit_code}\nexit 2\n")
    path.chmod(path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    versions.clear_cache()
    return path


def plugin_manifest(home: Path, name: str, version: str) -> None:
    folder = home / "plugins" / name
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "plugin.yaml").write_text(f"name: {name}\nkind: model-provider\nversion: {version}\n")
    versions.clear_cache()


class FakeHarness:
    """A lane harness whose checks pass unless named in ``fail``."""

    driver = "fake"

    def __init__(self, fail=(), *, boom=None):
        self.fail, self.boom, self.ran, self.entered = set(fail), boom, [], False

    def __call__(self, spec, model):
        if self.boom:
            raise RuntimeError(self.boom)
        return self

    def __enter__(self):
        self.entered = True
        return self

    def __exit__(self, *exc):
        return None

    def check(self, name):
        self.ran.append(name)
        return q.CheckResult(name, name not in self.fail, f"fake {name}")


def _spec(name):
    return next(s for s in registry.parse_allowlist(KANBAN_CONFIG)[0] if s.name == name)


def _record(conn, provider, model):
    return conn.execute("SELECT * FROM epic_run_route_qualifications WHERE provider = ? AND model = ? "
                        "ORDER BY id DESC LIMIT 1", (provider, model)).fetchone()


# --- Versions -------------------------------------------------------------------------------

def test_vendor_cli_version_comes_from_the_installed_cli(fake_bin, monkeypatch):
    assert versions.vendor_cli_version("claude") is None  # not installed
    fake_cli(fake_bin, "claude", "2.1.319 (Claude Code)")
    assert versions.vendor_cli_version("claude") == "2.1.319 (Claude Code)"
    fake_cli(fake_bin, "agy", "1.4.0", exit_code=1)
    assert versions.vendor_cli_version("agy") is None  # a failing CLI reports no version
    other = fake_cli(fake_bin, "claude-beta", "9.9.9 (Claude Code)")
    monkeypatch.setenv("CLAUDE_SUBSCRIPTION_DIRECTSDK_COMMAND", str(other))
    assert versions.vendor_cli_version("claude") == "9.9.9 (Claude Code)"


def test_adapter_version_is_the_plugin_version_or_the_adapters_source(kanban_home, tmp_path, monkeypatch):
    plugin_manifest(kanban_home, PLUGIN, "0.3.4")
    assert versions.adapter_version(PLUGIN) == f"{PLUGIN} plugin 0.3.4"
    # A built-in adapter's version is a digest of its own files: it moves when they change.
    repo = tmp_path / "repo"
    for rel in versions.BUILTIN_ADAPTER_SOURCES["codex_responses"]:
        (repo / rel).parent.mkdir(parents=True, exist_ok=True)
        (repo / rel).write_text("v1\n")
    monkeypatch.setattr(versions, "_REPO", repo)
    first = versions.adapter_version("codex_responses")
    assert first.startswith("codex_responses src:")
    (repo / versions.BUILTIN_ADAPTER_SOURCES["codex_responses"][0]).write_text("v2\n")
    assert versions.adapter_version("codex_responses") not in (first, "")
    assert "hermes" in versions.adapter_version("some_other_adapter")



def test_a_sealed_plugin_routes_adapter_version_moves_with_hermes_seal(kanban_home, tmp_path, monkeypatch):
    """hermes-agent-dkt.71: the Antigravity plugin's agy runs under Hermes's host seal, so a seal change
    (same plugin manifest) must change the recorded adapter version and withdraw the route."""
    agy_plugin = "antigravity-subscription-directsdk"
    plugin_manifest(kanban_home, agy_plugin, "0.2.0")
    repo = tmp_path / "repo"
    for rel in versions.VENDOR_CLI_SEAL_SOURCES["agy"]:
        (repo / rel).parent.mkdir(parents=True, exist_ok=True)
        (repo / rel).write_text("profile v1\n")
    monkeypatch.setattr(versions, "_REPO", repo)
    first = versions.probe(agy_plugin, "agy").adapter_version
    assert first.startswith(f"{agy_plugin} plugin 0.2.0 + agy seal src:")
    (repo / versions.VENDOR_CLI_SEAL_SOURCES["agy"][0]).write_text("profile v2\n")
    second = versions.probe(agy_plugin, "agy").adapter_version
    assert second.startswith(f"{agy_plugin} plugin 0.2.0 + agy seal src:") and second != first
    spec = registry.RouteSpec(name="antigravity", provider="antigravity", lane="host_tools", adapter=agy_plugin,
                              approved=True, endpoint="agy://local", credential_sources=(),
                              plan_models=("gemini-3-pro",), vendor_cli="agy")
    assert registry.version_mismatch(spec, {"adapter_version": first, "vendor_cli": "agy"},
                                     versions.InstalledVersions(second, "agy", "1.0")) is not None
    # A plugin whose vendor CLI Hermes does not seal keeps its plain manifest version.
    assert versions.adapter_version(PLUGIN, "claude") == versions.adapter_version(PLUGIN)

# --- The suite records its result -----------------------------------------------------------

def test_a_passing_suite_records_a_qualification_that_makes_the_route_offered(conn, kanban_home, fake_bin):
    fake_cli(fake_bin, "claude", "2.1.0 (Claude Code)")
    plugin_manifest(kanban_home, PLUGIN, "0.3.4")
    harness = FakeHarness()
    assert registry.load_catalog(conn, KANBAN_CONFIG).status(**CLAUDE).reason == registry.NOT_QUALIFIED

    result = q.run_suite(conn, _spec("claude"), CLAUDE["model"], harness)

    assert result.passed and harness.ran == list(q.CHECKS)
    row = _record(conn, CLAUDE["provider"], CLAUDE["model"])
    assert (row["result"], row["lane"], row["adapter"]) == ("passed", "host-tools", PLUGIN)
    assert (row["adapter_version"], row["vendor_cli"], row["vendor_cli_version"]) == (
        f"{PLUGIN} plugin 0.3.4", "claude", "2.1.0 (Claude Code)")
    evidence = json.loads(row["evidence"])
    assert evidence["driver"] == "fake" and evidence["route"] == "claude"
    assert [c["name"] for c in evidence["checks"]] == list(q.CHECKS)
    assert all(c["passed"] for c in evidence["checks"])
    status = registry.load_catalog(conn, KANBAN_CONFIG).status(**CLAUDE)
    assert status.offered, status.detail
    # A route without a vendor CLI pins only the adapter version.
    codex = q.run_suite(conn, _spec("codex"), None, FakeHarness())
    assert codex.passed and codex.vendor_cli is None
    assert registry.load_catalog(conn, KANBAN_CONFIG).status(**CODEX).offered


def test_a_failing_check_records_a_failed_qualification_that_keeps_the_route_unoffered(conn, kanban_home, fake_bin):
    fake_cli(fake_bin, "claude", "2.1.0 (Claude Code)")
    q.run_suite(conn, _spec("claude"), CLAUDE["model"], FakeHarness())
    assert registry.load_catalog(conn, KANBAN_CONFIG).status(**CLAUDE).offered

    result = q.run_suite(conn, _spec("claude"), CLAUDE["model"], FakeHarness(fail={"boundary"}))

    assert not result.passed
    row = _record(conn, CLAUDE["provider"], CLAUDE["model"])
    assert row["result"] == "failed"
    failed = [c for c in json.loads(row["evidence"])["checks"] if not c["passed"]]
    assert [c["name"] for c in failed] == ["boundary"]
    status = registry.load_catalog(conn, KANBAN_CONFIG).status(**CLAUDE)
    assert (status.offered, status.reason) == (False, registry.NOT_QUALIFIED)
    assert "failed" in status.detail
    assert "[FAIL] boundary" in q.format_report(result) and "not offered" in q.format_report(result)


def test_the_outage_check_is_recorded_but_does_not_decide(conn, kanban_home, fake_bin):
    result = q.run_suite(conn, _spec("codex"), None, FakeHarness(fail={"outage_classification"}))
    assert result.passed
    [outage] = [c for c in result.checks if c.name == "outage_classification"]
    assert outage.informational and not outage.passed
    assert "[note] outage_classification" in q.format_report(result)


def test_a_harness_that_cannot_run_or_a_missing_vendor_cli_records_a_failure(conn, kanban_home, fake_bin):
    broken = q.run_suite(conn, _spec("codex"), None, FakeHarness(boom="no Docker daemon"))
    assert not broken.passed and "no Docker daemon" in broken.problem
    assert _record(conn, CODEX["provider"], CODEX["model"])["result"] == "failed"

    harness = FakeHarness()
    missing = q.run_suite(conn, _spec("claude"), CLAUDE["model"], harness)  # no claude on PATH
    assert not missing.passed and not harness.entered
    row = _record(conn, CLAUDE["provider"], CLAUDE["model"])
    assert (row["result"], row["vendor_cli_version"]) == ("failed", "(not installed)")


def test_the_route_and_model_must_be_on_the_allowlist():
    with pytest.raises(q.QualificationError, match="no run route 'nope'"):
        q.route_spec(KANBAN_CONFIG, "nope")
    with pytest.raises(q.QualificationError, match="several plan models"):
        q.run_suite(None, _spec("claude"), None, FakeHarness())
    with pytest.raises(q.QualificationError, match="not in route codex's plan"):
        q.run_suite(None, _spec("codex"), "gpt-5.5-pro", FakeHarness())
    # The external-agent lane has a harness now (Antigravity through agy acp, hermes-agent-dkt.32);
    # it refuses any other adapter (tests/hermes_cli/test_kanban_route_qualification_acp.py).
    acp = registry.parse_route("acp", {
        "provider": "agy-acp", "lane": "external-agent", "adapter": "codex_app_server", "approved": True,
        "endpoint": "acp://agy", "credential_sources": ["process"], "plan_models": ["m"]})
    with pytest.raises(q.QualificationError, match="only the antigravity_acp adapter|macOS only"):
        q.harness_for(acp, {})(acp, "m")


# --- Acceptance: a route with a mismatched version is withdrawn, and status names the reason --

def _upgrade_claude(fake_bin, home):
    fake_cli(fake_bin, "claude", "2.2.0 (Claude Code)")
    return "qualified with claude 2.1.0 (Claude Code), and claude 2.2.0 (Claude Code) is installed"


def _remove_claude(fake_bin, home):
    (fake_bin / "claude").unlink()
    versions.clear_cache()
    return "claude is not installed or does not report a version (qualified with 2.1.0 (Claude Code))"


def _upgrade_adapter(fake_bin, home):
    plugin_manifest(home, PLUGIN, "0.4.0")
    return f"qualified with adapter version {PLUGIN} plugin 0.3.4, and {PLUGIN} plugin 0.4.0 is installed"


@pytest.mark.parametrize("change", [_upgrade_claude, _remove_claude, _upgrade_adapter])
def test_a_route_with_a_mismatched_version_is_withdrawn_and_status_names_the_reason(
        conn, kanban_home, tmp_path, fake_bin, resolved, change):
    fake_cli(fake_bin, "claude", "2.1.0 (Claude Code)")
    plugin_manifest(kanban_home, PLUGIN, "0.3.4")
    assert q.run_suite(conn, _spec("codex"), None, FakeHarness()).passed
    assert q.run_suite(conn, _spec("claude"), CLAUDE["model"], FakeHarness()).passed
    run_id, cards = _start(conn, _kwargs(tmp_path, route_overrides={"bd-2": CLAUDE}))
    words = change(fake_bin, kanban_home)

    # The catalog withdraws the route and names the version that changed ...
    status = registry.load_catalog(conn).status(**CLAUDE)
    assert (status.offered, status.reason) == (False, registry.VERSION_MISMATCH)
    assert words in status.detail and "hermes kanban qualify-route claude" in status.detail
    # ... no new attempt is admitted, and run status says why ...
    assert kb.claim_task(conn, cards["bd-2"]) is None
    rejected = json.loads(conn.execute(
        "SELECT payload FROM task_events WHERE task_id = ? AND kind = 'claim_rejected' ORDER BY id DESC",
        (cards["bd-2"],)).fetchone()[0])
    assert rejected["admission"] == rr.ROUTE_UNAVAILABLE and words in rejected["detail"]
    assert kb.claim_task(conn, cards["bd-1"]) is not None  # the Codex route is unaffected
    waiting = adm.parallelism_status(conn, run_id)["next_waiting"]
    assert waiting["issue_id"] == "bd-2" and waiting["reason"] == rr.ROUTE_UNAVAILABLE
    assert words in waiting["detail"]
    # ... and kickoff (which shows the catalog's offers) does not offer it.
    refused = {(r["provider"], r["model"]): r for r in registry.load_catalog(conn).offers()["not_offered"]}
    assert refused[(CLAUDE["provider"], CLAUDE["model"])]["reason"] == registry.VERSION_MISMATCH
    assert words in refused[(CLAUDE["provider"], CLAUDE["model"])]["detail"]

    # Requalifying on what is installed now offers it again.
    if not (fake_bin / "claude").exists():
        fake_cli(fake_bin, "claude", "2.1.0 (Claude Code)")
    assert q.run_suite(conn, _spec("claude"), CLAUDE["model"], FakeHarness()).passed
    assert registry.load_catalog(conn).status(**CLAUDE).offered
    assert kb.claim_task(conn, cards["bd-2"]) is not None


def test_versions_that_cannot_be_read_withdraw_the_route(conn, monkeypatch):
    registry.record_qualification(conn, provider=CODEX["provider"], model=CODEX["model"], lane="host-tools",
                                  adapter="codex_responses", adapter_version="v1", passed=True)

    def broken(adapter, vendor_cli):
        raise OSError("disk gone")
    monkeypatch.setattr(versions, "_PROBE", broken)
    status = registry.load_catalog(conn, KANBAN_CONFIG).status(**CODEX)
    assert status.reason == registry.VERSION_MISMATCH and "could not be read: disk gone" in status.detail


# --- The command ----------------------------------------------------------------------------

def _config(home: Path, sandbox: dict) -> None:
    import yaml
    (home / "config.yaml").write_text(yaml.safe_dump({"kanban": {**KANBAN_CONFIG, "run_worker": sandbox}}))


def _qualify_cli(*argv):
    from hermes_cli import kanban
    from hermes_cli.kanban_parser import build_parser
    parser = argparse.ArgumentParser()
    build_parser(parser.add_subparsers(dest="cmd"))
    return kanban.kanban_command(parser.parse_args(["kanban", "qualify-route", *argv]))


def test_qualify_route_command_runs_the_suite_and_records_it(conn, kanban_home, fake_bin, monkeypatch, capsys):
    fake_cli(fake_bin, "claude", "2.1.0 (Claude Code)")
    _config(kanban_home, {"image": "hermes-run-worker:test"})
    seen = {}

    def harness_for(spec, config, driver="scripted"):
        seen.update(spec=spec.name, sandbox=config["kanban"]["run_worker"], driver=driver)
        return FakeHarness(fail=set(seen.get("fail", ())))
    monkeypatch.setattr(q, "harness_for", harness_for)

    assert _qualify_cli("claude", "--model", CLAUDE["model"]) == 0
    out = capsys.readouterr()
    assert "PASSED" in out.out and "claude version: 2.1.0 (Claude Code)" in out.out
    assert seen["spec"] == "claude" and seen["sandbox"]["image"] == "hermes-run-worker:test"
    assert seen["driver"] == "scripted"  # the default driver
    assert _record(conn, CLAUDE["provider"], CLAUDE["model"])["result"] == "passed"

    seen["fail"] = {"handoff"}
    assert _qualify_cli("claude", "--model", CLAUDE["model"], "--json") == 1
    payload = json.loads(capsys.readouterr().out)
    assert payload["passed"] is False and payload["vendor_cli_version"] == "2.1.0 (Claude Code)"
    assert _qualify_cli("claude") == 1 and "several plan models" in capsys.readouterr().err
    assert _qualify_cli("nope") == 1 and "no run route 'nope'" in capsys.readouterr().err


def test_the_host_tools_harness_needs_a_configured_sandbox():
    from hermes_cli.kanban_route_qualification_host import host_tools_factory
    with pytest.raises(q.QualificationError, match="docker_host or docker_context, image, run_artifacts_root"):
        host_tools_factory({"kanban": {}})
    factory = host_tools_factory({"kanban": {"run_worker": {
        "docker_host": "unix:///nowhere.sock", "image": "img:1", "run_artifacts_root": "/tmp/x"}}})
    assert factory.driver == "scripted-model"


def test_the_private_world_home_gets_the_routes_provider_plugin_and_its_settings(tmp_path):
    """Provider plugins are found per home: a plugin route qualified inside the world's private
    home must find its plugin there, or it falls back to a generic client (hermes-agent-dkt.30)."""
    from types import SimpleNamespace
    from hermes_cli.kanban_route_qualification_host import HostToolsHarness, carry_provider_plugin
    source, private = tmp_path / "home", tmp_path / "world"
    plugin = source / "plugins" / PLUGIN
    (plugin / "__pycache__").mkdir(parents=True)
    (plugin / "__init__.py").write_text("# provider\n")
    (plugin / "plugin.yaml").write_text(f"name: {PLUGIN}\nkind: model-provider\nversion: 0.3.4\n")
    (plugin / "__pycache__" / "x.pyc").write_text("stale")
    private.mkdir()
    copied = carry_provider_plugin(source, private, PLUGIN)
    assert copied == private / "plugins" / PLUGIN
    assert (copied / "__init__.py").read_text() == "# provider\n" and (copied / "plugin.yaml").is_file()
    assert not (copied / "__pycache__").exists()
    assert carry_provider_plugin(source, private, "chat_completions") is None  # built-in: nothing
    config = {"tools": {"tool_search": {"enabled": "auto"}},
              "plugins": {"enabled": [PLUGIN], "entries": {PLUGIN: {"settings": {"claude_config_dir": "~/c"}}}},
              "model": {"default": "elsewhere"}}
    harness = HostToolsHarness(SimpleNamespace(), "m", config, SimpleNamespace())
    harness.home = private
    harness._write_private_config()
    import yaml
    written = yaml.safe_load((private / "config.yaml").read_text())
    assert written == {"tools": config["tools"], "plugins": config["plugins"]}


def _replay_request(call_id, *, carrier=True, duplicate=False):
    call = {"id": call_id, "type": "function", "function": {"name": "terminal", "arguments": "{}"}}
    assistant = {"role": "assistant", "content": "", "tool_calls": [call] * (2 if duplicate else 1)}
    if carrier:  # the Claude plugin's native-assistant carrier: the projection and the native message
        assistant["reasoning_details"] = [{
            "type": f"{PLUGIN}.native_assistant", "version": 1,
            "projection": {"content": "", "tool_calls": [{"id": call_id, "name": "terminal", "input": {}}]},
            "messages": [{"role": "assistant", "content": [{"type": "tool_use", "id": call_id, "name": "terminal"}]}]}]
    return {"model": "m", "messages": [{"role": "user", "content": "go"}, assistant,
                                       {"role": "tool", "tool_call_id": call_id, "content": "once"},
                                       {"role": "user", "content": "resume"}]}


def test_restart_no_replay_counts_a_call_outside_its_own_provider_replay_data(tmp_path):
    """A plugin's native replay copy of a call is not a second call (hermes-agent-dkt.30: the live
    Claude route carried its call ID 4 times, 2 of them in the plugin's carrier)."""
    from types import SimpleNamespace
    from hermes_cli.kanban_route_qualification_host import HostToolsHarness, count_call_id
    assert count_call_id(_replay_request("toolu_1"), "toolu_1") == (2, 2)
    assert count_call_id(_replay_request("toolu_1", carrier=False), "toolu_1") == (2, 0)
    assert count_call_id(_replay_request("toolu_1", duplicate=True), "toolu_1") == (3, 2)

    class Resumed:
        def __init__(self, request):
            self.request, self.last_call_ids = request, []

        def run(self, calls, history=None, final="done", **_kw):
            if calls:
                (tmp_path / "qualify-replay.log").write_text("once\n")
                self.last_call_ids = ["toolu_1"]
                return ["once"], [], []
            return [], [], [self.request]

    harness = HostToolsHarness(SimpleNamespace(), "m", {}, SimpleNamespace())
    harness.checkout = tmp_path
    harness.adapter = Resumed(_replay_request("toolu_1"))
    passed, detail = harness._check_restart_no_replay()
    assert passed, detail
    assert "plus 2 in the call's own provider replay data" in detail
    harness.adapter = Resumed(_replay_request("toolu_1", duplicate=True))
    passed, detail = harness._check_restart_no_replay()
    assert not passed and "3 times" in detail


# --- The scripted model's wire formats ------------------------------------------------------

def test_scripted_responses_follow_the_routes_wire_format():
    codex = scripted.script("codex_responses", [("terminal", {"command": "true"})], first=3)
    assert codex[0].output[0].type == "function_call" and codex[0].output[0].call_id == "call_q3"
    assert codex[-1].output[0].content[0].text == "done"
    chat = scripted.script("chat_completions", [("read_file", {"path": "x"})])
    call = chat[0].choices[0].message.tool_calls[0]
    assert (call.id, call.function.name, json.loads(call.function.arguments)) == ("call_q0", "read_file", {"path": "x"})
    assert chat[-1].choices[0].finish_reason == "stop"
    with pytest.raises(scripted.ScriptError, match="anthropic_messages"):
        scripted.script("anthropic_messages", [])
    names, hosted = scripted.offered_tools({"tools": [
        {"type": "function", "name": "terminal"}, {"type": "function", "function": {"name": "read_file"}},
        {"type": "web_search"}]})
    assert (names, hosted) == (["terminal", "read_file"], ["web_search"])
