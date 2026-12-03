"""Beads health check for one repository (hermes-agent-y2n, task 2.3).

Design Decision 3 of ``beads-epic-runner``: Beads is healthy before work is
admitted. :func:`check_beads_health` reads, for one repository:

1. **The board.** ``bd context --json`` names the board the repository
   resolves to (a linked worktree resolves to its main checkout's board; a
   ``.beads/redirect`` is followed). It must be the intended board, and the
   epic must still resolve there.
2. **Effective settings.** ``bd config show --json`` merges the three places
   settings live (git config ``beads.role``, ``.beads/config.yaml`` and the
   database config); ``repos.additional`` is read from ``config.yaml``
   because ``bd config show`` does not print lists. There must be no
   contributor routing and no extra repositories.
3. **The sync remote.** Any Beads sync remote is the owner's fork, never an
   upstream remote.
4. **A real write.** A dedicated probe issue is created (or reused), updated
   and read back. A create alone proves nothing: under contributor routing
   creates succeed while updates fail with "store is read-only".

On failure the result lists the problems in plain words and, only when the
epic still resolves in the intended board, safe one-step fixes. A fix is a
description plus steps; :func:`apply_fix` runs it, and only after the owner
says yes. No fix moves, deletes or rehydrates Beads data.

bd 1.2.2 note: ``bd init`` on a fork stores ``routing.mode``,
``routing.contributor`` and ``sync.remote`` in the database, but treats them
as config.yaml keys, so ``bd config unset`` cannot remove the database rows
in embedded mode. bd reads config.yaml before the database for these keys,
so the fix sets them in config.yaml, which overrides the database rows, and
the check reads the same precedence. ``bd repo remove`` is never used: it
also deletes hydrated issues.
"""

from __future__ import annotations

import json
import os
import secrets
import shutil
import subprocess
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Callable, Optional

PROBE_LABEL = "hermes-health-probe"
PROBE_TITLE = "Hermes Beads health probe"
PROBE_DESCRIPTION = (
    "Written by Hermes to check that Beads writes work before an epic run "
    "admits work. Safe to leave closed; Hermes reuses it."
)
DEFAULT_TIMEOUT = 60.0

# config show sources that are not a stored layer of their own.
_DEFAULT_SOURCES = frozenset({"default"})
_DATABASE_SOURCES = frozenset({"database"})
_ROUTING_MODES_THAT_ROUTE = frozenset({"auto", "contributor"})


@dataclass(frozen=True)
class Problem:
    code: str
    message: str


@dataclass(frozen=True)
class Fix:
    """A safe one-step fix, offered to the owner. ``steps`` are run in order
    by :func:`apply_fix`: ``{"argv": [...], "cwd": ...}`` runs a command,
    ``{"write_file": path, "content": ...}`` writes a small file."""

    id: str
    title: str
    detail: str
    clears: tuple[str, ...]
    steps: tuple[dict, ...]


@dataclass
class BeadsHealth:
    repo: str
    healthy: bool = False
    epic_id: Optional[str] = None
    board: Optional[str] = None
    intended_board: Optional[str] = None
    epic_resolves: bool = False
    context: dict = field(default_factory=dict)
    settings: dict = field(default_factory=dict)
    probe: dict = field(default_factory=dict)
    problems: list[Problem] = field(default_factory=list)
    fixes: list[Fix] = field(default_factory=list)

    @property
    def summary(self) -> str:
        """Plain words for chat status and gateway health."""
        if self.healthy:
            return f"Beads is healthy for {self.repo}: board {self.board}, and a test write worked."
        text = f"Beads is not healthy for {self.repo}, so no run work is admitted. "
        text += " ".join(p.message for p in self.problems)
        if self.fixes:
            text += " Hermes can fix this in one step if you agree: "
            text += "; ".join(f.title for f in self.fixes) + "."
        elif self.problems:
            text += " There is no safe automatic fix; this needs you."
        return text

    def to_dict(self) -> dict:
        data = asdict(self)
        data["problems"] = [asdict(p) for p in self.problems]
        data["fixes"] = [
            {**asdict(f), "clears": list(f.clears), "steps": [dict(s) for s in f.steps]}
            for f in self.fixes
        ]
        data["summary"] = self.summary
        return data


Runner = Callable[..., subprocess.CompletedProcess]


