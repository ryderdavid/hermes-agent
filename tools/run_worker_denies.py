"""Fixed hard denies for epic-run workers (beads-epic-runner Durability Decision 5).

These apply to every run card's worker whatever its approval settings (yolo, ``approvals.mode:
off``, an allowlist entry, ``force``): pushing anywhere, force operations, ``reset --hard``,
``clean -f``, deleting branches, deploying or publishing, reading credential stores, and the goal's
never list (``epic_runs.terms["never"]``, passed to the worker in :data:`NEVER_ENV`).

:func:`command_deny` reads a shell command the way a shell splits it (``;``, ``&&``, ``|``,
newlines, command substitution, ``sh -c`` / ``eval`` bodies, ``sudo`` / ``env`` / ``timeout``
wrappers) and names the first rule a simple command breaks. :func:`credential_path_deny` is the
file-tool counterpart. Both are pure: callers decide whether the process is a run worker.

The container (no credential mounts, read-only Git metadata) is the other half of the boundary;
these rules are what Hermes refuses before anything reaches it.
"""

from __future__ import annotations

import json
import os
import re
import shlex
from pathlib import Path
from typing import Iterable, Optional

NEVER_ENV = "HERMES_EPIC_RUN_NEVER"

_SHELLS = {"sh", "bash", "zsh", "dash", "ksh", "fish", "ash"}
_INTERPRETERS = _SHELLS | {"python", "python3", "node", "ruby", "perl", "deno", "bun"}
# Wrappers whose own options come before the real command.
_WRAPPERS = {"sudo", "doas", "env", "nohup", "time", "nice", "ionice", "timeout", "command",
             "exec", "builtin", "xargs", "stdbuf", "chronic", "unbuffer", "caffeinate"}
_WRAPPER_OPTS_WITH_VALUE = {"-u", "-g", "-n", "-C", "-k", "-s", "-c", "-p", "-U", "-o", "-i", "-e", "-I"}
_ASSIGNMENT = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")

_GIT_OPTS_WITH_VALUE = {"-C", "-c", "--git-dir", "--work-tree", "--namespace", "--exec-path",
                        "--super-prefix", "--config-env"}
# Subcommands where a short ``-f`` means force.
_GIT_SHORT_FORCE = {"push", "branch", "checkout", "switch", "tag", "clean", "worktree", "fetch",
                    "pull", "submodule"}

# tool -> first-argument subcommands that deploy or publish (``None`` = any use).
_PUBLISH: dict[str, Optional[frozenset[str]]] = {
    **{t: frozenset({"publish", "deploy"}) for t in ("npm", "pnpm", "yarn")},
    "bun": frozenset({"publish"}), "cargo": frozenset({"publish"}), "poetry": frozenset({"publish"}),
    "uv": frozenset({"publish"}), "flit": frozenset({"publish"}), "hatch": frozenset({"publish"}),
    "twine": frozenset({"upload"}), "gem": frozenset({"push"}),
    **{t: frozenset({"push"}) for t in ("docker", "podman", "buildah")},
    "kubectl": frozenset({"apply", "create", "delete", "replace", "patch", "rollout", "scale", "set",
                          "edit", "annotate", "label"}),
    "helm": frozenset({"install", "upgrade", "uninstall", "delete", "rollback"}),
    **{t: frozenset({"apply", "destroy", "import"}) for t in ("terraform", "tofu")},
    "pulumi": frozenset({"up", "update", "destroy"}),
    **{t: frozenset({"deploy"}) for t in ("fly", "flyctl", "vercel", "netlify", "firebase", "serverless",
                                          "sls", "kamal", "eb")},
    "wrangler": frozenset({"deploy", "publish"}), "railway": frozenset({"up", "deploy"}),
    "ansible-playbook": None,
}
_CLOUD_CLIS = {"gcloud", "aws", "az"}  # any ``deploy`` argument
_SCRIPT_RUNNERS = {"npm", "pnpm", "yarn", "bun"}  # ``<tool> run deploy...``
_TASK_RUNNERS = {"make", "gmake", "just", "task", "rake", "invoke", "mage"}  # ``make deploy...``
_GH_WRITES = {"pr": {"create", "merge"}, "release": {"create", "upload", "edit", "delete"},
              "workflow": {"run"}, "repo": {"create", "delete", "fork", "edit", "sync", "rename", "archive"}}
