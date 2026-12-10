"""The DEV gateway: a second Hermes instance beside the live one, for self-build gateway builds.

Modelled on the "Hermes Green" stack: its own checkout (``<gateway repo>/.worktrees/dev-channel``,
detached at the deployed commit), its own profile (``dev``), its own ports (API 8652, dashboard
9121) and its own launchd jobs (``ai.hermes.dev.gateway`` / ``ai.hermes.dev.dashboard``). It
never touches the live checkout, the live profile or the live jobs.

``deploy`` is the only way a commit gets onto it: remember the commit that runs now, check out
the new one, restart both jobs, poll health. If health does not come back, the old commit is
checked out and restarted, and the deploy fails. The Python environment is the checkout's own:
the launcher is ``scripts/run-in-hermes-env``, which syncs it when the lock file changed.

Everything that touches the machine goes through ``runner`` (a subprocess) and ``health``, both
injectable, so the logic is tested with fakes and no launchd job is ever created by a test.
"""

from __future__ import annotations

import json
import os
import plistlib
import secrets
import subprocess
import sys
import threading
import urllib.error
import urllib.request
from pathlib import Path
from typing import Callable, Optional

from gateway.selfbuild.settings import Settings, fill

Runner = Callable[[list, Optional[Path]], tuple]
CHECKOUT_NAME = "dev-channel"
ROLES = ("gateway", "dashboard")
_CREDENTIALS = ("gateway-key", "dashboard-password", "dashboard-signing-key")
_POLL_SECONDS = 5.0
INSTALL_HINT = "Run: hermes selfbuild dev-gateway install"

_STACK = '''"""launchd entry point of the Hermes DEV gateway (written by `hermes selfbuild dev-gateway install`)."""
import json
import os
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
CFG = json.loads((HERE / "stack.json").read_text(encoding="utf-8")  # windows-footgun: ok)


def credential(name):
    return (HERE / "credentials" / name).read_text(encoding="utf-8").strip()  # windows-footgun: ok


def main(role):
    os.umask(0o077)
    home = Path.home()
    bind = CFG["bind"]
    env = {"HOME": str(home), "USER": home.name, "LOGNAME": home.name, "PATH": CFG["path"],
           "HERMES_HOME": CFG["profile_home"], "HERMES_DISABLE_LAZY_INSTALLS": "1",
           "GATEWAY_MULTIPLEX_PROFILES": "false",
           "API_SERVER_ENABLED": "true", "API_SERVER_HOST": bind,
           "API_SERVER_PORT": str(CFG["api_port"]), "API_SERVER_KEY": credential("gateway-key"),
           "HERMES_DASHBOARD_BASIC_AUTH_USERNAME": "dev",
           "HERMES_DASHBOARD_BASIC_AUTH_PASSWORD": credential("dashboard-password"),
           "HERMES_DASHBOARD_BASIC_AUTH_SECRET": credential("dashboard-signing-key")}
    if role == "dashboard":
        args = ["dashboard", "--isolated", "--no-open", "--skip-build", "--host", bind,
                "--port", str(CFG["dashboard_port"])]
    elif role == "gateway":
        args = ["gateway", "run"]
    else:
        raise SystemExit("Unknown role")
    launcher = CFG["launcher"]
    os.chdir(CFG["checkout"])
    os.execve(launcher[0], [*launcher, *args], env)


if __name__ == "__main__":
    main(sys.argv[1])
'''


class DeployFailed(Exception):
    def __init__(self, message: str, detail: str = "", rolled_back: bool = False):
        super().__init__(message)
        self.detail, self.rolled_back = detail, rolled_back


def _subprocess_runner(argv: list, cwd: Optional[Path]) -> tuple:
    try:
        proc = subprocess.run([str(a) for a in argv], cwd=str(cwd) if cwd else None,
                              capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=1800,
                              check=False)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return 127, str(exc)
    return proc.returncode, ((proc.stdout or "") + (proc.stderr or "")).strip()