class _Bd:
    """Runs ``bd`` and ``git`` in one repository with a fixed environment."""

    def __init__(self, repo: str, *, bd: str, env: Optional[dict], timeout: float, runner: Runner):
        self.repo = repo
        self.bd = bd
        self.env = None if env is None else {**os.environ, **env}
        self.timeout = timeout
        self.runner = runner

    def run(self, argv: list[str], *, extra_env: Optional[dict] = None) -> subprocess.CompletedProcess:
        env = self.env
        if extra_env:
            env = {**(env if env is not None else os.environ), **extra_env}
        try:
            return self.runner(
                argv, cwd=self.repo, env=env, capture_output=True, text=True,
                timeout=self.timeout, stdin=subprocess.DEVNULL,
            )
        except subprocess.TimeoutExpired:
            return subprocess.CompletedProcess(argv, 124, "", f"timed out after {self.timeout:.0f}s")
        except OSError as exc:
            return subprocess.CompletedProcess(argv, 127, "", str(exc))

    def bd_run(self, *args: str, extra_env: Optional[dict] = None) -> subprocess.CompletedProcess:
        return self.run([self.bd, *args], extra_env=extra_env)

    def bd_json(self, *args: str, extra_env: Optional[dict] = None) -> tuple[Any, str]:
        """(parsed JSON or None, error text)."""
        proc = self.bd_run(*args, "--json", extra_env=extra_env)
        try:
            data = json.loads(proc.stdout) if proc.stdout.strip() else None
        except ValueError:
            data = None
        if proc.returncode != 0 or data is None:
            return data, _error_text(proc)
        if isinstance(data, dict) and data.get("error"):
            return data, str(data["error"])
        return data, ""

    def git(self, *args: str) -> subprocess.CompletedProcess:
        return self.run(["git", "-C", self.repo, *args])


def _error_text(proc: subprocess.CompletedProcess) -> str:
    text = (proc.stderr or "").strip() or (proc.stdout or "").strip()
    for line in text.splitlines():
        line = line.strip()
        if line.lower().startswith("error"):
            return line
    return text.splitlines()[-1].strip() if text else f"exit status {proc.returncode}"


def _same_path(a: Optional[str], b: Optional[str]) -> bool:
    if not a or not b:
        return False
    return os.path.realpath(os.path.expanduser(a)) == os.path.realpath(os.path.expanduser(b))


def _norm_remote(value: Optional[str]) -> str:
    v = (value or "").strip()
    v = v.removeprefix("git+").rstrip("/").removesuffix(".git")
    if v.startswith("/") or v.startswith("~"):
        v = os.path.realpath(os.path.expanduser(v))
    return v


def _git_remotes(bd: _Bd) -> dict[str, str]:
    proc = bd.git("remote", "-v")
    remotes: dict[str, str] = {}
    for line in (proc.stdout or "").splitlines():
        parts = line.split()
        if len(parts) >= 2 and (len(parts) < 3 or parts[2] == "(fetch)"):
            remotes.setdefault(parts[0], parts[1])
    return remotes


def _effective(entries: list[dict], key: str) -> tuple[str, Optional[str]]:
    """bd's own precedence for config.yaml keys: a stored non-database layer
    (git, config.yaml, env, user config) first, then the database, then the
    default. Returns (value, source)."""
    rows = [e for e in entries if e.get("key") == key and str(e.get("value") or "").strip()]
    for group in (
        [e for e in rows if e.get("source") not in _DEFAULT_SOURCES | _DATABASE_SOURCES],
        [e for e in rows if e.get("source") in _DATABASE_SOURCES],
        [e for e in rows if e.get("source") in _DEFAULT_SOURCES],
    ):
        if group:
            return str(group[0]["value"]).strip(), group[0].get("source")
    return "", None


def _yaml_repos_additional(beads_dir: Optional[str]) -> list[str]:
    if not beads_dir:
        return []
    path = Path(beads_dir) / "config.yaml"
    try:
        import yaml
        data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    except Exception:
        return []
    repos = data.get("repos") if isinstance(data, dict) else None
    extra = repos.get("additional") if isinstance(repos, dict) else None
    if isinstance(extra, str):
        extra = [extra]
    if not isinstance(extra, list):
        return []
    return [str(x).strip() for x in extra if str(x or "").strip()]


def _classify_remote(value: str, remotes: dict[str, str], fork_url: Optional[str]) -> str:
    """``fork``, ``upstream`` or ``other`` for one sync remote value."""
    url = remotes.get(value, value)
    target = _norm_remote(url)
    fork = _norm_remote(fork_url or remotes.get("origin"))
    if fork and target == fork:
        return "fork"
    if value == "upstream" or any(
        target == _norm_remote(u) for name, u in remotes.items()
        if _norm_remote(u) != fork and name != "origin"
    ):
        return "upstream"
    return "other"


