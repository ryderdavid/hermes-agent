"""Fixtures for self-build tests: real git repositories in a temp dir, a fake worker agent, fake
build and APK tools (small scripts), a recording ``bd`` runner, and a service wired to them.
Nothing here touches a real repository, a board, launchd or the network."""

import json
import subprocess
import sys
import textwrap
from pathlib import Path
from types import SimpleNamespace

import pytest

from gateway.selfbuild.beads import Beads
from gateway.selfbuild.service import SelfBuildService
from gateway.selfbuild.settings import RELEASE_CERT_SHA256, parse_settings

DEV_PACKAGE = "com.ryderdavid.hermes_you.compose.dev"
RELEASE_PACKAGE = "com.ryderdavid.hermes_you.compose"

_WORKER = '''
import json, pathlib, sys, time
worktree, plan_file = pathlib.Path(sys.argv[1]), pathlib.Path(sys.argv[2])
plan = json.loads(plan_file.read_text())
step = plan.pop(0) if plan else {"summary": "- nothing"}
plan_file.write_text(json.dumps(plan))
print("fake worker step", json.dumps(step))
for rel, content in (step.get("write") or {}).items():
    path = worktree / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content)
for rel in step.get("delete") or []:
    (worktree / rel).unlink()
if step.get("started"):
    pathlib.Path(step["started"]).write_text("x")
if step.get("wait_for"):
    while not pathlib.Path(step["wait_for"]).exists():
        time.sleep(0.05)
scratch = worktree / ".selfbuild"
scratch.mkdir(exist_ok=True)
if step.get("blocked"):
    (scratch / "blocked.md").write_text(step["blocked"])
elif step.get("summary"):
    (scratch / "summary.md").write_text(step["summary"])
sys.exit(step.get("exit", 0))
'''

_BUILD = '''
import json, pathlib, re, sys
kind, package, cert = sys.argv[1], sys.argv[2], sys.argv[3]
if pathlib.Path("break_build.txt").exists():
    print("compile error: break_build.txt"); sys.exit(1)
text = pathlib.Path("app/build.gradle.kts").read_text()
version = re.search(r'versionName = "([^"]+)"', text).group(1)
code = re.search(r"versionCode = (\\d+)", text).group(1)
if kind == "debug":
    version, code, name = f"{version}-dev.{sys.argv[4]}", "1", "app-debug.apk"
else:
    name = "app-release-signed.apk"
out = pathlib.Path("app/build/outputs/apk") / kind
out.mkdir(parents=True, exist_ok=True)
(out / name).write_text(json.dumps({"package": package, "code": code, "version": version, "cert": cert,
                                    "content": pathlib.Path("feature.txt").read_text() if pathlib.Path("feature.txt").exists() else ""}))
print("built", name, version)
'''

_APKTOOL = '''
import json, pathlib, sys
mode, apk = sys.argv[1], json.loads(pathlib.Path(sys.argv[2]).read_text())
if mode == "badging":
    print(f"package: name='{apk['package']}' versionCode='{apk['code']}' versionName='{apk['version']}'")
elif apk["cert"]:
    print("Signer #1 certificate SHA-256 digest: " + apk["cert"])
else:
    print("DOES NOT VERIFY"); sys.exit(1)
'''


def git(repo, *args):
    return subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True, text=True).stdout.strip()


def make_repo(root: Path, branch: str, files: dict) -> Path:
    root.mkdir(parents=True)
    git(root, "init", "-q", "-b", branch)
    for key, value in (("user.name", "Test"), ("user.email", "test@example.invalid"),
                       ("commit.gpgsign", "false"), ("tag.gpgsign", "false")):
        git(root, "config", key, value)
    for rel, content in files.items():
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content)
    git(root, "add", "-A")
    git(root, "commit", "-q", "-m", "initial")
    return root


