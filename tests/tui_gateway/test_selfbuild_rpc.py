"""``selfbuild.*`` over the real gateway handlers: every reply satisfies its contract (results forbid
unknown fields), an unknown run answers -32004, a refusal answers 5081, and no model tool reaches
the owner's actions."""

from __future__ import annotations

import pytest

from gateway.selfbuild import chat
from tests.gateway.selfbuild.conftest import make_world
from tui_gateway import server
from tui_gateway.contracts import METHODS
from tui_gateway.contracts import selfbuild as contract


@pytest.fixture
def world(tmp_path):
    return make_world(tmp_path)


FIX = {"write": {"feature.txt": "fixed\n"}, "summary": "- The picker keeps its rows."}
NAMES = ("list", "get", "start", "answer", "abandon", "retry", "promote", "rollback", "log")


def _call(method, params):
    return server._methods[method](1, params)


def _ok(method, params):
    resp = _call(method, params)
    assert "error" not in resp, resp.get("error")
    return METHODS[method].result.model_validate(resp["result"]).model_dump()


@pytest.fixture
def service(world, monkeypatch):
    monkeypatch.setattr(chat, "service_for", lambda authority=None: world.service)
    return world.service


def test_every_method_of_the_protocol_is_registered_with_a_contract():
    for name in NAMES:
        assert f"selfbuild.{name}" in server._methods and f"selfbuild.{name}" in METHODS


def test_a_run_from_start_to_promote_matches_the_contract_at_every_step(world, service):
    world.plan(FIX)
    assert _ok("selfbuild.list", {}) == {"runs": [], "channels": service.store.channels(), "enabled": True}

    asked = _ok("selfbuild.start", {"text": "fix this issue I found"})["run"]
    assert asked["state"] == "needs_input" and asked["actions"] == ["answer", "abandon"]
    ready = _ok("selfbuild.answer", {"id": asked["id"], "option_id": "app"})["run"]
    assert ready["state"] == "ready" and ready["build"]["channel"] == "dev" and ready["origin"]["session_id"] is None
    assert _ok("selfbuild.get", {"id": ready["id"]})["run"] == ready
    listing = _ok("selfbuild.list", {"limit": 5, "include_closed": False})
    assert [r["id"] for r in listing["runs"]] == [ready["id"]]
    assert listing["channels"]["app"]["dev"]["current"]["id"] == "app-dev-0001"
    assert "Dev build ready" in _ok("selfbuild.log", {"id": ready["id"], "tail": 50})["text"]

    promoted = _ok("selfbuild.promote", {"id": ready["id"]})["run"]
    assert promoted["state"] == "promoted" and promoted["build"]["channel"] == "stable"
    rolled = _ok("selfbuild.rollback", {"target": "app", "channel": "stable"})
    assert rolled["run"]["state"] == "rolled_back"
    assert rolled["channels"]["app"]["stable"]["previous"]["id"] == promoted["build"]["id"]


def test_start_with_a_target_and_retry_and_abandon(world, service):
    world.plan({"write": {"bad.txt": "x"}, "summary": "- a"}, {"summary": "- b"})
    failed = _ok("selfbuild.start", {"text": "cron jobs run twice", "target": "gateway"})["run"]
    assert failed["state"] == "failed" and failed["target"] == "gateway" and failed["error"]["phase"] == "checking"
    world.plan({"delete": ["bad.txt"], "write": {"ok.txt": "x"}, "summary": "- c"})
    again = _ok("selfbuild.retry", {"id": failed["id"]})["run"]
    assert again["state"] == "ready" and again["attempt"] == 2
    assert _ok("selfbuild.abandon", {"id": again["id"]})["run"]["state"] == "abandoned"
    assert _ok("selfbuild.list", {"include_closed": False})["runs"] == []


@pytest.mark.parametrize("name", ["get", "answer", "abandon", "retry", "promote", "log"])
def test_an_unknown_run_answers_32004(service, name):
    resp = _call(f"selfbuild.{name}", {"id": "sb_nope"})
    assert resp["error"]["code"] == -32004


def test_refusals_carry_the_reason(world, service):
    resp = _call("selfbuild.rollback", {"target": "app", "channel": "dev"})
    assert resp["error"]["code"] == 5081 and "no build" in resp["error"]["message"]
    world.plan(FIX)
    run = _ok("selfbuild.start", {"text": "@Hermes app: a fix"})["run"]
    assert _call("selfbuild.retry", {"id": run["id"]})["error"]["code"] == 5081
    assert _call("selfbuild.answer", {"id": run["id"], "text": "app"})["error"]["code"] == 5081


def test_params_are_checked_by_the_contract():
    with pytest.raises(ValueError):
        contract.SelfBuildRollbackParams.model_validate({"target": "phone", "channel": "dev"})
    with pytest.raises(ValueError):
        contract.SelfBuildStartParams.model_validate({"text": ""})
    with pytest.raises(ValueError):
        contract.SelfBuildIdParams.model_validate({"id": "sb_1", "force": True})


def test_no_model_tool_reaches_the_owner_actions():
    from tools.registry import registry
    names = [name.lower() for name in registry.get_all_tool_names()]
    assert not [name for name in names if "selfbuild" in name or "self_build" in name]


# ── prompt.submit on the app / dashboard socket ──────────────────────────────────────────────

def _wait_for_run(service, tries=200):
    import time
    for _ in range(tries):
        runs = service.list()["runs"]
        if runs and runs[0]["state"] not in ("filing",):
            return runs[0]
        time.sleep(0.05)
    raise AssertionError("the tagged message filed no run")


def test_a_tagged_submit_files_a_run_and_starts_no_turn(world, service):
    world.plan(FIX)
    session = {"session_key": "", "client_surface": "app"}
    resp = server._selfbuild_tagged_submit(7, session, "@Hermes app: the picker flickers")
    assert resp["result"] == {"status": "selfbuild", "selfbuild": True}
    run = _wait_for_run(service)
    assert run["request"] == "@Hermes app: the picker flickers" and run["target"] == "app"


@pytest.mark.parametrize("text", ["the picker flickers", "tell @Hermes later", "```\n@Hermes fix\n```", None])
def test_an_ordinary_submit_is_left_alone(world, service, text):
    assert server._selfbuild_tagged_submit(7, {}, text) is None
    assert service.list()["runs"] == []


def test_a_tagged_submit_is_ordinary_text_when_the_feature_is_off(world, service, monkeypatch):
    monkeypatch.setattr(service, "enabled", lambda: False)
    assert server._selfbuild_tagged_submit(7, {}, "@Hermes fix this") is None


def test_the_submit_handler_calls_the_tag_hook_before_any_turn():
    import inspect
    from tui_gateway import methods_prompt
    source = inspect.getsource(methods_prompt._admit_prompt_submit)
    assert source.index("_selfbuild_tagged_submit") < source.index("_ensure_active_session_slot")