def _read_settings(bd: _Bd, beads_dir: Optional[str], context: dict,
                   fork_url: Optional[str]) -> tuple[dict, list[Problem]]:
    problems: list[Problem] = []
    entries, err = bd.bd_json("config", "show")
    if not isinstance(entries, list):
        problems.append(Problem("settings_unreadable", f"Hermes could not read the Beads settings ({err})."))
        entries = []
    remotes = _git_remotes(bd)
    role = str(context.get("role") or "").strip() or _effective(entries, "beads.role")[0]
    routing_mode, mode_source = _effective(entries, "routing.mode")
    routing_contributor, _ = _effective(entries, "routing.contributor")
    extra = _yaml_repos_additional(beads_dir)
    yaml_extra, _ = _effective(entries, "repos.additional")
    if not extra and yaml_extra:
        extra = [x.strip() for x in yaml_extra.split(",") if x.strip()]

    sync_rows = []
    for key in ("sync.remote", "sync.git-remote"):
        for e in entries:
            value = str(e.get("value") or "").strip()
            if e.get("key") == key and value and e.get("source") not in _DEFAULT_SOURCES:
                sync_rows.append({
                    "key": key, "value": value, "source": e.get("source"),
                    "verdict": _classify_remote(value, remotes, fork_url),
                })
    sync_value, sync_source = _effective(entries, "sync.remote")
    if not sync_value:
        sync_value, sync_source = _effective(entries, "sync.git-remote")
    sync_verdict = _classify_remote(sync_value, remotes, fork_url) if sync_value else None
    redirected = bool(context.get("is_redirected"))

    settings = {
        "role": role or None,
        "routing_mode": routing_mode or None,
        "routing_mode_source": mode_source,
        "routing_contributor": routing_contributor or None,
        "repos_additional": extra,
        "sync_remote": sync_value or None,
        "sync_remote_source": sync_source,
        "sync_remote_verdict": sync_verdict,
        "sync_remote_rows": sync_rows,
        "fork_url": fork_url or remotes.get("origin"),
        "git_remotes": remotes,
        "no_git_ops": _effective(entries, "no-git-ops")[0] or None,
    }
    routed_by_role = role != "maintainer" and not redirected
    routed_by_mode = (
        routing_mode in _ROUTING_MODES_THAT_ROUTE
        and routing_contributor not in ("", ".")
        and role != "maintainer"
    ) or routing_mode == "contributor"
    settings["contributor_routing"] = bool(routed_by_role or routed_by_mode)
    if settings["contributor_routing"]:
        where = routing_contributor or "a separate planning store"
        problems.append(Problem(
            "contributor_routing",
            f"Beads is set up for contributor routing (role {role or 'not set'}"
            f"{', routing.mode ' + routing_mode if routing_mode else ''}): new issues go to {where} "
            "and updates fail there, so the Beads store is read-only for this run.",
        ))
    if extra:
        problems.append(Problem(
            "extra_repositories",
            f"Beads also uses extra repositories ({', '.join(extra)}), so issues can be written "
            "outside this board.",
        ))
    if sync_verdict == "upstream":
        problems.append(Problem(
            "upstream_sync_remote",
            f"The Beads sync remote is {sync_value}, which is the upstream repository, not your fork.",
        ))
    elif sync_verdict == "other":
        problems.append(Problem(
            "sync_remote_not_fork",
            f"The Beads sync remote is {sync_value}, which is not your fork "
            f"({settings['fork_url'] or 'no fork remote found'}).",
        ))
    return settings, problems


def run_write_probe(repo: str, *, token: Optional[str] = None, bd: Optional[str] = None,
                    env: Optional[dict] = None, timeout: float = DEFAULT_TIMEOUT,
                    runner: Optional[Runner] = None) -> dict:
    """Create or reuse the probe issue, update it, read it back, and keep it
    closed. Returns ``{"ok": bool, "issue_id", "created", "step", "error"}``.

    Uses bd's default write path (no ``--repo``), the same one claims use.
    :func:`check_beads_health` skips it when settings already route writes
    to another store.
    """
    return _probe(_make_bd(repo, bd=bd, env=env, timeout=timeout, runner=runner), token=token)


