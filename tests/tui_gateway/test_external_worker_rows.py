"""External-worker roster fields: the legacy JSON-RPC row and the session-authority row carry the same
``worker_state`` / ``runtime`` / ``model`` values, the row validates against the typed contract, and the
``threads.external_workers`` capability is advertised."""

from __future__ import annotations

from agent.antigravity_worker import AntigravityWorker
from agent.transports.antigravity_acp_options import Requested


class _Session:
    state = "idle"
    accepting_steer = False

    def provenance(self):
        return {"kind": "external", "agent": "antigravity", "agent_version": "1.5.21", "protocol_version": 1,
                "acp_session_id": "acp-1",
                "model": {"requested": "gemini-4-neon", "value": "gemini-4-neon", "source": "explicit", "confirmed": True},
                "effort": {"requested": "medium", "value": "medium", "source": "explicit", "state": "acknowledged"}}


class _Child:
    session_id = "child-session"
    model = "gemini-4-neon"


def _record():
    child = _Child()
    child._antigravity_worker = AntigravityWorker(object(), "agy", "1.5.21", "/tmp", Requested("gemini-4-neon"),
                                                  Requested("medium"), "x", session=_Session(), child=child)
    return {"subagent_id": "sa-1", "goal": "g", "status": "completed", "model": "placeholder", "agent": child,
            "accepting_steer": False, "depth": 0}


def test_both_surfaces_serve_identical_worker_fields():
    from gateway.session_ancillary import subagent_row
    from tui_gateway.methods_subagents import _SUBAGENT_SNAPSHOT_FIELDS
    from tools.delegate_tool_worker_rows import worker_row_fields
    record = _record()
    legacy = {**{k: record.get(k) for k in _SUBAGENT_SNAPSHOT_FIELDS}, **worker_row_fields(record)}
    authority = subagent_row(record)
    for key in ("worker_state", "runtime", "model", "status", "accepting_steer", "subagent_id"):
        assert legacy[key] == authority[key], key
    assert legacy["worker_state"] == "idle" and legacy["model"] == "gemini-4-neon"


def test_row_validates_against_contract():
    from tools.delegate_tool_worker_rows import worker_row_fields
    from tui_gateway.contracts.profiles_vault_complete_foreign_subagents import SubagentSnapshot
    record = _record()
    row = SubagentSnapshot.model_validate({**{k: v for k, v in record.items() if k != "agent"},
                                           **worker_row_fields(record)})
    assert row.worker_state.value == "idle" and row.runtime.effort.state == "acknowledged"
    assert row.status.value == "completed"


def test_native_child_runtime_marks_default_effort_unconfirmed():
    from tools.delegate_tool_worker_rows import worker_row_fields

    class Native:
        model = "claude-opus-5-5"
        reasoning_config = {"enabled": True, "effort": "high"}
    fields = worker_row_fields({"agent": Native()})
    assert "worker_state" not in fields
    assert fields["runtime"]["kind"] == "hermes"
    assert fields["runtime"]["effort"] == {"requested": None, "value": "high", "source": "route_default",
                                           "state": "default"}
    native = Native()
    native._delegate_effort = {"requested": "medium", "value": "medium", "source": "explicit", "state": "sent"}
    assert worker_row_fields({"agent": native})["runtime"]["effort"]["state"] == "sent"


def test_capability_key_advertised():
    from tui_gateway.methods_threads import THREAD_CAPABILITIES
    assert "threads.external_workers" in THREAD_CAPABILITIES