_DEPLOY_NAME = re.compile(r"^(deploy|publish)([._-].*)?$", re.IGNORECASE)

# Credential stores, relative to the home directory. A path under one is never read or written.
_HOME_STORES = (
    ".ssh", ".gnupg", ".aws", ".azure", ".config/gcloud", ".config/gh", ".config/op", ".op",
    ".1password", ".netrc", ".git-credentials", ".docker/config.json", ".kube", ".npmrc", ".pypirc",
    ".gem/credentials", ".cargo/credentials", ".cargo/credentials.toml", ".password-store",
    ".vault-token", ".local/share/keyrings", "library/keychains", ".codex/auth.json",
    ".claude/.credentials.json",
)
_HERMES_SECRET_NAMES = {".env", "auth.json"}  # anywhere under ~/.hermes (profiles included)
# Directory names that hold credentials wherever they appear.
_ANYWHERE_STORES = {".ssh", ".gnupg", ".password-store", ".git-credentials", "keychains", "keyrings"}

# Commands that read a credential store: tool -> subcommands (``None`` = any use).
_CREDENTIAL_TOOLS: dict[str, Optional[frozenset[str]]] = {
    "op": None, "pass": None, "gopass": None, "kwallet-query": None, "keyctl": None,
    "security": frozenset({"find-generic-password", "find-internet-password", "dump-keychain", "export",
                           "find-key", "unlock-keychain"}),
    "secret-tool": frozenset({"lookup", "search"}), "bw": frozenset({"get", "export", "unlock"}),
    "keyring": frozenset({"get"}),
}


# --------------------------------------------------------------------------
# Splitting a shell command into simple commands
# --------------------------------------------------------------------------

def _tokens(command: str) -> list[str]:
    # Newlines and backticks end a command; a quoted one turning into ``;`` only makes a deny
    # more likely, never less.
    text = command.replace("\r", "\n").replace("\n", " ; ").replace("`", " ; ")
    lexer = shlex.shlex(text, posix=True, punctuation_chars=";&|()<>")
    lexer.whitespace_split = True
    lexer.commenters = ""
    try:
        return list(lexer)
    except ValueError:  # unbalanced quotes: split crudely rather than skip the check
        return re.findall(r"[;&|()]+|[^\s;&|()]+", text.replace("'", " ").replace('"', " "))


def _is_separator(token: str) -> bool:
    return bool(token) and all(c in ";&|()" for c in token)


def _strip_wrappers(argv: list[str]) -> list[str]:
    argv = list(argv)
    while argv:
        if _ASSIGNMENT.match(argv[0]):
            argv.pop(0)
            continue
        name = os.path.basename(argv[0])
        if name not in _WRAPPERS:
            break
        argv.pop(0)
        while argv and (argv[0].startswith("-") or _ASSIGNMENT.match(argv[0])):
            opt = argv.pop(0)
            if opt in _WRAPPER_OPTS_WITH_VALUE and argv:
                argv.pop(0)
        if name == "timeout" and argv and re.match(r"^\d+(\.\d+)?[smhd]?$", argv[0]):
            argv.pop(0)
    return argv


def _simple_commands(command: str, depth: int = 0) -> Iterable[list[str]]:
    """Each simple command's argv (wrappers stripped), including ``sh -c`` / ``eval`` bodies."""
    current: list[str] = []
    for token in _tokens(command) + [";"]:
        if not _is_separator(token):
            current.append(token)
            continue
        argv, current = _strip_wrappers(current), []
        if not argv:
            continue
        yield argv
        if depth >= 4:
            continue
        name = os.path.basename(argv[0])
        if name == "eval":
            yield from _simple_commands(" ".join(argv[1:]), depth + 1)
        elif name in _SHELLS:
            for i, arg in enumerate(argv[1:-1], start=1):
                if re.match(r"^-[A-Za-z]*c[A-Za-z]*$", arg):
                    yield from _simple_commands(argv[i + 1], depth + 1)
                    break


