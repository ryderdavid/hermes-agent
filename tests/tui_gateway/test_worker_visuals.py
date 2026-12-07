"""Worker calls deliver to the owner's real surface store, not the worker transcript."""
from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from agent.delegation_context import delegated_child_context
from tests.tools.test_design_artifact_export import FakeOD, page
from tests.tui_gateway import test_ui_canvas as fixtures
from tools.design_artifact_export import design_artifact_export_tool
from tools.delegate_tool_child_run import _register_child
from tools.delegate_tool_registry import _unregister_subagent
from tools.registry import registry
from tools.worker_visuals import VisualTargets
from tui_gateway import server
from tui_gateway.methods_surfaces import _TEXT_ONLY_PENDING


gw = fixtures.gw
WORKER = "sa-0-testvisual"
CARD = {"name": "preview", "title": "Worker preview", "fallback_text": "Preview", "a2ui": 'root = Text("Ready")'}
DESIGN = {"project_id": "scratch", "artifact_id": "brief", "slug": "brief", "title": "Brief"}


@pytest.fixture
def worker(gw):
    import model_tools

    # Real discovery, as in the parent process before delegation dispatch.
    model_tools.get_tool_definitions(enabled_toolsets=["ui_surfaces", "ui_canvas"], quiet_mode=True)
    gw.advertise()
    gw.db.create_session("child", source="subagent", parent_session_id="chat")
    targets = VisualTargets(card="preview", canvas="plan", project_id="scratch", artifact_id="brief")
    child = SimpleNamespace(_subagent_id=WORKER, _delegate_depth=1, _visual_targets=targets)
    _register_child(child, SimpleNamespace(session_id="chat"), "Draw a preview", owner_session_id="ui-1",
                    owner_transport=gw.phone, owner_session_record=gw.sessions["ui-1"])

    def invoke(name, args, *, task_id=WORKER):
        # Deliberately give the worker unrelated ambient UI context. The registry's
        # dispatch-time ownership, not that context or a tool argument, selects the recipient.
        tokens = server._set_session_context("other", ui_session_id="ui-2")
        try:
            with delegated_child_context("child"):
                result = registry.dispatch(name, args, task_id=task_id)
                return json.loads(result) if isinstance(result, str) else result
        finally:
            server._clear_session_context(tokens)

    yield invoke
    _unregister_subagent(WORKER, agent=child)


def test_card_and_canvas_are_durable_and_scoped(gw, worker):
    assert "error" in worker("ui_render", CARD, task_id="other-worker")
    assert "error" in worker("ui_render", {**CARD, "name": "other"})
    assert worker("ui_render", {**CARD, "a2ui": 'root = FileRef("unpublished.html")'})["reason"] == "visual_path"
    card = worker("ui_render", CARD)
    assert card.get("revision") == 1, card
    assert worker("ui_render", CARD)["reason"] == "stale_revision"
    assert worker("ui_render", {**CARD, "base_revision": 1})["revision"] == 2
    canvas = worker("canvas_edit", {"surface": "plan", "ops": json.dumps(fixtures.START),
                                     "title": "Plan", "fallback_text": "Two stages"})
    assert canvas["revision"] == 1, canvas
    assert worker("canvas_edit", {"surface": "plan", "ops": json.dumps(fixtures.START),
                                  "base_revision": 99})["reason"] == "stale_revision"
    assert "error" in worker("canvas_edit", {"surface": "other", "ops": "[]"})
    assert {sid for _, sid, _ in gw.emitted} == {"ui-1"}
    gw.events("ui.surface.snapshot")  # Check the actual event contract.
    for made in (card, canvas):
        surface_id = made["surface_id"]
        snapshot = gw.call("ui.surface.get", surface_id=surface_id)["result"]["surface"]
        assert snapshot["message_id"]
        assert "error" in gw.call("ui.surface.get", session_id="ui-2", surface_id=surface_id)
    assert len(gw.store.list_for("chat")) == 2
    assert not gw.store.list_for("child") and not gw.store.list_for("other")
    shown = gw.db.get_messages("chat", include_compacted=True)
    assert len([row for row in shown if row.get("display_kind") == "ui_surface"]) == 2
    assert not gw.db.get_messages("chat")  # display rows never enter replay/model history
    # A replaced live tab may reuse its id; it is not the dispatch-time owner.
    gw.sessions["ui-1"] = dict(gw.sessions["ui-1"])
    assert "error" in worker("ui_render", {**CARD, "base_revision": 2})


def test_worker_file_is_a_stable_snapshot_not_a_source_file(gw, worker, monkeypatch):
    from tools import terminal_tool

    monkeypatch.setattr(terminal_tool, "get_session_cwd", lambda _task: str(gw.work))
    source = gw.work / "original.html"
    authored = b"<html><button>Try me</button></html>"
    source.write_bytes(authored)
    draft = {**CARD, "visual_file": "original.html"}
    out = worker("ui_render", draft)
    assert out.get("revision") == 1, out
    snapshot = gw.events("ui.surface.snapshot")[-1]["surface"]
    root = snapshot["payload"]["messages"][0]["createSurface"]["components"][0]
    assert root["component"] == "FileRef"
    published = Path(root["path"])
    source.write_text("<html>Unpublished</html>")
    assert published != source and published.read_bytes() == authored
    (gw.work / "main.py").write_text("print('source')")
    assert worker("ui_render", {**draft, "visual_file": "main.py"})["reason"] == "visual_format"


