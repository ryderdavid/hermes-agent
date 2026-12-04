"""OS confinement for ``agy`` in the host-tools lane (hermes-agent-dkt.31, task 6.5).

Design Decision 15 of ``beads-epic-runner`` ("Antigravity in the host-tools lane needs more than the
plugin's guard"): the ``antigravity-subscription-directsdk`` plugin stops ``agy`` when it sees a native
tool step (a ``step_update`` of type ``tool``), but the stop comes after ``agy`` has emitted the step,
so nothing shows it happens before the tool runs. So ``agy`` itself runs under ``sandbox-exec``.

**How the plugin is made to use the seal.** The plugin runs in the worker's own Hermes process and
finds ``agy`` through ``ANTIGRAVITY_COMMAND`` / ``AGY_CLI_PATH`` / ``ANTIGRAVITY_CLI_PATH`` before
``PATH`` (:data:`LAUNCHER_ENV`). :func:`seal_env` writes a launcher into the attempt folder and points
all three at it; the worker env (:func:`hermes_cli.kanban_run_worker.worker_env`) carries them. The
launcher (:func:`main`) execs the real ``agy`` under ``sandbox-exec`` with a profile built at exec
time, so whatever ``agy`` starts, its native tools included, inherits it. Where the seal cannot run
(not macOS), or no real ``agy`` was found, the launcher refuses to start ``agy`` at all.

**What the profile allows** (:func:`profile`, built from :func:`antigravity_acp_seal.seal_profile`):
writes land only in the attempt's checkout, the plugin's own per-session workspace (the
``hermes_agy_*`` temp folder it runs ``agy`` in, with ``HOME`` inside it; deleted when the session
closes) and ``agy``'s state folder in the private home (its sign-in). The Git metadata, the snapshot,
the web cache and ``agy``'s policy files stay read-only. The owner's credential stores, the Keychain
and every Hermes home are closed, as for the ACP lane.

**Sign-in.** With the Keychain closed, ``agy`` cannot use the owner's Keychain sign-in that the plugin
normally links into its temp home. ``ANTIGRAVITY_CONFIG_DIR`` points the plugin at the private home's
``.gemini/antigravity-cli`` instead (the same private home as the ACP lane,
:func:`antigravity_acp_seal.default_private_home`), and with it set the plugin links no Keychain. That
home is signed in once by the owner, under the seal (:func:`antigravity_acp_seal.login_command`).
"""

from __future__ import annotations

import json
import os
import shlex
import shutil
import sys
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Mapping, Optional

LAUNCHER_ENV = ("ANTIGRAVITY_COMMAND", "AGY_CLI_PATH", "ANTIGRAVITY_CLI_PATH")
CONFIG_DIR_ENV = "ANTIGRAVITY_CONFIG_DIR"
STATE_REL = ".gemini/antigravity-cli"
WORKSPACE_PREFIX = "hermes_agy_"  # the plugin's tempfile.TemporaryDirectory(prefix=...)
SEAL_DIR = "agy-seal"
MARKER = "# hermes-agy-host-seal launcher"
_SEAL_SOURCE = Path(__file__).resolve().with_name("antigravity_acp_seal.py")


def _seal_module():
    """The ACP seal module, loaded by file so the launcher imports nothing else of Hermes."""
    name = "agent.transports.antigravity_acp_seal"
    if name in sys.modules:
        return sys.modules[name]
    import importlib.util
    spec = importlib.util.spec_from_file_location("_hermes_agy_seal", _SEAL_SOURCE)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module  # dataclasses look their module up while the class is built
    spec.loader.exec_module(module)
    return module


@dataclass(frozen=True)
class HostSeal:
    """What the launcher seals ``agy`` to (paths absolute)."""

    agy: Optional[str]                    # the real agy; None makes the launcher refuse
    checkout: str
    private_home: str                     # holds agy's sign-in under STATE_REL
    read_only: tuple[str, ...] = ()
    hermes_homes: tuple[str, ...] = ()

    @property
    def state_dir(self) -> str:
        return str(Path(self.private_home) / STATE_REL)

    def as_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: Mapping) -> HostSeal:
        return cls(agy=data.get("agy"), checkout=data["checkout"], private_home=data["private_home"],
                   read_only=tuple(data.get("read_only") or ()), hermes_homes=tuple(data.get("hermes_homes") or ()))


def is_launcher(path: os.PathLike | str) -> bool:
    try:
        with open(path, "rb") as fh:
            return MARKER.encode() in fh.read(512)
    except OSError:
        return False


def real_agy(env: Mapping[str, str] = os.environ) -> Optional[str]:
    """The ``agy`` the plugin would run without the seal (its own lookup order), never a launcher."""
    candidates = [env.get(key, "") for key in LAUNCHER_ENV] + [shutil.which("agy", path=env.get("PATH")) or ""]
    for candidate in candidates:
        if candidate and os.path.isfile(candidate) and os.access(candidate, os.X_OK) and not is_launcher(candidate):
            return os.path.realpath(candidate)
    return None