def _probe(bd: _Bd, *, token: Optional[str] = None) -> dict:
    token = token or f"probe {secrets.token_hex(6)}"
    result: dict = {"ok": False, "issue_id": None, "created": False, "step": None, "error": None}

    found, _err = bd.bd_json("list", "--all", "--label", PROBE_LABEL, "--limit", "1")
    issue_id = found[0].get("id") if isinstance(found, list) and found else None
    if not issue_id:
        proc = bd.bd_run(
            "create", PROBE_TITLE, "--type", "chore", "--priority", "4",
            "--labels", PROBE_LABEL, "--description", PROBE_DESCRIPTION, "--silent",
        )
        issue_id = (proc.stdout or "").strip().splitlines()[-1].strip() if proc.stdout.strip() else ""
        if proc.returncode != 0 or not issue_id:
            result.update(step="create", error=_error_text(proc))
            return result
        result["created"] = True
    result["issue_id"] = issue_id

    proc = bd.bd_run("update", issue_id, "--notes", token)
    if proc.returncode != 0:
        result.update(step="update", error=_error_text(proc))
        return result
    shown, err = bd.bd_json("show", issue_id)
    notes = shown[0].get("notes") if isinstance(shown, list) and shown else None
    if notes != token:
        result.update(step="read back", error=err or f"read back {notes!r} instead of the value written")
        return result
    if result["created"]:
        proc = bd.bd_run("close", issue_id, "--reason", "Hermes health probe; kept closed")
        if proc.returncode != 0:
            result.update(step="close", error=_error_text(proc))
            return result
    result["ok"] = True
    return result


def _make_bd(repo: str, *, bd: Optional[str] = None, env: Optional[dict] = None,
             timeout: float = DEFAULT_TIMEOUT, runner: Optional[Runner] = None) -> _Bd:
    return _Bd(str(repo), bd=bd or shutil.which("bd") or "bd", env=env, timeout=timeout,
               runner=runner or subprocess.run)


def _routing_fix(bd: _Bd, health: BeadsHealth) -> Optional[Fix]:
    s = health.settings
    repo_root = health.context.get("repo_root") or health.repo
    steps: list[dict] = []
    clears: list[str] = []
    if s.get("role") != "maintainer" and not health.context.get("is_redirected"):
        steps.append({"argv": ["git", "-C", repo_root, "config", "beads.role", "maintainer"], "cwd": repo_root})
        clears.append("role")
    if s.get("routing_mode") in _ROUTING_MODES_THAT_ROUTE:
        steps.append({"argv": [bd.bd, "config", "set", "routing.mode", "maintainer"], "cwd": health.repo})
        clears.append("routing")
    if s.get("repos_additional"):
        steps.append({"argv": [bd.bd, "config", "set", "repos.additional", ""], "cwd": health.repo})
        clears.append("extra repositories")
    upstream_rows = [r for r in s.get("sync_remote_rows", []) if r["verdict"] != "fork"]
    if upstream_rows or s.get("sync_remote_verdict") in ("upstream", "other"):
        fork = s.get("fork_url")
        db_rows = [r for r in upstream_rows if r["source"] in _DATABASE_SOURCES]
        if fork:
            steps.append({"argv": [bd.bd, "config", "set", "sync.remote", fork], "cwd": health.repo})
        elif db_rows:
            return None  # nothing to override the database row with
        else:
            steps.append({"argv": [bd.bd, "config", "unset", "sync.remote"], "cwd": health.repo})
        clears.append("upstream sync remote")
    if not steps:
        return None
    routed = {"role", "routing", "extra repositories"} & set(clears)
    if routed:
        title = "clear contributor routing (" + ", ".join(clears) + ") together"
        detail = (
            "Sets beads.role to maintainer, sets routing.mode to maintainer and empties "
            "repos.additional in .beads/config.yaml, and points the sync remote at your fork, all "
            "in one step. bd's database copies of routing.mode and sync.remote stay but are "
            "overridden by config.yaml. No issues are moved: any created while routing was on "
            "stay where they are."
        )
        fix_id = "clear_contributor_routing"
    else:
        title = "remove the upstream sync remote"
        detail = "Points the Beads sync remote at your fork in .beads/config.yaml. No issues are moved."
        fix_id = "remove_upstream_sync_remote"
    return Fix(fix_id, title, detail, tuple(clears), tuple(steps))


def _redirect_fix(bd: _Bd, health: BeadsHealth, epic_id: Optional[str]) -> Optional[Fix]:
    """A redirect, only for a checkout with no board database of its own
    (a tracked ``.beads/config.yaml`` alone is fine) and an epic that
    resolves in the intended board."""
    intended = health.intended_board
    repo_root = health.context.get("repo_root") or health.repo
    local = Path(repo_root) / ".beads"
    if not intended or not epic_id or (local / "redirect").exists() or any(
        (local / name).exists() for name in ("embeddeddolt", "dolt", "beads.db")
    ):
        return None
    shown, err = bd.bd_json("show", epic_id, extra_env={"BEADS_DIR": intended})
    if err or not (isinstance(shown, list) and shown and shown[0].get("id") == epic_id):
        return None
    target = str(Path(repo_root) / ".beads" / "redirect")
    return Fix(
        "add_redirect", f"add a .beads/redirect to the board at {intended}",
        f"Writes {target} pointing at {intended}. No issues are moved.",
        ("board",), ({"write_file": target, "content": intended + "\n"},),
    )


