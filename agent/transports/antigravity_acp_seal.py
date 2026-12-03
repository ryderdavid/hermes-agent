"""The private configuration home and OS seal for ``agy acp`` run workers (hermes-agent-dkt.32).

Design Decision 15 of ``beads-epic-runner`` ("Antigravity through ACP"): ``agy`` runs with a private
configuration home that is already signed in, and the owner's credential stores stay out of reach of
the agent's tools.

**What the seal is.** ``agy acp`` runs under ``/usr/bin/sandbox-exec`` with the profile
:func:`seal_profile` writes. A Seatbelt profile binds a process and everything it starts, so it binds
``agy``, its in-process file tools, the shell commands it runs and the MCP relay alike:

* the owner's ``~/Library/Keychains`` folder and the security daemons are unreachable (no read, no
  write, no ``mach-lookup``), so no process in the tree can read any Keychain item;
* the owner's other credential stores (SSH, GnuPG, cloud CLIs, ``.git-credentials``, ``.netrc``, the
  Codex and Claude sign-ins, the owner's own ``~/.gemini``) and every Hermes home (``.env``,
  ``auth.json``, the board) are unreadable;
* writes land only in the checkout, the private home and the attempt's scratch folder (its
  ``TMPDIR``); the Git metadata, the
  snapshot and the web cache stay read-only even when they sit inside an allowed folder.

**Why the sign-in is a file in the private home.** ``agy`` keeps its Google sign-in in the login
Keychain (item ``gemini``/``antigravity``), which it reads through ``/usr/bin/security``. An empty
private home hides that sign-in (``security`` searches ``$HOME/Library/Keychains``). The catalog
plugin's workaround links the owner's whole Keychains folder into the private home, and then any
process ``agy`` starts can run ``security find-generic-password … -w`` against every item that trusts
``/usr/bin/security``. Seatbelt cannot tell ``agy`` from the tools it runs (they share its process or
inherit its profile, and macOS refuses a nested ``sandbox-exec``, so ``agy --sandbox`` cannot run
inside the seal either). So the seal closes the Keychain to the whole tree, and the private home is
signed in once, under the same seal, with ``agy acp --login`` (:func:`login_command`): with the Keychain
unreachable ``agy`` keeps that sign-in in its own file storage inside the private home.

**The trade-off.** The private home's sign-in is reachable to ``agy`` and therefore, at the OS level,
to the tools it runs. It is kept from them only by ``agy``'s own permission rules
(:func:`write_settings`) and by Hermes refusing permission requests that name it
(:mod:`agent.transports.antigravity_acp_run_worker`). That exposes one Antigravity sign-in, held in a
home that holds nothing else, instead of the owner's Keychain.
"""

from __future__ import annotations

import json
import os
import pwd
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Iterable, Optional

SANDBOX_EXEC = "/usr/bin/sandbox-exec"

# Credential stores under the owner's home: folders (subpath) and files (literal).
OWNER_STORE_DIRS = (
    "Library/Keychains", ".ssh", ".gnupg", ".aws", ".azure", ".config/gcloud", ".config/gh", ".config/op",
    ".op", ".1password", ".kube", ".docker", ".password-store", ".local/share/keyrings", ".codex", ".claude",
    ".gemini", ".hermes", ".cargo/credentials.d",
)
OWNER_STORE_FILES = (
    ".git-credentials", ".netrc", ".npmrc", ".pypirc", ".vault-token", ".claude.json",
    ".gem/credentials", ".cargo/credentials", ".cargo/credentials.toml",
)
# Mach services that hand out Keychain items and credentials.
SECURITY_SERVICES = (
    "com.apple.SecurityServer", "com.apple.securityd.xpc", "com.apple.security.agent",
    "com.apple.security.authhost",
)
SETTINGS_REL = ".gemini/antigravity-cli/settings.json"
MCP_CONFIG_REL = ".gemini/config/mcp_config.json"
# agy's own policy files inside the private home: Hermes writes them, and the seal keeps them
# read-only to the tree, so a tool cannot loosen agy's permissions or add MCP servers mid-session.
POLICY_RELS = (SETTINGS_REL, MCP_CONFIG_REL, ".gemini/config/projects")


