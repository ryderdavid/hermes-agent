"""Real service layer of the restart helper, exercised without touching live services.

Commands go through an injected runner, HTTP probes hit a loopback server, git probes run
against a throwaway repository. hermes-agent-166.
"""

from __future__ import annotations

import json
import os
import plistlib
import subprocess
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from restart_helper_daemon import RestartHelper
from restart_helper_protocol import HelperPaths, build_request, read_result, submit_request
from restart_helper_services import (
    LaunchdServices,
    discover_dashboard_base_url,
    http_status,
    read_gateway_pid,
)
from tests.helper.conftest import make_config

pytestmark = pytest.mark.platforms("posix")


class _Server:
    """Loopback HTTP server answering every GET with ``self.status``."""

    def __init__(self, status: int = 200) -> None:
        self.status = status
        owner = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                self.send_response(owner.status)
                self.end_headers()
                self.wfile.write(b"{}")

            def log_message(self, *args):
                pass

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = self.httpd.server_address[1]
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)

    def __enter__(self):
        self.thread.start()
        return self

    def __exit__(self, *exc):
        self.httpd.shutdown()
        self.httpd.server_close()


class _Runner:
    """Records argv/env and answers ``launchctl print`` with a canned PID."""

    def __init__(self, print_output: str = "", returncode: int = 0) -> None:
        self.calls = []
        self.print_output = print_output
        self.returncode = returncode

    def __call__(self, argv, **kwargs):
        self.calls.append((argv, kwargs))
        stdout = self.print_output if "print" in argv else "restarted"
        return subprocess.CompletedProcess(argv, self.returncode, stdout=stdout)


def _services(tmp_path, runner=None, **config):
    return LaunchdServices(make_config(**config), tmp_path / "hh", uid=501, home=tmp_path / "home",
                           runner=runner or _Runner())


def test_restart_argv_is_fixed_and_environment_scrubbed(tmp_path, monkeypatch):
    monkeypatch.setenv("_HERMES_GATEWAY", "1")
    monkeypatch.setenv("OPENAI_API_KEY", "sk-test")
    runner = _Runner()
    services = _services(tmp_path, runner, hermes_bin="/opt/h/bin/hermes", launchctl_bin="/bin/launchctl")

    services.restart("gateway", 5)
    services.restart("dashboard", 5)

    (gw_argv, gw_kwargs), (dash_argv, _) = runner.calls
    assert gw_argv == ["/opt/h/bin/hermes", "gateway", "restart"]
    assert dash_argv == ["/bin/launchctl", "kickstart", "-k", "gui/501/ai.hermes.dashboard"]
    assert "shell" not in gw_kwargs
    assert set(gw_kwargs["env"]) == {"HOME", "HERMES_HOME", "PATH", "LANG"}
    assert gw_kwargs["env"]["HERMES_HOME"] == str(tmp_path / "hh")


def test_request_text_never_reaches_a_command(tmp_path):
    """End to end with the real service layer: request fields only land in records."""
    hermes_home = tmp_path / "hh"
    paths = HelperPaths.for_home(hermes_home)
    runner = _Runner()
    services = LaunchdServices(make_config(require_clean_tree=False, gateway_timeout_seconds=0),
                               hermes_home, uid=501, home=tmp_path, runner=runner)
    helper = RestartHelper(paths, services.config, services, sleep=lambda s: None)
    helper.prepare()
    evil = "x; touch pwned $(id) `id` && hermes gateway stop"
    request = build_request("both", created_at=helper.clock(), reason=evil, requested_by=evil)
    submit_request(paths, request)

    helper.poll_once()

    executed = [argv for argv, _ in runner.calls]
    assert ["/usr/bin/true", "gateway", "restart"] in executed
    assert not any(evil in token for argv in executed for token in argv)
    assert read_result(paths, request["id"])["request_reason"] == evil


