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
        out, code, *err = self.answers.get(" ".join(cmd[:2]), self.answers.get(cmd[0], ("", 0)))
        return subprocess.CompletedProcess(cmd, code, out, err[0] if err else "")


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


def _varint(n):
    out = bytearray()
    while True:
        byte, n = n & 0x7F, n >> 7
        out.append(byte | (0x80 if n else 0))
        if not n:
            return bytes(out)


def _field(number, value):
    if isinstance(value, int):
        return _varint(number << 3) + _varint(value)
    data = value.encode() if isinstance(value, str) else value
    return _varint(number << 3 | 2) + _varint(len(data)) + data


def _agy_store(tmp_path, conversation, base, label, configured):
    import sqlite3
    folder = tmp_path / "conversations"
    folder.mkdir(exist_ok=True)
    gen = _field(19, base) + _field(20, _field(2, "MODEL_PLACEHOLDER_M527")) + _field(21, label) + _field(3, 7)
    blob = _field(1, gen) + _field(3, _field(28, configured) + _field(13, _field(39, b"\x01"))) + _field(5, 42)
    with sqlite3.connect(folder / f"{conversation}.db") as conn:
        conn.execute("CREATE TABLE gen_metadata (idx integer, data blob, size integer NOT NULL DEFAULT 0, "
                     "PRIMARY KEY (idx))")
        conn.execute("INSERT INTO gen_metadata VALUES (0, ?, ?)", (blob, len(blob)))
    return folder


CONVERSATION = "aa44a9a9-90b3-462d-8aad-ce9ef9849509"


def test_agy_served_model_comes_from_its_conversation_store(mc, tmp_path):
    out = tmp_path / "card.html"
    store = _agy_store(tmp_path, CONVERSATION, "gemini-4-carbon", "Gemini 4 Carbon (High)", "gemini-4-carbon-high")
    runner = FakeRunner({"agy": (json.dumps({"conversation_id": CONVERSATION, "status": "ok"}), 0)}, write=(out, "x"))
    report = mc.run("agy", "gemini-4-carbon-high", "x", out, runner=runner, probe_first=False, conversations=store)
    assert report["served"] == ["gemini-4-carbon"] and report["served_label"] == "Gemini 4 Carbon (High)"
    assert report["served_source"] == "conversation_db" and report["configured"] == "gemini-4-carbon-high"
    assert report["mismatch"] is False and report["warnings"] == []


@pytest.mark.parametrize("base, label", [("gemini-4-hydrogen", "Gemini 4 Hydrogen (High)"),
                                         ("gemini-4-carbon", "Gemini 4 Carbon (Low)")])
def test_agy_flags_another_model_or_effort(mc, tmp_path, base, label):
    out = tmp_path / "card.html"
    store = _agy_store(tmp_path, CONVERSATION, base, label, "gemini-4-carbon-high")
    runner = FakeRunner({"agy": (json.dumps({"conversation_id": CONVERSATION}), 0)}, write=(out, "x"))
    report = mc.run("agy", "gemini-4-carbon-high", "x", out, runner=runner, probe_first=False, conversations=store)
    assert report["mismatch"] is True and label in report["warnings"][0]


def test_agy_without_a_store_reports_nothing(mc, tmp_path):
    out = tmp_path / "card.html"
    runner = FakeRunner({"agy": (json.dumps({"conversation_id": "../../etc/passwd"}), 0)}, write=(out, "x"))
    report = mc.run("agy", "gemini-4-carbon-high", "x", out, runner=runner, probe_first=False,
                    conversations=tmp_path)
    assert report["served"] is None and report["mismatch"] is None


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