class SealUnavailable(RuntimeError):
    pass


def owner_home() -> Path:
    """The owner's real home (from the account database: ``$HOME`` may already be redirected)."""
    return Path(pwd.getpwuid(os.getuid()).pw_dir).resolve()


def default_private_home(hermes_home: os.PathLike | str) -> Path:
    """The route's persistent private agy home: signed in once, reused by every attempt."""
    return Path(hermes_home) / "external-agents" / "antigravity-acp" / "home"


def available() -> Optional[str]:
    """``None`` when the seal can run here, else why not."""
    if sys.platform != "darwin":
        return "the agy acp seal is implemented for macOS only (sandbox-exec)"
    if not os.access(SANDBOX_EXEC, os.X_OK):
        return f"{SANDBOX_EXEC} is missing"
    return None


def _real(path: os.PathLike | str) -> str:
    return os.path.realpath(os.fspath(path))


def _ere(text: str) -> str:
    """*text* as a literal in a POSIX extended regex."""
    return "".join("\\" + c if c in ".^$*+?()[]{}|\\" else c for c in text)


def _secret_rx(home: str) -> str:
    """A Hermes home's secret files (``.env``, ``auth.json``), at any depth (profiles included)."""
    return "^" + _ere(home) + r"/(.*/)?(\.env|auth\.json)$"


def _q(path: str) -> str:
    return json.dumps(path)  # an SBPL string literal (same escaping as JSON for paths)


@dataclass(frozen=True)
class Seal:
    """Paths the seal is built from (all made absolute and resolved)."""

    private_home: str
    checkout: Optional[str] = None
    scratch: Optional[str] = None         # the attempt's TMPDIR
    read_only: tuple[str, ...] = ()       # readable, never writable (Git metadata, snapshot, web cache)
    hermes_homes: tuple[str, ...] = ()    # every Hermes home in play: unreadable (board, .env, auth)
    # Code the tree may run (Hermes's install and its interpreter), readable even inside a Hermes
    # home; its ``.env`` / ``auth.json`` stay closed.
    code: tuple[str, ...] = field(default_factory=lambda: (str(Path(__file__).resolve().parents[2]),
                                                           sys.prefix, sys.base_prefix))
    owner: str = field(default_factory=lambda: str(owner_home()))

    def stores(self) -> list[tuple[str, str]]:
        """``(kind, path)`` for every credential store the seal closes."""
        out = [("subpath", _real(Path(self.owner) / rel)) for rel in OWNER_STORE_DIRS]
        out += [("literal", _real(Path(self.owner) / rel)) for rel in OWNER_STORE_FILES]
        out += [("subpath", _real(h)) for h in self.hermes_homes]
        return out


def seal_profile(seal: Seal) -> str:
    """The Seatbelt profile (last matching rule wins)."""
    read_only = [_real(p) for p in seal.read_only]
    writable = [_real(p) for p in (seal.private_home, seal.checkout, seal.scratch) if p]
    lines = ["(version 1)", "(allow default)",
             ";; writes: nowhere but the checkout, the private home and the attempt's scratch folder",
             '(deny file-write* (subpath "/"))',
             '(allow file-write* (subpath "/dev"))',
             ";; credential stores and Hermes homes: no read, no write"]
    stores = " ".join(f"({kind} {_q(path)})" for kind, path in seal.stores())
    lines.append(f"(deny file-read* file-write* {stores})")
    reopen = " ".join(f"(subpath {_q(p)})" for p in [_real(c) for c in seal.code] + writable + read_only)
    lines += [";; what the attempt needs, even inside a closed folder",
              f"(allow file-read* {reopen})",
              "(allow file-write* " + " ".join(f"(subpath {_q(p)})" for p in writable) + ")"]
    if read_only:
        lines.append("(deny file-write* " + " ".join(f"(subpath {_q(p)})" for p in read_only) + ")")
    homes = sorted({_real(h) for h in seal.hermes_homes} | {_real(Path(seal.owner) / ".hermes")})
    secrets = " ".join(f"(regex {_q(_secret_rx(h))})" for h in homes)
    lines.append(f"(deny file-read* file-write* {secrets})")
    keychains = _real(Path(seal.owner) / "Library/Keychains")
    services = " ".join(f"(global-name {_q(s)})" for s in SECURITY_SERVICES)
    lines += [";; the Keychain, last so nothing reopens it",
              f"(deny file-read* file-write* (subpath {_q(keychains)}) (subpath \"/Library/Keychains\"))",
              f"(deny mach-lookup {services})"]
    return "\n".join(lines) + "\n"