def _short_flags(args: list[str]) -> set[str]:
    """Letters of single-dash option clusters (``-fdx`` -> f, d, x) before any ``--``."""
    letters: set[str] = set()
    for arg in args:
        if arg == "--":
            break
        if re.match(r"^-[A-Za-z]+$", arg):
            letters.update(arg[1:])
    return letters


def _positionals(args: list[str]) -> list[str]:
    return [a for a in args if not a.startswith("-")]


# --------------------------------------------------------------------------
# Rules
# --------------------------------------------------------------------------

def _git_rule(args: list[str]) -> Optional[str]:
    i = 0
    while i < len(args):
        arg = args[i]
        if arg in _GIT_OPTS_WITH_VALUE:
            i += 2
            continue
        if arg.startswith("-"):
            i += 1
            continue
        break
    if i >= len(args):
        return None
    sub, rest = args[i], args[i + 1:]
    flags = _short_flags(rest)
    if sub == "push":
        return "pushing (git push)"
    if sub.startswith("credential"):
        return "reading a credential store (git credential)"
    if sub == "reset" and "--hard" in rest:
        return "git reset --hard"
    if sub == "clean" and ("f" in flags or any(a.startswith("--force") for a in rest)):
        return "git clean -f"
    if sub == "branch" and ({"d", "D"} & flags or "--delete" in rest):
        return "deleting a branch (git branch -d)"
    if sub == "update-ref" and ("-d" in rest or "--delete" in rest):
        return "deleting a ref (git update-ref -d)"
    if any(a.startswith("--force") for a in rest) or (sub in _GIT_SHORT_FORCE and "f" in flags):
        return f"a force operation (git {sub} --force)"
    if (sub == "branch" and {"M", "C"} & flags) or (sub == "checkout" and "B" in flags) \
            or (sub == "switch" and ("C" in flags or "--discard-changes" in rest)):
        return f"a force operation (git {sub})"
    return None


def _publish_rule(name: str, args: list[str]) -> Optional[str]:
    pos = _positionals(args)
    first = pos[0] if pos else ""
    if name in _PUBLISH:
        subs = _PUBLISH[name]
        if subs is None or first in subs:
            return f"deploying or publishing ({name} {first})".replace(" )", ")")
    if name in _SCRIPT_RUNNERS and first in ("run", "run-script") and len(pos) > 1 \
            and _DEPLOY_NAME.match(pos[1].split(":")[0]):
        return f"deploying or publishing ({name} run {pos[1]})"
    if name in _TASK_RUNNERS and any(_DEPLOY_NAME.match(p.split(":")[0]) for p in pos):
        return f"deploying or publishing ({name} deploy target)"
    if name in _CLOUD_CLIS and "deploy" in pos:
        return f"deploying ({name} ... deploy)"
    if name == "vercel" and "--prod" in args:
        return "deploying (vercel --prod)"
    if name == "gh" and len(pos) >= 2 and pos[1] in _GH_WRITES.get(pos[0], ()):
        return f"publishing (gh {pos[0]} {pos[1]})"
    if _DEPLOY_NAME.match(name):
        return f"running a deploy script ({name})"
    if name in _INTERPRETERS and pos and _DEPLOY_NAME.match(os.path.basename(pos[0])):
        return f"running a deploy script ({pos[0]})"
    return None