def check_beads_health(
    repo: str,
    *,
    epic_id: Optional[str] = None,
    intended_board: Optional[str] = None,
    fork_url: Optional[str] = None,
    probe: bool = True,
    bd: Optional[str] = None,
    env: Optional[dict] = None,
    timeout: float = DEFAULT_TIMEOUT,
    runner: Optional[Runner] = None,
) -> BeadsHealth:
    """Check one repository's Beads setup. Never raises for a Beads problem;
    the result says what is wrong."""
    runner_bd = _make_bd(repo, bd=bd, env=env, timeout=timeout, runner=runner)
    health = BeadsHealth(repo=str(repo), epic_id=epic_id, intended_board=intended_board)

    context, err = runner_bd.bd_json("context")
    if err or not isinstance(context, dict) or not context.get("beads_dir"):
        health.problems.append(Problem("no_board", f"Beads could not find a board for {repo} ({err})."))
        fix = _redirect_fix(runner_bd, health, epic_id)
        health.fixes = [fix] if fix else []
        return health
    health.context = context
    health.board = context["beads_dir"]
    if intended_board and not _same_path(health.board, intended_board):
        health.problems.append(Problem(
            "wrong_board", f"Beads uses the board at {health.board}, not the intended board at {intended_board}.",
        ))
        fix = _redirect_fix(runner_bd, health, epic_id)
        health.fixes = [fix] if fix else []
        return health

    if epic_id:
        shown, err = runner_bd.bd_json("show", epic_id)
        health.epic_resolves = isinstance(shown, list) and bool(shown) and shown[0].get("id") == epic_id
        if not health.epic_resolves:
            health.problems.append(Problem(
                "epic_missing", f"Epic {epic_id} was not found in the board at {health.board} ({err or 'no match'}).",
            ))

    health.settings, problems = _read_settings(runner_bd, health.board, context, fork_url)
    health.problems.extend(problems)

    codes = {p.code for p in problems}
    if not probe:
        health.probe = {"ok": None, "skipped": "probe not requested"}
    elif codes & {"contributor_routing", "extra_repositories"}:
        # Probing now would write a probe issue into another store.
        health.probe = {"ok": None, "skipped": "settings already route writes away from this board"}
    else:
        health.probe = _probe(runner_bd)
        if not health.probe["ok"]:
            p = health.probe
            if p["step"] == "create":
                msg = f"A test write failed: Beads could not create a probe issue ({p['error']})."
            else:
                msg = (f"A test write failed: Beads {'created' if p['created'] else 'has'} probe "
                       f"{p['issue_id']} but the {p['step']} failed ({p['error']}).")
            health.problems.append(Problem("probe_failed", msg))

    if health.epic_resolves:
        fix = _routing_fix(runner_bd, health)
        health.fixes = [fix] if fix else []
    health.healthy = not health.problems
    return health


def apply_fix(fix: Fix | dict, *, env: Optional[dict] = None, timeout: float = DEFAULT_TIMEOUT,
              runner: Optional[Runner] = None) -> list[dict]:
    """Run an offered fix. Call only after the owner agreed to it. Returns one
    record per step; stops at the first failing step. Re-run the health check
    afterwards (a configuration change)."""
    steps = fix.steps if isinstance(fix, Fix) else tuple(fix.get("steps") or ())
    run = runner or subprocess.run
    full_env = None if env is None else {**os.environ, **env}
    done: list[dict] = []
    for step in steps:
        if "write_file" in step:
            path = Path(step["write_file"])
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(step["content"], encoding="utf-8")
            done.append({"step": step, "ok": True})
            continue
        try:
            proc = run(list(step["argv"]), cwd=step.get("cwd"), env=full_env, capture_output=True,
                       text=True, timeout=timeout, stdin=subprocess.DEVNULL)
            ok, error = proc.returncode == 0, ("" if proc.returncode == 0 else _error_text(proc))
        except (OSError, subprocess.TimeoutExpired) as exc:
            ok, error = False, str(exc)
        done.append({"step": step, "ok": ok, "error": error or None})
        if not ok:
            break
    return done


__all__ = [
    "PROBE_LABEL",
    "BeadsHealth",
    "Fix",
    "Problem",
    "apply_fix",
    "check_beads_health",
    "run_write_probe",
]
