"""model-cli-runs: probe before dispatch, tested run commands, served-model and name checks
(hermes-agent-1ag.16 / .17 / .18 / .27). Claude and Codex only: Antigravity runs as a Hermes ACP worker, so
``agy`` is refused with that pointer. No live CLI calls: subprocess.run is replaced."""

import importlib.util
import json
import subprocess
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[2] / "skills/autonomous-ai-agents/model-cli-runs/scripts/model_cli.py"


@pytest.fixture(scope="module")
def mc():
    spec = importlib.util.spec_from_file_location("model_cli", SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class FakeRunner:
    """Answers by the CLI's first word; records every call."""

    def __init__(self, answers, write=None):
        self.answers, self.write, self.calls = answers, write, []

    def __call__(self, cmd, **kw):
        self.calls.append((cmd, kw))
        if self.write:
            path, text = self.write
            Path(path).write_text(text)
        out, code, *err = self.answers.get(" ".join(cmd[:2]), self.answers.get(cmd[0], ("", 0)))
        return subprocess.CompletedProcess(cmd, code, out, err[0] if err else "")


OPUS = json.dumps({"is_error": False, "modelUsage": {"claude-opus-5-5": {}}})


def test_probe_reports_each_unreachable_model_with_its_reason(mc, tmp_path):
    cache = tmp_path / "models_cache.json"
    cache.write_text(json.dumps({"models": [{"slug": "gpt-6.2-sol"}, {"slug": "gpt-5.6-luna"}]}))
    runner = FakeRunner({})
    codex = mc.probe_codex("gpt-5.5", runner, cache=cache)
    assert not codex["reachable"] and "does not offer gpt-5.5" in codex["reason"]
    assert mc.probe_codex("gpt-6.2-sol", runner, cache=cache)["reachable"]
    assert not mc.probe("gemini", "gemini-3-flash", runner)["reachable"]


@pytest.mark.parametrize("cli", ["agy", "gemini"])
def test_google_models_point_at_the_antigravity_acp_worker_and_run_nothing(mc, tmp_path, cli):
    runner = FakeRunner({})
    checked = mc.probe(cli, "gemini-4-carbon-high", runner)
    assert not checked["reachable"] and 'worker_runtime="antigravity"' in checked["reason"]
    report = mc.run(cli, "gemini-4-carbon-high", "x", tmp_path / "card.html", runner=runner, probe_first=False)
    assert report["ok"] is False and 'worker_runtime="antigravity"' in report["reason"]
    assert runner.calls == [] and not (tmp_path / "card.html.lock").exists()


def test_probe_claude_needs_the_requested_model_to_serve(mc):
    assert mc.probe("claude", "claude-opus-5-5", FakeRunner({"claude": (OPUS, 0)}))["reachable"]
    other = FakeRunner({"claude": (json.dumps({"is_error": False, "modelUsage": {"claude-sonnet-5-5": {}}}), 0)})
    assert not mc.probe("claude", "claude-opus-5-5", other)["reachable"]


def test_api_keys_never_reach_a_cli(mc, monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "x")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "x")
    runner = FakeRunner({"claude": (OPUS, 0)})
    mc.probe("claude", "claude-opus-5-5", runner)
    env = runner.calls[0][1]["env"]
    assert "GEMINI_API_KEY" not in env and "ANTHROPIC_API_KEY" not in env


def test_run_refuses_an_unreachable_model_and_runs_nothing_else(mc, tmp_path):
    runner = FakeRunner({"claude": (json.dumps({"is_error": True, "result": "no such model"}), 1)})
    report = mc.run("claude", "claude-opus-9", "Describe yourself.", tmp_path / "card.html", runner=runner)
    assert report["ok"] is False and "no such model" in report["reason"]
    assert len(runner.calls) == 1