def test_open_design_revision_keeps_owner_and_previous_bytes(gw, worker, monkeypatch):
    from tools import design_artifact_export as exporter

    design = FakeOD()
    monkeypatch.setattr(exporter, "_client", lambda: design)
    monkeypatch.setattr(exporter, "check_design_artifacts_enabled", lambda: True)
    assert worker("design_artifact_export", {**DESIGN, "artifact_id": "other"})["reason"] == "worker_scope"
    first = worker("design_artifact_export", {**DESIGN, "revision_id": design.current})
    assert first["n"] == 1 and first["published_to_chat"], first
    original = Path(first["path"]).read_bytes()
    rev = design.write(page("Second version"))
    second = worker("design_artifact_export", {**DESIGN, "revision_id": rev, "base_n": 1})
    assert second["n"] == 2 and second["published_to_chat"], second
    assert Path(first["path"]).read_bytes() == original
    assert b"Second version" in Path(second["path"]).read_bytes()
    shown = gw.db.get_messages("chat", include_compacted=True)
    assert sum(first["media"] in row["content"] for row in shown) == 1
    assert sum(second["media"] in row["content"] for row in shown) == 1
    assert worker("design_artifact_export", {**DESIGN, "revision_id": design.current, "base_n": 1})["reason"] == "not_head"
    assert worker("design_artifact_export", {**DESIGN, "action": "restore", "base_n": 1})["reason"] == "worker_scope"
    history = {**DESIGN, "action": "history"}
    assert exporter.history(history, owner="chat")["head_n"] == 2
    tokens = server._set_session_context("other", ui_session_id="ui-2")
    try:
        assert json.loads(design_artifact_export_tool(history))["reason"] == "foreign_session"
    finally:
        server._clear_session_context(tokens)
    assert [sid for event, sid, _ in gw.emitted if event == "ui.surface.snapshot"] == ["ui-1", "ui-1"]


# ── a worker on a local model answers in text (surface-guardrails-and-baseline, hermes-agent-dc5.24) ──

LOCAL = SimpleNamespace(provider="lmstudio", base_url="http://127.0.0.1:1234/v1", requested_provider="")
CLOUD = SimpleNamespace(provider="openrouter", base_url="https://openrouter.ai/api/v1", requested_provider="")


@pytest.fixture
def runtime_of(monkeypatch):
    """``runtime_of(owner)`` puts the worker's own agent on *owner*'s provider. No owner config (no
    ``local:`` key) is read, and no socket leaves the process."""
    import socket

    from tools.delegate_tool_registry import _active_subagents

    real_connect = socket.socket.connect

    def refuse(*_a, **_k):
        raise OSError("network disabled in this test")
    monkeypatch.setattr(socket.socket, "connect", lambda self, address: refuse() if self.family in (
        socket.AF_INET, socket.AF_INET6) else real_connect(self, address))
    monkeypatch.setattr(socket, "create_connection", refuse)
    monkeypatch.setattr("hermes_cli.config.load_config_readonly", dict)

    def runtime_of(owner):
        vars(_active_subagents[WORKER]["agent"]).update(vars(owner))
    return runtime_of


def test_a_worker_on_a_local_model_is_refused_whatever_the_chat_runs_on(gw, worker, runtime_of):
    gw.sessions["ui-1"]["agent"] = SimpleNamespace(**vars(CLOUD))  # the chat is on a cloud model
    runtime_of(LOCAL)
    card = worker("ui_render", CARD)
    canvas = worker("canvas_edit", {"surface": "plan", "ops": json.dumps(fixtures.START),
                                     "title": "Plan", "fallback_text": "Two stages"})
    assert card["reason"] == canvas["reason"] == "local_model", (card, canvas)
    assert not gw.store.list_for("chat") and not gw.events("ui.surface.snapshot")
    assert not gw.sessions["ui-1"].get(_TEXT_ONLY_PENDING)  # the chat's own rows are not marked


def test_a_worker_on_a_cloud_model_draws_and_a_fallback_onto_a_local_one_is_refused(gw, worker, runtime_of):
    gw.sessions["ui-1"]["agent"] = SimpleNamespace(**vars(LOCAL))  # the chat's model does not decide
    runtime_of(CLOUD)
    assert worker("ui_render", CARD)["revision"] == 1
    assert worker("canvas_edit", {"surface": "plan", "ops": json.dumps(fixtures.START),
                                  "title": "Plan", "fallback_text": "Two stages"})["revision"] == 1
    runtime_of(LOCAL)  # a fallback moves the running worker onto a local model
    assert worker("ui_render", {**CARD, "base_revision": 1})["reason"] == "local_model"
    assert worker("canvas_edit", {"surface": "plan", "ops": "[]", "base_revision": 1})["reason"] == "local_model"
    assert {s.revision for s in gw.store.list_for("chat")} == {1}