def test_dashboard_pid_from_launchctl_print(tmp_path):
    services = _services(tmp_path, _Runner(print_output="state = running\n\tpid = 4242\n"))
    assert services.pid("dashboard") == 4242
    assert _services(tmp_path, _Runner(print_output="state = waiting\n")).pid("dashboard") is None


def test_gateway_pid_reads_json_or_bare_record(tmp_path):
    (tmp_path / "gateway.pid").write_text(json.dumps({"pid": os.getpid(), "start_time": 1}))
    assert read_gateway_pid(tmp_path) == os.getpid()
    (tmp_path / "gateway.pid").write_text(str(os.getpid()))
    assert read_gateway_pid(tmp_path) == os.getpid()
    (tmp_path / "gateway.pid").write_text(json.dumps({"pid": 2**22 + 12345}))
    assert read_gateway_pid(tmp_path) is None
    (tmp_path / "gateway.pid").unlink()
    assert read_gateway_pid(tmp_path) is None


@pytest.mark.parametrize(("status", "ok"), [(200, True), (503, False)])
def test_gateway_health_requires_200(tmp_path, status, ok):
    with _Server(status) as server:
        probe = _services(tmp_path, gateway_port=server.port).health("gateway")
    assert (probe.ok, probe.status) == (ok, status)


@pytest.mark.parametrize(("status", "ok"), [(200, True), (401, True), (502, False)])
def test_dashboard_reachable_means_non_5xx(tmp_path, status, ok):
    with _Server(status) as server:
        probe = _services(tmp_path, dashboard_url=f"http://127.0.0.1:{server.port}").health("dashboard")
    assert probe.ok is ok and probe.url.endswith("/api/status")


def test_unreachable_endpoint_is_not_ok():
    with _Server() as server:
        port = server.port
    status, error = http_status(f"http://127.0.0.1:{port}/health", timeout=2)
    assert status is None and error


def test_dashboard_url_discovery_order(tmp_path):
    hermes_home, agents = tmp_path / "hh", tmp_path / "agents"
    (hermes_home / "logs").mkdir(parents=True)
    agents.mkdir()
    config = make_config()

    assert discover_dashboard_base_url(config, hermes_home, agents) == ("http://127.0.0.1:9119", "default")

    (hermes_home / "logs" / "gui.log").write_text("x Dashboard binding to 10.0.0.1 with auth\ny Dashboard binding to 100.64.0.2 with auth\n")
    assert discover_dashboard_base_url(config, hermes_home, agents) == ("http://100.64.0.2:9119", "gui_log")

    with open(agents / "ai.hermes.dashboard.plist", "wb") as handle:
        plistlib.dump({"ProgramArguments": ["hermes", "dashboard", "--host", "100.64.0.9", "--port", "9200"]}, handle)
    assert discover_dashboard_base_url(config, hermes_home, agents) == ("http://100.64.0.9:9200", "launchagent_plist")

    pinned = make_config(dashboard_url="http://127.0.0.1:1234")
    assert discover_dashboard_base_url(pinned, hermes_home, agents) == ("http://127.0.0.1:1234", "config")


def _git(repo, *args):
    subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True,
                   env={**os.environ, "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1",
                        "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.invalid",
                        "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.invalid"})


def test_checkout_state_reports_head_branch_tags_and_dirt(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "release")
    (repo / "f.txt").write_text("1")
    _git(repo, "add", "f.txt")
    _git(repo, "commit", "-q", "-m", "c")
    _git(repo, "tag", "v1.0.0-you.1")
    services = LaunchdServices(make_config(checkout=str(repo), git_bin="/usr/bin/git"), tmp_path, uid=501, home=tmp_path)

    state = services.checkout_state()
    assert len(state["head"]) == 40 and state["branch"] == "release"
    assert state["tags"] == ["v1.0.0-you.1"] and state["dirty"] is False

    (repo / "untracked.txt").write_text("ignored")
    assert services.checkout_state()["dirty"] is False
    (repo / "f.txt").write_text("2")
    assert services.checkout_state()["dirty"] is True
