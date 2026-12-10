"""``hermes selfbuild``: the dev-gateway verbs reach the dev instance only, and failures exit 1."""

import argparse
import json

import pytest

from gateway.selfbuild.devgateway import DeployFailed
from hermes_cli.subcommands import selfbuild as cmd


class Dev:
    def __init__(self):
        self.calls, self.fail = [], False

    def _do(self, name, *args):
        self.calls.append((name, *args))
        if self.fail:
            raise DeployFailed("The dev gateway did not become healthy", "health: HTTP 500", rolled_back=True)

    def install(self, ref=None):
        self._do("install", ref)

    def start(self):
        self._do("start")

    def stop(self):
        self._do("stop")

    def deploy(self, ref):
        self._do("deploy", ref)

    def rollback(self):
        self._do("rollback")

    def status(self):
        return {"installed": True, "checkout": "/repo/.worktrees/dev-channel", "commit": "abc", "unhealthy": None,
                "api_port": 8652, "dashboard_port": 9121, "jobs": {"ai.hermes.dev.gateway": True}}


@pytest.fixture
def dev(monkeypatch):
    fake = Dev()
    monkeypatch.setattr(cmd, "_dev_gateway", lambda: fake)
    return fake


def _run(*argv):
    parser = argparse.ArgumentParser()
    cmd.build_selfbuild_parser(parser.add_subparsers(dest="command"))
    args = parser.parse_args(["selfbuild", *argv])
    return args.func(args)


def test_each_verb_calls_the_dev_instance_and_prints_its_status(dev, capsys):
    assert _run("dev-gateway", "install") == 0
    assert _run("dev-gateway", "deploy", "dev/hermes-agent-1-1") == 0
    assert _run("dev-gateway", "rollback") == 0
    assert _run("dev-gateway", "stop") == 0
    assert _run("dev-gateway", "start") == 0
    assert _run("dev-gateway", "status", "--json") == 0
    assert dev.calls == [("install", None), ("deploy", "dev/hermes-agent-1-1"), ("rollback",), ("stop",), ("start",)]
    out = capsys.readouterr().out
    assert json.loads(out.strip().splitlines()[-1])["api_port"] == 8652
    assert "job ai.hermes.dev.gateway: loaded" in out and "health: ok" in out


def test_a_failed_deploy_exits_1_and_says_why(dev, capsys):
    dev.fail = True
    assert _run("dev-gateway", "deploy", "HEAD") == 1
    err = capsys.readouterr().err
    assert "did not become healthy" in err and "HTTP 500" in err


def test_deploy_needs_a_ref(dev):
    with pytest.raises(SystemExit):
        _run("dev-gateway", "deploy")