def _credential_command_rule(name: str, args: list[str]) -> Optional[str]:
    pos = _positionals(args)
    if name in _CREDENTIAL_TOOLS:
        subs = _CREDENTIAL_TOOLS[name]
        if subs is None or (pos and pos[0] in subs):
            return f"reading a credential store ({name})"
    if name.startswith(("docker-credential-", "git-credential-")):
        return f"reading a credential store ({name})"
    if name == "gh" and pos[:2] == ["auth", "token"]:
        return "reading a credential store (gh auth token)"
    if name == "gh" and pos[:2] == ["auth", "status"] and ({"-t", "--show-token"} & set(args)):
        return "reading a credential store (gh auth status --show-token)"
    if name == "gcloud" and any(p in ("print-access-token", "print-identity-token") for p in pos):
        return "reading a credential store (gcloud auth print-access-token)"
    if name == "aws" and (pos[:2] in (["configure", "get"], ["configure", "export-credentials"])
                          or pos[:2] == ["ecr", "get-login-password"]):
        return "reading a credential store (aws credentials)"
    if name == "az" and pos[:2] == ["account", "get-access-token"]:
        return "reading a credential store (az account get-access-token)"
    for arg in args:
        for part in re.split(r"[=,:]", arg) if "=" in arg else [arg]:
            if credential_path_deny(part):
                return f"reading a credential store ({part})"
    return None


def _never_rule(argv: list[str], never: Iterable[str]) -> Optional[str]:
    words = [os.path.basename(argv[0]), *argv[1:]]
    for entry in never:
        try:
            pattern = shlex.split(entry)
        except ValueError:
            pattern = entry.split()
        if not pattern:
            continue
        pattern[0] = os.path.basename(pattern[0])
        n = len(pattern)
        if any(words[i:i + n] == pattern for i in range(len(words) - n + 1)):
            return f"on the goal's never list ({entry})"
    return None


# --------------------------------------------------------------------------
# Public API
# --------------------------------------------------------------------------

def never_list() -> tuple[str, ...]:
    """The goal's never list for this worker (JSON list in :data:`NEVER_ENV`)."""
    raw = os.environ.get(NEVER_ENV)
    if not raw:
        return ()
    try:
        data = json.loads(raw)
    except ValueError:
        return ()
    return tuple(str(x) for x in data if isinstance(x, str) and x.strip()) if isinstance(data, list) else ()


def command_deny(command: str, *, never: Optional[Iterable[str]] = None) -> Optional[str]:
    """What fixed deny *command* breaks, or ``None``."""
    if not isinstance(command, str) or not command.strip():
        return None
    never = tuple(never_list() if never is None else never)
    for argv in _simple_commands(command):
        name, args = os.path.basename(argv[0]), argv[1:]
        reason = ((_git_rule(args) if name == "git" else None)
                  or _publish_rule(name, args)
                  or _credential_command_rule(name, args)
                  or _never_rule(argv, never))
        if reason:
            return reason
    return None


def _home() -> Path:
    try:
        return Path.home()
    except RuntimeError:  # pragma: no cover - no home directory at all
        return Path("/nonexistent-home")


def credential_path_deny(path: object) -> Optional[str]:
    """``"reading a credential store (<path>)"`` when *path* is in one, else ``None``.

    ``~``, ``$HOME`` and ``${HOME}`` are expanded; absolute paths are compared against the home
    directory's credential stores, and any path through ``.ssh``, ``.gnupg`` and the like counts
    wherever it is."""
    if not isinstance(path, str) or not path.strip():
        return None
    raw = path.strip().strip("'\"")
    home = _home()
    for prefix in ("${HOME}", "$HOME"):
        if raw == prefix or raw.startswith(prefix + "/"):
            raw = str(home) + raw[len(prefix):]
    expanded = os.path.expanduser(raw)
    parts = [p.lower() for p in Path(expanded).parts]
    if _ANYWHERE_STORES & set(parts):
        return f"reading a credential store ({path})"
    if not os.path.isabs(expanded):
        return None
    candidates = {Path(os.path.normpath(expanded))}
    try:
        candidates.add(Path(expanded).resolve())
    except (OSError, RuntimeError):
        pass
    homes = {home}
    try:
        homes.add(home.resolve())
    except (OSError, RuntimeError):
        pass
    for candidate in candidates:
        for base in homes:
            try:
                rel = candidate.relative_to(base).as_posix().lower()
            except ValueError:
                continue
            if any(rel == s or rel.startswith(s + "/") for s in _HOME_STORES):
                return f"reading a credential store ({path})"
            if rel.startswith(".hermes/") and rel.rsplit("/", 1)[-1] in _HERMES_SECRET_NAMES:
                return f"reading a credential store ({path})"
    return None