class FakeBd:
    """Stands in for the ``bd`` CLI: records every call, hands out ids per repository."""

    def __init__(self):
        self.calls, self.fail_create = [], False
        self._n = 0

    def __call__(self, args, cwd):
        self.calls.append((list(args), Path(cwd)))
        if args[0] == "create":
            if self.fail_create:
                return subprocess.CompletedProcess(args, 1, "", "database is locked")
            self._n += 1
            prefix = "hc" if Path(cwd).name == "hermes-compose" else "hermes-agent"
            return subprocess.CompletedProcess(args, 0, json.dumps({"id": f"{prefix}-t{self._n}"}), "")
        return subprocess.CompletedProcess(args, 0, "", "")

    def of(self, verb):
        return [args for args, _ in self.calls if args[0] == verb]


class FakeDevGateway:
    def __init__(self):
        self.deployed, self.fail, self.rolled_back = [], None, 0

    def deploy(self, ref, *, log=print, cancel=None):
        from gateway.selfbuild.devgateway import DeployFailed
        if self.fail:
            raise DeployFailed(self.fail, "health: connection refused", rolled_back=True)
        self.deployed.append(ref)
        return {"current": ref}

    def rollback(self, *, log=print, cancel=None):
        self.rolled_back += 1
        return {}


def make_world(tmp_path):
    """Two repositories, the fake tools and a service whose runs execute inline (``start``
    returns when the run has stopped moving)."""
    app = make_repo(tmp_path / "hermes-compose", "main", {
        "app/build.gradle.kts": 'android {\n    defaultConfig {\n        versionCode = 12\n'
                                '        versionName = "3.0.0-compose.12"\n    }\n}\n',
        "README.md": "app\n"})
    gateway = make_repo(tmp_path / "hermes-agent", "local/epic-runner", {"README.md": "gateway\n"})
    tools = tmp_path / "tools"
    tools.mkdir()
    for name, body in (("worker.py", _WORKER), ("build.py", _BUILD), ("apktool.py", _APKTOOL)):
        (tools / name).write_text(textwrap.dedent(body))
    plan = tmp_path / "plan.json"
    plan.write_text("[]")
    py = sys.executable
    check = f"{py} -c \"import pathlib,sys; sys.exit(1 if pathlib.Path('bad.txt').exists() else 0)\""
    raw = {
        "enabled": True,
        "worker": {"command": [py, str(tools / "worker.py"), "{worktree}", str(plan)], "budget_seconds": 60},
        "repos": {
            "app": {
                "path": str(app), "env": {}, "checks": [check],
                "build_command": f"{py} {tools / 'build.py'} debug {DEV_PACKAGE} aa:bb {{n}}",
                "badging_command": [py, str(tools / "apktool.py"), "badging", "{apk}"],
                "signature_command": [py, str(tools / "apktool.py"), "certs", "{apk}"],
                "release_command": f"{py} {tools / 'build.py'} release {RELEASE_PACKAGE} {RELEASE_CERT_SHA256}",
                "releases_dir": str(tmp_path / "releases"),
            },
            "gateway": {"path": str(gateway), "checks": [check],
                        "live_deploy_command": "deploy-live {sha}"},
        },
    }
    bd, dev, launched = FakeBd(), FakeDevGateway(), []

    def launch(command, log_file, exit_file):
        launched.append(SimpleNamespace(command=command, log_file=Path(log_file), exit_file=Path(exit_file)))
        Path(log_file).write_text("deploy output\n")
        return 2 ** 22 + 12345  # no such process: the result is whatever the exit file says

    def build(spawn=lambda fn, *args: fn(*args), settings=None):
        return SelfBuildService(tmp_path / "home" / "selfbuild", home=tmp_path / "home",
                                settings=lambda: parse_settings(settings or raw), beads=Beads(bd), llm=None,
                                spawn=spawn, devgateway=lambda _settings: dev, launch=launch, watch_pending=False)

    def set_plan(*steps):
        plan.write_text(json.dumps(list(steps)))

    return SimpleNamespace(app=app, gateway=gateway, raw=raw, bd=bd, dev=dev, launched=launched, plan=set_plan,
                           service=build(), build=build, tmp=tmp_path, git=git)


@pytest.fixture
def world(tmp_path):
    return make_world(tmp_path)