def test_claude_run_tells_the_model_shell_is_off_and_names_it(mc, tmp_path):
    out = tmp_path / "card.html"
    runner = FakeRunner({"claude": (OPUS, 0)}, write=(out, "<h1>Claude Opus 5.5</h1>"))
    report = mc.run("claude", "claude-opus-5-5", "Describe yourself.", out, runner=runner,
                    expect_name="Claude Opus 5.5", probe_first=False)
    cmd, kw = runner.calls[-1]
    assert "Shell commands are not available" in kw["input"] and "Refer to yourself as Claude Opus 5.5." in kw["input"]
    assert cmd[cmd.index("--add-dir") + 1] == str(tmp_path)
    assert report["ok"] and report["names_model"] and report["warnings"] == []
    assert not (tmp_path / "card.html.lock").exists()


def test_claude_run_sends_the_prompt_on_stdin_and_flags_a_different_served_model(mc, tmp_path):
    out = tmp_path / "card.html"
    usage = json.dumps({"is_error": False, "modelUsage": {"claude-sonnet-5-5": {}}})
    runner = FakeRunner({"claude": (usage, 0)}, write=(out, "<h1>Claude Sonnet 5.5</h1>"))
    report = mc.run("claude", "claude-sonnet-5-5", "Describe yourself.", out, runner=runner)
    cmd, kw = runner.calls[-1]
    assert "Describe yourself." in kw["input"] and "Describe yourself." not in " ".join(cmd)
    assert report["ok"] and report["served_reported"] and report["warnings"] == []


def test_a_card_about_another_model_is_flagged(mc, tmp_path):
    out = tmp_path / "card.html"
    runner = FakeRunner({"claude": (OPUS, 0)}, write=(out, "<h1>Claude Sonnet 5.5</h1> model card"))
    report = mc.run("claude", "claude-opus-5-5", "Describe yourself.", out, runner=runner,
                    expect_name="Claude Opus 5.5", probe_first=False)
    assert report["names_model"] is False
    assert any("never names Claude Opus 5.5" in w for w in report["warnings"])


def test_without_expect_name_there_is_no_name_check(mc, tmp_path):
    """A review or other non-self task must not raise a names_model false alarm."""
    out = tmp_path / "review.md"
    runner = FakeRunner({"claude": (OPUS, 0)}, write=(out, "## Front end"))
    report = mc.run("claude", "claude-opus-5-5", "Review this.", out, runner=runner, probe_first=False)
    assert report["ok"] and "names_model" not in report and report["warnings"] == []


def test_a_leftover_file_is_moved_aside_and_never_passes(mc, tmp_path):
    out = tmp_path / "card.html"
    out.write_text("<h1>old</h1>")
    report = mc.run("claude", "claude-opus-5-5", "x", out, runner=FakeRunner({"claude": (OPUS, 0)}),
                    probe_first=False)
    assert report["ok"] is False and report["reason"] == "no file written"
    assert (tmp_path / "card.html.prev").read_text() == "<h1>old</h1>"


def test_a_live_lock_refuses_a_second_writer_and_a_stale_one_is_cleared(mc, tmp_path):
    import os
    out = tmp_path / "card.html"
    (tmp_path / "card.html.lock").write_text(str(os.getpid()))
    runner = FakeRunner({"claude": (OPUS, 0)}, write=(out, "x"))
    report = mc.run("claude", "claude-opus-5-5", "x", out, runner=runner, probe_first=False)
    assert report["ok"] is False and "another run" in report["reason"]
    (tmp_path / "card.html.lock").write_text("999999999")
    assert mc.run("claude", "claude-opus-5-5", "x", out, runner=runner, probe_first=False)["ok"]
    assert not (tmp_path / "card.html.lock").exists()


def test_skip_probe_runs_the_model_directly(mc, tmp_path):
    out = tmp_path / "card.html"
    runner = FakeRunner({"claude": (OPUS, 0)}, write=(out, "x"))
    report = mc.run("claude", "claude-opus-5-5", "x", out, runner=runner, probe_first=False)
    assert report["ok"] and len(runner.calls) == 1


def test_the_cli_runs_in_its_own_process_group(mc):
    import sys
    proc = mc._group_run([sys.executable, "-c", "import os; print(os.getpgrp() == os.getpid())"], timeout=30)
    assert proc.stdout.strip() == "True"


