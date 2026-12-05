"""model-cli-runs: probe before dispatch, tested run commands, served-model and name checks
(hermes-agent-1ag.16 / .17 / .18). No live CLI calls: subprocess.run is replaced."""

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
        if self.write and cmd[:2] != ["agy", "models"]:
            path, text = self.write
            Path(path).write_text(text)
        out, code = self.answers.get(" ".join(cmd[:2]), self.answers.get(cmd[0], ("", 0)))
        return subprocess.CompletedProcess(cmd, code, out, "")


AGY_MODELS = "Fetching available models...\ngemini-4-carbon-high\tGemini 4 Carbon (High)\n" \
             "gemini-4-hydrogen-medium\tGemini 4 Hydrogen (Medium)\n"


def test_probe_reports_each_unreachable_model_with_its_reason(mc, tmp_path):
    cache = tmp_path / "models_cache.json"
    cache.write_text(json.dumps({"models": [{"slug": "gpt-6.2-sol"}, {"slug": "gpt-5.6-luna"}]}))
    runner = FakeRunner({"agy models": (AGY_MODELS, 0)})
    codex = mc.probe_codex("gpt-5.5", runner, cache=cache)
    assert not codex["reachable"] and "does not offer gpt-5.5" in codex["reason"]
    assert mc.probe_codex("gpt-6.2-sol", runner, cache=cache)["reachable"]
    assert not mc.probe("agy", "gemini-3-pro", runner)["reachable"]
    bare = mc.probe("agy", "gemini-4-hydrogen", runner)
    assert not bare["reachable"] and bare["candidates"] == ["gemini-4-hydrogen-medium"]
    assert mc.probe("agy", "gemini-4-carbon-high", runner)["reachable"]
    assert not mc.probe("gemini", "gemini-3-flash", runner)["reachable"]


def test_probe_claude_needs_the_requested_model_to_serve(mc):
    good = FakeRunner({"claude": (json.dumps({"is_error": False, "modelUsage": {"claude-opus-5-5": {}}}), 0)})
    assert mc.probe("claude", "claude-opus-5-5", good)["reachable"]
    other = FakeRunner({"claude": (json.dumps({"is_error": False, "modelUsage": {"claude-sonnet-5-5": {}}}), 0)})
    assert not mc.probe("claude", "claude-opus-5-5", other)["reachable"]


def test_api_keys_never_reach_a_cli(mc, monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "x")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "x")
    runner = FakeRunner({"agy models": (AGY_MODELS, 0)})
    mc.probe("agy", "gemini-4-carbon-high", runner)
    env = runner.calls[0][1]["env"]
    assert "GEMINI_API_KEY" not in env and "ANTHROPIC_API_KEY" not in env


def test_run_refuses_an_unreachable_model_and_runs_nothing_else(mc, tmp_path):
    runner = FakeRunner({"agy models": (AGY_MODELS, 0)})
    report = mc.run("agy", "gemini-3-pro", "Describe yourself.", tmp_path / "card.html", runner=runner)
    assert report["ok"] is False and "gemini-3-pro" in report["reason"]
    assert [c[0][:2] for c in runner.calls] == [["agy", "models"]]