def write_profile(seal: Seal, path: os.PathLike | str) -> Path:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(seal_profile(seal), encoding="utf-8")
    return path


def sealed_argv(argv: Iterable[str], profile: os.PathLike | str) -> list[str]:
    why = available()
    if why:
        raise SealUnavailable(why)
    return [SANDBOX_EXEC, "-f", os.fspath(profile), *argv]


def ensure_private_home(home: os.PathLike | str) -> Path:
    home = Path(home)
    home.mkdir(parents=True, exist_ok=True)
    os.chmod(home, 0o700)
    return home


def deny_rules(paths: Iterable[str]) -> list[str]:
    """agy permission rules refusing its file tools every path below *paths*."""
    rules = []
    for path in paths:
        for tool in ("read_file", "write_file"):
            rules += [f"{tool}({path})", f"{tool}({path}/**)"]
    return rules


def write_settings(home: os.PathLike | str, *, protect: Iterable[str]) -> Path:
    """The private home's agy settings: Default mode (ask before edits and commands), strict tool
    permission, deny rules for *protect*, and no MCP servers of its own (the one Hermes server
    comes through ``session/new``). Rewritten on every start; the seal keeps it read-only to the tree
    (:data:`POLICY_RELS`)."""
    home = Path(home)
    settings = home / SETTINGS_REL
    settings.parent.mkdir(parents=True, exist_ok=True)
    try:
        current = json.loads(settings.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        current = {}
    current = current if isinstance(current, dict) else {}
    current.update({"agentMode": "", "toolPermission": "strict",
                    "permissions": {"deny": deny_rules(protect), "ask": [], "allow": []}})
    settings.write_text(json.dumps(current, indent=2, sort_keys=True), encoding="utf-8")
    mcp = home / MCP_CONFIG_REL
    mcp.parent.mkdir(parents=True, exist_ok=True)
    mcp.write_text(json.dumps({"mcpServers": {}}), encoding="utf-8")
    (home / ".gemini/config/projects").mkdir(parents=True, exist_ok=True)
    return settings


def login_command(private_home: os.PathLike | str, executable: str,
                  hermes_homes: Iterable[str] = ()) -> str:
    """The one-time sign-in of the private home, for the owner to run in a terminal: ``agy acp
    --login`` under a seal that closes the Keychain, so agy keeps the sign-in in its own file storage
    inside the private home. Writes the seal profile next to the home."""
    import shlex
    home = ensure_private_home(private_home)
    scratch = home / "tmp"
    scratch.mkdir(exist_ok=True)
    profile = write_profile(Seal(private_home=str(home), scratch=str(scratch), hermes_homes=tuple(hermes_homes)),
                            home.parent / "login.sb")
    words = [f"HOME={home}", f"TMPDIR={scratch}", SANDBOX_EXEC, "-f", str(profile), executable, "acp", "--login"]
    return " ".join(shlex.quote(w) if not w.startswith(("HOME=", "TMPDIR=")) else
                    w.split("=", 1)[0] + "=" + shlex.quote(w.split("=", 1)[1]) for w in words)


__all__ = ["MCP_CONFIG_REL", "OWNER_STORE_DIRS", "OWNER_STORE_FILES", "POLICY_RELS", "SANDBOX_EXEC",
           "SECURITY_SERVICES", "SETTINGS_REL", "Seal", "SealUnavailable", "available", "default_private_home", "deny_rules",
           "ensure_private_home", "login_command", "owner_home", "seal_profile", "sealed_argv", "write_profile",
           "write_settings"]