def _http_ok(url: str, *, accept_auth: bool = False) -> Optional[str]:
    """``None`` when *url* answers; else why not."""
    try:
        with urllib.request.urlopen(url, timeout=5) as response:
            body = response.read(65536)
    except urllib.error.HTTPError as exc:
        return None if accept_auth and exc.code in (401, 403) else f"{url}: HTTP {exc.code}"
    except (OSError, ValueError) as exc:
        return f"{url}: {type(exc).__name__}: {exc}"
    if accept_auth:
        return None
    try:
        status = json.loads(body).get("status")
    except (ValueError, AttributeError):
        return f"{url}: not JSON"
    return None if status == "ok" else f"{url}: status {status!r}"


def _sleep(seconds: float, cancel: Optional[threading.Event]) -> bool:
    """Wait between health polls; True when the run was cancelled meanwhile."""
    return (cancel or threading.Event()).wait(seconds)


class DevGateway:
    def __init__(self, settings: Settings, state_dir: Path, *, runner: Optional[Runner] = None,
                 health: Optional[Callable[[], Optional[str]]] = None,
                 launch_agents: Optional[Path] = None, profile_home: Optional[Path] = None,
                 uid: Optional[int] = None,
                 sleep: Optional[Callable[[float, Optional[threading.Event]], bool]] = None):
        self.settings, self.state_dir = settings, Path(state_dir)
        self.cfg = settings.dev_gateway
        self._run = runner or _subprocess_runner
        self._health = health or self._probe
        self.launch_agents = launch_agents or (Path.home() / "Library" / "LaunchAgents")
        self._profile_home = profile_home
        self.uid = os.getuid() if uid is None else uid
        self._sleep = sleep or _sleep

    # ── where things are ──────────────────────────────────────────────────────────────────────

    @property
    def repo(self) -> Path:
        return self.settings.repo_path("gateway")

    @property
    def checkout(self) -> Path:
        from hermes_cli.worktree_paths import worktree_path
        return worktree_path(self.repo, CHECKOUT_NAME)

    @property
    def profile_home(self) -> Path:
        if self._profile_home is not None:
            return self._profile_home
        from hermes_cli.profiles import get_profile_dir
        return get_profile_dir(str(self.cfg["profile"]))

    def label(self, role: str) -> str:
        return f"{self.cfg['label']}.{role}"

    def plist(self, role: str) -> Path:
        return self.launch_agents / f"{self.label(role)}.plist"

    def _domain(self, role: str) -> str:
        return f"gui/{self.uid}/{self.label(role)}"

    def _host(self) -> str:
        bind = str(self.cfg["bind"])
        return "127.0.0.1" if bind in ("0.0.0.0", "::", "") else bind

    def _probe(self) -> Optional[str]:
        host = self._host()
        return (_http_ok(f"http://{host}:{int(self.cfg['api_port'])}/health")
                or _http_ok(f"http://{host}:{int(self.cfg['dashboard_port'])}/api/status", accept_auth=True))

    def installed(self) -> bool:
        return (self.checkout / ".git").exists() and all(self.plist(role).is_file() for role in ROLES)

    # ── state ─────────────────────────────────────────────────────────────────────────────────

    def state(self) -> dict:
        try:
            data = json.loads((self.state_dir / "state.json").read_text())
        except (OSError, ValueError):
            data = {}
        return {"current": data.get("current"), "previous": data.get("previous")}

    def _save_state(self, current: Optional[str], previous: Optional[str]) -> None:
        self.state_dir.mkdir(parents=True, exist_ok=True)
        tmp = self.state_dir / f".state.{os.getpid()}.tmp"
        tmp.write_text(json.dumps({"current": current, "previous": previous}))
        os.replace(tmp, self.state_dir / "state.json")

    def _git(self, *args: str, cwd: Optional[Path] = None) -> str:
        code, out = self._run(["git", *args], cwd or self.checkout)
        if code != 0:
            raise DeployFailed(f"git {args[0]} failed in the dev checkout", out[-2000:])
        return out.strip()

    # ── install / start / stop / status ───────────────────────────────────────────────────────

    def _must(self, argv: list, cwd: Optional[Path], what: str) -> str:
        code, out = self._run(argv, cwd)
        if code != 0:
            raise DeployFailed(f"{what} failed (exit {code})", out[-2000:])
        return out

    def install(self, ref: Optional[str] = None, *, log: Callable[[str], None] = print) -> dict:
        """Create the checkout, the profile, the credentials, the launcher and the two launchd
        jobs, then load them. Safe to run again: existing pieces are kept."""
        from hermes_cli.worktree_paths import ensure_worktrees_excluded
        os.umask(0o077)
        checkout = self.checkout
        if not (checkout / ".git").exists():
            ensure_worktrees_excluded(self.repo)
            start = ref or self.settings.repo("gateway")["branch"]
            self._must(["git", "worktree", "add", "--detach", str(checkout), start], self.repo,
                       "Creating the dev checkout")
            log(f"dev checkout created at {checkout} ({start})")
        profile = str(self.cfg["profile"])
        if not self.profile_home.is_dir():
            self._must([sys.executable, "-m", "hermes_cli.main", "profile", "create", profile, "--clone"],
                       None, f"Creating profile {profile}")
            log(f"profile {profile} created at {self.profile_home}")
        # The dev instance must never start self-build runs of its own.
        self._must([sys.executable, "-m", "hermes_cli.main", "-p", profile, "config", "set",
                    "selfbuild.enabled", "false"], None, "Turning self-build off in the dev profile")
        # A cloned profile carries the live API server's port in its config, and config wins over
        # the launcher's env: pin the dev instance to its own port so it never asks for live's.
        for key, value in (("platforms.api_server.enabled", "true"),
                           ("platforms.api_server.extra.port", str(int(self.cfg["api_port"]))),
                           ("platforms.api_server.extra.host", str(self.cfg["bind"]))):
            self._must([sys.executable, "-m", "hermes_cli.main", "-p", profile, "config", "set", key, value],
                       None, f"Setting {key} in the dev profile")
        credentials = self.state_dir / "credentials"
        credentials.mkdir(mode=0o700, parents=True, exist_ok=True)
        (self.state_dir / "logs").mkdir(mode=0o700, exist_ok=True)
        for name in _CREDENTIALS:
            try:
                with open(credentials / name, "x") as handle:
                    handle.write(secrets.token_urlsafe(32))
            except FileExistsError:
                pass
        launcher = [fill(part, {"checkout": checkout}) for part in self.cfg["launcher"]]
        home = Path.home()
        (self.state_dir / "stack.json").write_text(json.dumps({
            "bind": str(self.cfg["bind"]), "api_port": int(self.cfg["api_port"]),
            "dashboard_port": int(self.cfg["dashboard_port"]), "profile_home": str(self.profile_home),
            "checkout": str(checkout), "launcher": launcher,
            "path": f"{home}/.local/bin:/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin",
        }, indent=1))
        (self.state_dir / "stack.py").write_text(_STACK)
        log("warming the dev checkout's Python environment (first time can take minutes)")
        self._must([*launcher, "--version"], checkout, "Preparing the dev checkout's environment")
        self.launch_agents.mkdir(parents=True, exist_ok=True)
        for role in ROLES:
            with open(self.plist(role), "wb") as handle:
                plistlib.dump({
                    "Label": self.label(role),
                    "ProgramArguments": ["/usr/bin/python3", str(self.state_dir / "stack.py"), role],
                    "WorkingDirectory": str(self.state_dir), "RunAtLoad": True, "KeepAlive": True,
                    "ThrottleInterval": 20,
                    "StandardOutPath": str(self.state_dir / "logs" / f"{role}.log"),
                    "StandardErrorPath": str(self.state_dir / "logs" / f"{role}.err")}, handle)
        if self.state()["current"] is None:
            self._save_state(self._git("rev-parse", "HEAD"), None)
        self.start(log=log)
        return self.status()

    def _loaded(self, role: str) -> bool:
        return self._run(["launchctl", "print", self._domain(role)], None)[0] == 0

    def start(self, *, log: Callable[[str], None] = print) -> None:
        if not self.installed():
            raise DeployFailed(f"The dev gateway is not installed. {INSTALL_HINT}")
        for role in ROLES:
            if self._loaded(role):
                self._must(["launchctl", "kickstart", "-k", self._domain(role)], None, f"Restarting {self.label(role)}")
            else:
                self._must(["launchctl", "bootstrap", f"gui/{self.uid}", str(self.plist(role))], None,
                           f"Loading {self.label(role)}")
            log(f"{self.label(role)} started")

    def stop(self, *, log: Callable[[str], None] = print) -> None:
        for role in ROLES:
            if self._loaded(role):
                self._must(["launchctl", "bootout", self._domain(role)], None, f"Stopping {self.label(role)}")
                log(f"{self.label(role)} stopped")

    def status(self) -> dict:
        installed = self.installed()
        head = None
        if (self.checkout / ".git").exists():
            code, out = self._run(["git", "rev-parse", "HEAD"], self.checkout)
            head = out.strip() if code == 0 else None
        return {"installed": installed, "checkout": str(self.checkout), "commit": head,
                "profile_home": str(self.profile_home), **self.state(),
                "jobs": {self.label(role): self._loaded(role) for role in ROLES},
                "unhealthy": self._health() if installed else "not installed",
                "api_port": int(self.cfg["api_port"]), "dashboard_port": int(self.cfg["dashboard_port"])}

    # ── deploy / rollback ─────────────────────────────────────────────────────────────────────

    def _restart(self) -> None:
        for role in ROLES:
            self._must(["launchctl", "kickstart", "-k", self._domain(role)], None, f"Restarting {self.label(role)}")

    def _wait_healthy(self, cancel: Optional[threading.Event]) -> Optional[str]:
        """``None`` once healthy; else the last reason after the health window."""
        attempts = max(1, int(float(self.cfg.get("health_timeout") or 600) // _POLL_SECONDS))
        reason: Optional[str] = "not checked"
        for _ in range(attempts):
            reason = self._health()
            if reason is None:
                return None
            if self._sleep(_POLL_SECONDS, cancel):
                return "cancelled"
        return reason

    def deploy(self, ref: str, *, log: Callable[[str], None] = print,
               cancel: Optional[threading.Event] = None) -> dict:
        """Put *ref* on the dev instance. On a failed health check the previous commit is
        restored and ``DeployFailed`` is raised; state is only saved for a healthy deploy."""
        if not self.installed():
            raise DeployFailed(f"The dev gateway is not installed. {INSTALL_HINT}")
        previous = self._git("rev-parse", "HEAD")
        target = self._git("rev-parse", "--verify", f"{ref}^{{commit}}")
        log(f"dev gateway: {previous[:12]} -> {target[:12]}")
        self._git("checkout", "--detach", "--quiet", target)
        try:
            self._restart()
            reason = self._wait_healthy(cancel)
        except DeployFailed as failure:
            reason = f"{failure}: {failure.detail}"
        if reason is None:
            self._save_state(target, previous)
            log("dev gateway: healthy")
            return {"current": target, "previous": previous}
        log(f"dev gateway: unhealthy ({reason}); restoring {previous[:12]}")
        self._git("checkout", "--detach", "--quiet", previous)
        restored: Optional[str]
        try:
            self._restart()
            restored = self._wait_healthy(None)
        except DeployFailed as failure:
            restored = str(failure)
        if restored is None:
            raise DeployFailed("The dev gateway did not become healthy on this commit; "
                               "the previous one is running again", reason, rolled_back=True)
        raise DeployFailed("The dev gateway did not become healthy on this commit, and the previous "
                           "one is unhealthy too", f"{reason}\nafter restore: {restored}")

    def rollback(self, *, log: Callable[[str], None] = print,
                 cancel: Optional[threading.Event] = None) -> dict:
        previous = self.state()["previous"]
        if not previous:
            raise DeployFailed("The dev gateway has no previous commit to return to")
        return self.deploy(previous, log=log, cancel=cancel)