def test_agy_run_tells_the_model_shell_is_off_and_allows_only_its_folder(mc, tmp_path):
    out = tmp_path / "card.html"
    runner = FakeRunner({"agy models": (AGY_MODELS, 0), "agy": ("{}", 0)},
                        write=(out, "<h1>Gemini 4 Carbon</h1>"))
    report = mc.run("agy", "gemini-4-carbon-high", "Describe yourself.", out, runner=runner,
                    expect_name="Gemini 4 Carbon")
    cmd = runner.calls[-1][0]
    assert "accept-edits" in cmd and "Shell commands are not available" in cmd[-1]
    assert "Refer to yourself as Gemini 4 Carbon." in cmd[-1]
    assert report["served"] is None and report["served_reported"] is False
    settings = json.loads(cmd[cmd.index("--settings") + 1])
    assert settings["useG1Credits"] is False
    assert settings["permissions"]["allow"] == [f"write_file({tmp_path}/**)", f"read_file({tmp_path}/**)"]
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
    out = tmp_path / "google-gemini-3-pro.html"
    runner = FakeRunner({"agy models": (AGY_MODELS, 0), "agy": ("{}", 0)},
                        write=(out, "<h1>Gemini 4 Carbon</h1> model card"))
    report = mc.run("agy", "gemini-4-hydrogen-medium", "Describe yourself.", out, runner=runner,
                    expect_name="Gemini 4 Hydrogen")
    assert report["names_model"] is False
    assert any("never names Gemini 4 Hydrogen" in w for w in report["warnings"])


def test_without_expect_name_there_is_no_name_check(mc, tmp_path):
    """A review or other non-self task must not raise a names_model false alarm."""
    out = tmp_path / "review.md"
    runner = FakeRunner({"agy models": (AGY_MODELS, 0), "agy": ("{}", 0)}, write=(out, "## Front end"))
    report = mc.run("agy", "gemini-4-carbon-high", "Review this.", out, runner=runner)
    assert report["ok"] and "names_model" not in report and report["warnings"] == []


def test_a_leftover_file_is_moved_aside_and_never_passes(mc, tmp_path):
    out = tmp_path / "card.html"
    out.write_text("<h1>old</h1>")
    runner = FakeRunner({"agy models": (AGY_MODELS, 0), "agy": ("{}", 0)})
    report = mc.run("agy", "gemini-4-carbon-high", "Describe yourself.", out, runner=runner)
    assert report["ok"] is False and report["reason"] == "no file written"
    assert (tmp_path / "card.html.prev").read_text() == "<h1>old</h1>"


def test_a_live_lock_refuses_a_second_writer_and_a_stale_one_is_cleared(mc, tmp_path):
    import os
    out = tmp_path / "card.html"
    (tmp_path / "card.html.lock").write_text(str(os.getpid()))
    runner = FakeRunner({"agy models": (AGY_MODELS, 0), "agy": ("{}", 0)}, write=(out, "x"))
    report = mc.run("agy", "gemini-4-carbon-high", "x", out, runner=runner)
    assert report["ok"] is False and "another run" in report["reason"]
    (tmp_path / "card.html.lock").write_text("999999999")
    assert mc.run("agy", "gemini-4-carbon-high", "x", out, runner=runner)["ok"]
    assert not (tmp_path / "card.html.lock").exists()


def test_skip_probe_runs_the_model_directly(mc, tmp_path):
    out = tmp_path / "card.html"
    runner = FakeRunner({"agy": ("{}", 0)}, write=(out, "x"))
    report = mc.run("agy", "gemini-4-carbon-high", "x", out, runner=runner, probe_first=False)
    assert report["ok"] and [c[0][0] for c in runner.calls] == ["agy"]


def test_the_cli_runs_in_its_own_process_group(mc):
    import sys
    proc = mc._group_run([sys.executable, "-c", "import os; print(os.getpgrp() == os.getpid())"], timeout=30)
    assert proc.stdout.strip() == "True"


def test_no_file_written_is_not_ok(mc, tmp_path):
    runner = FakeRunner({"agy models": (AGY_MODELS, 0), "agy": ("{}", 0)})
    report = mc.run("agy", "gemini-4-carbon-high", "Describe yourself.", tmp_path / "x.html", runner=runner)
    assert report["ok"] is False and report["reason"] == "no file written"


@pytest.mark.parametrize("model,hint", [("claude-opus-5-5", "opus 5 5"), ("gpt-5.5", "gpt 5 5"),
                                        ("gemini-4-hydrogen-medium", "gemini 4 hydrogen")])
def test_name_hint_matches_how_prose_writes_the_model(mc, model, hint):
    assert mc.name_hint(model) == hint
