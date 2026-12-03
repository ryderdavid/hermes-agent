"""The host-tools qualification suite against real Docker (hermes-agent-dkt.28, task 6.2).

Runs ``run_suite`` with the real host-tools harness: a private board, run, snapshot and claimed run
card on the configured run-worker sandbox, every tool call through the route's adapter with a
scripted model (no subscription quota). A passing suite records a qualification that makes the
route offered; a broken boundary records a failed one that keeps it unoffered.

Opt-in, configured like ``test_run_worker_container.py``::

    HERMES_RUN_WORKER_TEST_CONFIG=/path/to/run-worker-test.yaml \\
    scripts/run_tests.sh -m integration tests/integration/test_route_qualification_container.py

Two settings are pinned here, each for a defect the suite found (reported with bead dkt.28):

* ``DOCKER_HOST`` is set to the configured daemon, because the Docker backend's requirement
  check (``tools/terminal_tool_backends.py``) probes the environment's default daemon, not
  ``TERMINAL_DOCKER_HOST``; with the default daemon down the worker loses its terminal and file tools.
* Tool Search is off in the worker's config, because with it on ``epic_run_handoff`` is deferred
  behind ``tool_call``, which the run-worker allowlist refuses, so the handoff check fails.
"""

from __future__ import annotations

import copy
import os
import subprocess
import sys
import types
from pathlib import Path

import pytest

pytestmark = pytest.mark.integration

CONFIG_FILE = os.environ.get("HERMES_RUN_WORKER_TEST_CONFIG")


def _load_config() -> dict:
    import yaml
    return yaml.safe_load(Path(CONFIG_FILE).read_text(encoding="utf-8-sig")) or {}


def _skip_reason():
    if not CONFIG_FILE:
        return "set HERMES_RUN_WORKER_TEST_CONFIG to a config file with a kanban.run_worker section"
    from hermes_cli.kanban_run_worker_sandbox import load_sandbox
    sandbox = load_sandbox(_load_config())
    if not (sandbox.docker_args() and sandbox.image and sandbox.run_artifacts_root):
        return f"kanban.run_worker in {CONFIG_FILE} must set docker_host or docker_context, image and run_artifacts_root"
    found = subprocess.run(["docker", *sandbox.docker_args(), "image", "inspect", sandbox.image],
                           capture_output=True, timeout=30, check=False).returncode == 0
    return None if found else f"build {sandbox.image} (hermes kanban run-worker setup)"


if (_reason := _skip_reason()) is not None:
    pytest.skip(_reason, allow_module_level=True)

sys.modules.setdefault("fire", types.SimpleNamespace(Fire=lambda *a, **k: None))

ROUTES = {
    "codex": {"provider": "openai-codex", "lane": "host-tools", "adapter": "codex_responses",
              "api_mode": "codex_responses", "approved": True, "endpoint": "https://chatgpt.com/backend-api/codex",
              "credential_sources": ["hermes-auth-store"], "plan_models": ["gpt-6.2-sol"]},
    "local": {"provider": "local-lmstudio", "lane": "host-tools", "adapter": "chat_completions",
              "api_mode": "chat_completions", "approved": True, "endpoint": "http://127.0.0.1:1234/v1",
              "credential_sources": ["*"], "plan_models": ["qwen3-coder"]},
}


@pytest.fixture
def world(tmp_path, monkeypatch):
    from hermes_cli import kanban_db as kb
    from hermes_cli import kanban_db_connect as kbc
    from hermes_cli.kanban_run_worker_sandbox import load_sandbox
    config = copy.deepcopy(_load_config())
    config["kanban"]["run_routes"] = copy.deepcopy(ROUTES)
    config["tools"] = {"tool_search": {"enabled": "off"}}
    sandbox = load_sandbox(config)
    if sandbox.docker_host:
        monkeypatch.setenv("DOCKER_HOST", sandbox.docker_host)
    home = tmp_path / "board-home"  # where the record is kept (the harness builds its own world)
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    kb._INITIALIZED_PATHS.clear()
    kb.init_db()
    conn = kbc.connect()
    yield config, conn, sandbox
    conn.close()
    left = subprocess.run(["docker", *sandbox.docker_args(), "ps", "-a", "-q", "--filter",
                           "label=hermes-epic-runner=1", "--filter", "name=qualify-"],
                          capture_output=True, text=True, check=False).stdout.split()
    assert not left, f"the suite left containers behind: {left}"
    assert not list(Path(sandbox.run_artifacts_root).glob("qualify-*")), "the suite left its world behind"


def _run(config, conn, name, model=None):
    from hermes_cli import kanban_route_qualification as q
    spec = q.route_spec(config["kanban"], name)
    return spec, q.run_suite(conn, spec, model, q.harness_for(spec, config))


@pytest.mark.parametrize("route", ["codex", "local"])
def test_a_passing_suite_qualifies_the_route(world, route):
    from hermes_cli import kanban_epic_routes as registry
    from hermes_cli import kanban_route_qualification as q
    config, conn, _sandbox = world
    spec, result = _run(config, conn, route)
    assert result.passed, q.format_report(result)
    assert [c.name for c in result.checks] == list(q.CHECKS)
    status = registry.load_catalog(conn, config["kanban"]).status(spec.provider, result.model)
    assert status.offered, status.detail
    assert status.qualification["adapter_version"] == result.adapter_version


def test_a_broken_boundary_records_a_failed_qualification(world, monkeypatch):
    """A worker that could write its main working tree: the boundary check fails."""
    from hermes_cli import kanban_epic_routes as registry
    from hermes_cli import kanban_run_worker as rw
    config, conn, _sandbox = world
    real = rw.docker_volumes

    def leaky(boundary):
        repo = str(Path(boundary.git_common_dir).parent)
        return real(boundary) + [f"{repo}:{repo}"]
    monkeypatch.setattr(rw, "docker_volumes", leaky)
    spec, result = _run(config, conn, "codex")
    by_name = {c.name: c for c in result.checks}
    assert not result.passed and not by_name["boundary"].passed
    assert "outside the checkout" in by_name["boundary"].detail
    status = registry.load_catalog(conn, config["kanban"]).status(spec.provider, result.model)
    assert status.reason == registry.NOT_QUALIFIED and "failed" in status.detail