def workspace_of(cwd: str, seal: HostSeal) -> Optional[str]:
    """*cwd* when it is the plugin's per-session workspace, else ``None`` (then nothing is added)."""
    path = Path(os.path.realpath(cwd))
    if not path.name.startswith(WORKSPACE_PREFIX) or len(path.parts) < 4:
        return None
    seal_mod = _seal_module()
    owner = Path(os.path.realpath(seal_mod.owner_home()))
    for other in (seal.checkout, seal.private_home, str(owner), *seal.read_only, *seal.hermes_homes):
        other = Path(os.path.realpath(other))
        if path == other or path in other.parents:  # a folder that holds something it must not reach
            return None
    return str(path)


def profile(seal: HostSeal, workspace: Optional[str]) -> str:
    """The Seatbelt profile for one ``agy`` start: writable checkout, workspace and state folder."""
    seal_mod = _seal_module()
    policy = tuple(str(Path(seal.private_home) / rel) for rel in seal_mod.POLICY_RELS)
    return seal_mod.seal_profile(seal_mod.Seal(
        private_home=workspace or seal.state_dir, checkout=seal.checkout, scratch=seal.state_dir,
        read_only=tuple(dict.fromkeys((*seal.read_only, *policy))), hermes_homes=seal.hermes_homes))


def write_launcher(seal: HostSeal, directory: os.PathLike | str) -> Path:
    """Write ``<directory>/agy`` (the launcher) and its ``seal.json``; return the launcher."""
    directory = Path(directory)
    directory.mkdir(parents=True, exist_ok=True)
    config = directory / "seal.json"
    config.write_text(json.dumps(seal.as_dict(), sort_keys=True), encoding="utf-8")
    launcher = directory / "agy"
    words = [sys.executable, "-I", str(Path(__file__).resolve()), str(config)]
    launcher.write_text(f"#!/bin/sh\n{MARKER}\nexec {' '.join(shlex.quote(w) for w in words)} \"$@\"\n",
                        encoding="utf-8")
    launcher.chmod(0o755)
    return launcher


def seal_for(boundary, hermes_home: os.PathLike | str, agy: Optional[str],
             private_home: Optional[os.PathLike | str] = None, homes: tuple[str, ...] = ()) -> HostSeal:
    from agent.transports.antigravity_acp_seal import default_private_home
    homes = [str(hermes_home), *homes] + [os.environ[k] for k in ("HERMES_KANBAN_HOME",) if os.environ.get(k)]
    private_home = private_home or default_private_home(hermes_home)
    return HostSeal(agy=agy, checkout=boundary.checkout, private_home=str(private_home),
                    read_only=tuple(dict.fromkeys((boundary.git_common_dir, boundary.git_dir, boundary.snapshot,
                                                   boundary.web_cache))),
                    hermes_homes=tuple(dict.fromkeys(homes)))


def seal_env(boundary, hermes_home: Optional[os.PathLike | str] = None,
             private_home: Optional[os.PathLike | str] = None, homes: tuple[str, ...] = ()) -> dict[str, str]:
    """Env that makes the plugin start ``agy`` only through this attempt's launcher. *private_home*
    defaults to *hermes_home*'s (the worker's own Hermes home's) private agy home; *homes* are more
    Hermes homes to close."""
    from agent.transports.antigravity_acp_seal import ensure_private_home
    if hermes_home is None:
        from hermes_constants import get_hermes_home
        hermes_home = get_hermes_home()
    seal = seal_for(boundary, hermes_home, real_agy(), private_home, homes)
    ensure_private_home(seal.private_home)
    launcher = write_launcher(seal, Path(boundary.attempt_dir) / SEAL_DIR)
    return {**{key: str(launcher) for key in LAUNCHER_ENV}, CONFIG_DIR_ENV: seal.state_dir}


def main(argv: Optional[list[str]] = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    if not argv:
        print("usage: antigravity_host_seal.py <seal.json> [agy args...]", file=sys.stderr)
        return 2
    seal = HostSeal.from_dict(json.loads(Path(argv[0]).read_text(encoding="utf-8")))
    seal_mod = _seal_module()
    why = seal_mod.available()
    if why:
        print(f"hermes: agy was not started: it must run sealed, and {why}", file=sys.stderr)
        return 126
    if not seal.agy:
        print("hermes: agy was not started: no agy executable was found when the attempt began", file=sys.stderr)
        return 127
    workspace = workspace_of(os.getcwd(), seal)
    env = dict(os.environ)
    if workspace:  # keep agy's temp files inside its workspace (the system temp folder is not writable)
        scratch = Path(workspace) / "tmp"
        scratch.mkdir(exist_ok=True)
        env["TMPDIR"] = str(scratch)
    os.execve(seal_mod.SANDBOX_EXEC, [seal_mod.SANDBOX_EXEC, "-p", profile(seal, workspace), seal.agy, *argv[1:]],
              env)
    return 1  # not reached


__all__ = ["CONFIG_DIR_ENV", "LAUNCHER_ENV", "MARKER", "SEAL_DIR", "STATE_REL", "WORKSPACE_PREFIX", "HostSeal",
           "is_launcher", "main", "profile", "real_agy", "seal_env", "seal_for", "workspace_of", "write_launcher"]


if __name__ == "__main__":
    sys.exit(main())
