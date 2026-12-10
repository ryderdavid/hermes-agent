"""hermes-agent-1ag.27: ``model_cli.py run`` reports found in a worker's tool results become its thread's
``model_runs`` (requested vs served model)."""

import json

from agent import model_runs


def _report(**kw):
    base = {"kind": "model_cli.run", "run_id": "a1b2c3d4e5f6", "cli": "agy", "requested": "gemini-4-carbon-high",
            "out": "/tmp/card.html", "ok": True, "exit": 0, "served": ["gemini-4-carbon"],
            "served_label": "Gemini 4 Carbon (High)", "served_source": "conversation_db", "served_reported": True,
            "mismatch": False, "started_at": 1796450000.5, "duration_seconds": 212.4, "warnings": []}
    return {**base, **kw}


ROW = {"run_id": "a1b2c3d4e5f6", "cli": "agy", "requested": "gemini-4-carbon-high", "served": ["gemini-4-carbon"],
       "mismatch": False, "served_label": "Gemini 4 Carbon (High)", "source": "conversation_db", "ok": True,
       "started_at": 1796450000.5, "duration_seconds": 212.4}


def test_a_terminal_result_nests_the_report_in_its_output():
    stdout = "probing...\n" + json.dumps(_report(), indent=2) + "\n"
    result = json.dumps({"output": stdout, "exit_code": 0, "error": None})
    assert model_runs.runs_in_result(result) == [ROW]
    assert model_runs.runs_in_result(stdout) == [ROW]


def test_two_runs_in_one_result_and_a_repeat_counts_once():
    codex = _report(run_id="ffffffffffff", cli="codex", requested="gpt-6.2-sol", served=["gpt-5.6-luna"],
                    served_label=None, served_source="api_response", mismatch=True)
    text = json.dumps(_report(), indent=2) + "\n" + json.dumps(codex) + "\n" + json.dumps(_report())
    runs = model_runs.runs_in_result(text)
    assert [r["run_id"] for r in runs] == ["a1b2c3d4e5f6", "ffffffffffff"]
    assert runs[1]["served"] == ["gpt-5.6-luna"] and runs[1]["mismatch"] is True and "served_label" not in runs[1]


def test_no_record_means_served_and_mismatch_are_null():
    [row] = model_runs.runs_in_result(json.dumps(_report(served=None, served_label=None, served_source=None,
                                                         served_reported=False, mismatch=None)))
    assert row["served"] is None and row["mismatch"] is None and "source" not in row


def test_other_json_and_plain_text_are_not_runs():
    assert model_runs.runs_in_result('{"kind": "other", "cli": "agy"}') == []
    assert model_runs.runs_in_result("the word model_cli.run in prose {not json}") == []
    assert model_runs.runs_in_result(None) == []
    assert model_runs.runs_in_result(json.dumps(_report(cli=""))) == []


def test_messages_merge_tool_rows_only_oldest_first():
    second = _report(run_id="bbbbbbbbbbbb", requested="gemini-4-neon-medium")
    messages = [{"role": "assistant", "content": json.dumps(second)},
                {"role": "tool", "content": json.dumps(_report())},
                {"role": "tool", "content": json.dumps({"output": json.dumps(second)})},
                {"role": "tool", "content": json.dumps(_report())}]
    assert [r["run_id"] for r in model_runs.runs_in_messages(messages)] == ["a1b2c3d4e5f6", "bbbbbbbbbbbb"]


def test_wire_coercion_keeps_known_keys_and_drops_junk():
    assert model_runs.coerce_runs([{**ROW, "secret": "x"}, {"cli": ""}, "junk"]) == [ROW]
    assert model_runs.coerce_runs("junk") is None and model_runs.coerce_runs([]) is None
