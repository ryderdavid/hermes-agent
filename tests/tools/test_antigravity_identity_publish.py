"""An Antigravity task publishes only its ACP-confirmed identity: relayed ``subagent.*`` events never carry the
coordinator's model, then carry the server-reported one; the route report, live manifest and stored child
session show the acknowledged thinking level instead of the inherited effort."""

from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import patch

import pytest

from agent.antigravity_worker import close_all_workers
from tests.agent._antigravity_fixtures import make_agy
from tests.tools.test_delegate_antigravity_e2e import _parent


@pytest.fixture(autouse=True)
def _cleanup():
    yield
    close_all_workers("test_teardown")


def _delegate(tmp_path, task, parent_effort="high"):
    (tmp_path / "ws").mkdir(exist_ok=True)
    shim, _log = make_agy(tmp_path, "ok")
    cfg = {"external_workers": {"antigravity": {"command": str(shim), "startup_timeout_seconds": 5}}}
    events: list[tuple[str, object]] = []
    with patch("tools.delegate_tool._load_config", return_value=cfg):
        from tools.delegate_tool import delegate_task
        parent = _parent(tmp_path)
        parent.reasoning_config = {"enabled": True, "effort": parent_effort}
        parent.tool_progress_callback = lambda event, *a, **kw: events.append((event, kw.get("model")))
        result = json.loads(delegate_task(tasks=[task], parent_agent=parent, background=False))
    return result, events


def test_relayed_events_carry_only_the_confirmed_model(tmp_path):
    result, events = _delegate(tmp_path, {"goal": "use-tool", "worker_runtime": "antigravity",
                                          "worker_model": "Gemini 4 Carbon", "reasoning_effort": "medium"})
    assert result["results"][0]["status"] == "completed"
    models = [model for _event, model in events]
    assert "claude-opus-5-5" not in models  # the coordinator's model is never the worker's identity
    by_event = dict(events)
    assert by_event["subagent.spawn_requested"] is None
    assert by_event["subagent.tool"] == by_event["subagent.complete"] == "gemini-4-carbon"


def test_route_manifest_and_session_report_the_acknowledged_effort(tmp_path):
    result, _ = _delegate(tmp_path, {"goal": "Reply ok", "worker_runtime": "antigravity",
                                     "worker_model": "Gemini 4 Carbon", "reasoning_effort": "medium"})
    entry = result["results"][0]
    assert entry["route"]["model"] == "gemini-4-carbon"
    assert entry["route"]["reasoning_effort"] == "medium"  # not the parent's inherited "high"
    manifest = json.loads((Path(entry["live_transcript"]).parent / "manifest.json").read_text(encoding="utf-8"))
    task = manifest["tasks"][0]
    assert manifest["model"] == task["model"] == "gemini-4-carbon"
    assert task["runtime"]["model"]["confirmed"] is True
    assert task["runtime"]["effort"] == {"requested": "medium", "value": "medium", "source": "explicit",
                                         "state": "acknowledged"}


def test_unrequested_values_publish_as_antigravity_defaults_not_inherited(tmp_path):
    result, _ = _delegate(tmp_path, {"goal": "Reply ok", "worker_runtime": "antigravity"}, parent_effort="xhigh")
    entry = result["results"][0]
    effort = entry["runtime"]["effort"]
    assert effort["source"] == "antigravity_default" and effort["requested"] is None
    assert effort["value"] and entry["route"]["reasoning_effort"] == effort["value"] != "xhigh"
    assert entry["runtime"]["model"]["confirmed"] is False


def test_stored_child_session_gets_the_confirmed_identity(tmp_path):
    from hermes_state import SessionDB
    from tools.delegate_tool_worker_rows import publish_runtime_identity
    db = SessionDB(db_path=tmp_path / "state.db")
    db.create_session(session_id="child-1", source="subagent",
                      model_config={"reasoning_config": {"enabled": True, "effort": "high"}})

    class _Worker:
        subagent_id = None

        def provenance(self):
            return {"model": {"requested": "Gemini 4 Carbon", "value": "gemini-4-carbon", "source": "explicit",
                              "confirmed": True},
                    "effort": {"requested": "medium", "value": "medium", "source": "explicit",
                               "state": "acknowledged"}}

    class _Child:
        session_id, _session_db, model, reasoning_config = "child-1", db, None, {"effort": "high"}

    child = _Child()
    publish_runtime_identity(child, _Worker())
    row = db.get_session("child-1")
    assert row["model"] == "gemini-4-carbon"
    assert json.loads(row["model_config"])["reasoning_config"] == {"enabled": True, "effort": "medium"}
    assert child.model == "gemini-4-carbon" and child.reasoning_config == {"enabled": True, "effort": "medium"}
    db.close()