def test_no_file_written_is_not_ok(mc, tmp_path):
    report = mc.run("claude", "claude-opus-5-5", "x", tmp_path / "x.html", runner=FakeRunner({"claude": (OPUS, 0)}),
                    probe_first=False)
    assert report["ok"] is False and report["reason"] == "no file written"


@pytest.mark.parametrize("model,hint", [("claude-opus-5-5", "opus 5 5"), ("gpt-5.5", "gpt 5 5"),
                                        ("gemini-4-hydrogen-medium", "gemini 4 hydrogen")])
def test_name_hint_matches_how_prose_writes_the_model(mc, model, hint):
    assert mc.name_hint(model) == hint


# --- served model (hermes-agent-1ag.27) -------------------------------------------------------------

def _frame(kind, model):
    body = json.dumps({"type": kind, "sequence_number": 2, "response": {"id": "resp_1", "model": model,
                                                                        "instructions": "THE PROMPT"}})
    return f"2026-12-05T09:47:37.328231Z TRACE tungstenite::protocol: Received message {body}"


def test_codex_served_model_comes_from_the_server_reply_and_the_trace_stays_out_of_the_log(mc, tmp_path):
    out = tmp_path / "card.html"
    trace = "\n".join([_frame("response.created", "codex-auto-review"), _frame("response.completed", "codex-auto-review"),
                       _frame("response.created", "gpt-6.2-sol"), _frame("response.completed", "gpt-6.2-sol"),
                       "WARN codex_core: something worth keeping"])
    runner = FakeRunner({"codex": ('{"type":"turn.completed"}', 0, trace)}, write=(out, "x"))
    report = mc.run("codex", "gpt-6.2-sol", "x", out, runner=runner, probe_first=False)
    assert runner.calls[-1][1]["env"]["RUST_LOG"] == "tungstenite::protocol=trace"
    assert report["kind"] == "model_cli.run" and len(report["run_id"]) == 12
    assert report["served"] == ["gpt-6.2-sol"] and report["served_source"] == "api_response"
    assert report["aux"] == ["codex-auto-review"] and report["mismatch"] is False and report["warnings"] == []
    log = Path(report["log"]).read_text()
    assert "THE PROMPT" not in log and "tungstenite" not in log and "something worth keeping" in log


def test_codex_flags_another_served_model_and_says_nothing_without_a_trace(mc, tmp_path):
    out = tmp_path / "card.html"
    runner = FakeRunner({"codex": ("{}", 0, _frame("response.completed", "gpt-5.6-luna"))}, write=(out, "x"))
    report = mc.run("codex", "gpt-6.2-sol", "x", out, runner=runner, probe_first=False)
    assert report["served"] == ["gpt-5.6-luna"] and report["mismatch"] is True
    assert report["warnings"] == ["codex records that ['gpt-5.6-luna'] served this run, not gpt-6.2-sol"]
    quiet = mc.run("codex", "gpt-6.2-sol", "x", out, runner=FakeRunner({"codex": ("{}", 0)}, write=(out, "x")),
                   probe_first=False)
    assert quiet["served"] is None and quiet["served_reported"] is False and quiet["mismatch"] is None
    assert quiet["served_source"] is None and quiet["warnings"] == []


def test_claude_lists_its_own_chore_model_as_aux(mc, tmp_path):
    out = tmp_path / "card.html"
    usage = json.dumps({"modelUsage": {"claude-opus-5-5": {}, "claude-haiku-5-5": {}}})
    report = mc.run("claude", "claude-opus-5-5", "x", out, runner=FakeRunner({"claude": (usage, 0)}, write=(out, "x")),
                    probe_first=False)
    assert report["served"] == ["claude-opus-5-5"] and report["aux"] == ["claude-haiku-5-5"]
    assert report["served_source"] == "model_usage" and report["mismatch"] is False
    other = json.dumps({"modelUsage": {"claude-sonnet-5-5": {}}})
    flagged = mc.run("claude", "claude-opus-5-5", "x", out,
                     runner=FakeRunner({"claude": (other, 0)}, write=(out, "x")), probe_first=False)
    assert flagged["mismatch"] is True and "claude-sonnet-5-5" in flagged["warnings"][0]
