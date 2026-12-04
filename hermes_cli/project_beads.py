"""Read one project's Beads issues for the Android project board (hermes-android OpenSpec change
``project-board-live-execution``, hermes-agent-7wa.1 and .2).

Read-only. Only a server-owned project crosses the boundary: the caller names a project id and,
for one issue, an issue id that must look like a Beads id. No path, executable, ``bd`` argument or
database override comes from the caller. ``bd`` runs ``--readonly --sandbox`` in the project's
primary folder with an environment of host paths and locale only, inherited ``BEADS_*`` overrides
dropped (a ``.beads/redirect`` of a real worktree still applies). A missing ``.beads`` is an
explicit empty state; a missing ``bd``, a timeout, a failed read or malformed output is an error,
never a partial board.

Ready and blocked come from ``bd ready`` and ``bd blocked`` themselves, so the board agrees with
Beads exactly. ``bd show`` does not list an issue's dependents, so what an issue unlocks is read
from the full list's ``blocks`` links.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import time
from pathlib import Path
from typing import Any, Callable, Mapping, Optional

BD_TIMEOUT_SECONDS = 20
MAX_OUTPUT_BYTES = 16 * 1024 * 1024
#: Open issues are all listed up to this cap; closed ones fill what is left, newest first, up to
#: ``DONE_ROWS``. ``truncated`` says when open issues did not fit.
MAX_ROWS = 500
DONE_ROWS = 100
TEXT_CAP = 8000
_ISSUE_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
_ENV_KEYS = {"PATH", "HOME", "USERPROFILE", "SystemRoot", "APPDATA", "LOCALAPPDATA", "LANG", "TMPDIR",
             "TMP", "TEMP", "XDG_CONFIG_HOME", "XDG_DATA_HOME", "XDG_CACHE_HOME"}
_BD_DIRS = ("/opt/homebrew/bin", "/usr/local/bin", str(Path.home() / ".local" / "bin"))
_BLOCKING = "blocks"
_LIST_ITEM = re.compile(r"^\s*(?:[-*+]|\d+[.)])\s+(?:\[[ xX]\]\s+)?(.+?)\s*$")

Runner = Callable[[list[str], str, Mapping[str, str]], subprocess.CompletedProcess]


class BeadsReadError(Exception):
    """A safe, user-facing failure: no subprocess output, paths or host secrets."""


def project_root(project: Any) -> Path:
    """The project's primary folder (else its primary or first folder); an error when it has none."""
    path = getattr(project, "primary_path", None)
    if not path:
        folders = list(getattr(project, "folders", []) or [])
        primary = next((f for f in folders if getattr(f, "is_primary", False)), None)
        path = primary.path if primary else (folders[0].path if folders else None)
    if not path:
        raise BeadsReadError("The project has no folder")
    root = Path(path).expanduser()
    if not root.is_absolute() or not root.is_dir():
        raise BeadsReadError("The project folder is not available")
    return root


def _has_beads(root: Path) -> bool:
    marker = root / ".beads"
    try:
        marker.stat()
    except FileNotFoundError:
        return False
    except OSError:
        raise BeadsReadError("The project's Beads folder can't be read") from None
    if not marker.is_dir():
        raise BeadsReadError("The project's Beads folder can't be read")
    return True


def _env(source: Optional[Mapping[str, str]]) -> dict[str, str]:
    source = os.environ if source is None else source
    return {k: v for k, v in source.items() if k in _ENV_KEYS or k.startswith("LC_")}


def _bd_path() -> str:
    from hermes_platform.resolver.core import locate_command
    found = locate_command("bd", known_dirs=_BD_DIRS).command
    if not found:
        raise BeadsReadError("bd is not installed on the Hermes host")
    return found[0]


def _run(argv: list[str], cwd: str, env: Mapping[str, str]) -> subprocess.CompletedProcess:
    return subprocess.run(argv, cwd=cwd, env=dict(env), capture_output=True, text=True,
                          timeout=BD_TIMEOUT_SECONDS, stdin=subprocess.DEVNULL, check=False)


def _bd(root: Path, args: list[str], env: Mapping[str, str], runner: Runner) -> Any:
    argv = [_bd_path(), "--readonly", "--sandbox", *args, "--json"]
    try:
        done = runner(argv, str(root), env)
    except FileNotFoundError:
        raise BeadsReadError("bd is not installed on the Hermes host") from None
    except subprocess.TimeoutExpired:
        raise BeadsReadError("Reading the project's Beads timed out") from None
    except (OSError, UnicodeError):
        raise BeadsReadError("Reading the project's Beads failed") from None
    if done.returncode != 0:
        raise BeadsReadError("bd could not read the project's Beads")
    if len(done.stdout or "") > MAX_OUTPUT_BYTES:
        raise BeadsReadError("The project's Beads are too large to read")
    try:
        return json.loads(done.stdout or "null")
    except ValueError:
        raise BeadsReadError("bd returned unreadable output") from None


def _str(value: Any, cap: int = 400) -> Optional[str]:
    return value[:cap] if isinstance(value, str) and value.strip() else None


def _labels(value: Any) -> list[str]:
    return [v[:60] for v in value if isinstance(v, str) and v.strip()][:12] if isinstance(value, list) else []


def _blocks_links(rows: list[dict]) -> dict[str, list[str]]:
    """``{issue: [open issues that wait on it]}`` from the list's ``blocks`` links."""
    unlocks: dict[str, list[str]] = {}
    for row in rows:
        if row.get("status") == "closed":
            continue
        for dep in row.get("dependencies") or []:
            if isinstance(dep, dict) and dep.get("type") == _BLOCKING and dep.get("issue_id") == row["id"]:
                unlocks.setdefault(str(dep.get("depends_on_id")), []).append(row["id"])
    return unlocks


def _board_status(row: dict, ready: set[str], blocked: Mapping[str, list[str]]) -> str:
    status = row["status"]
    if status == "closed":
        return "done"
    if status == "in_progress":
        return "in_progress"
    if status == "blocked" or row["id"] in blocked:
        return "blocked"
    if row["id"] in ready:
        return "ready"
    return status if status in ("deferred", "pinned", "hooked") else "open"


def _summary(row: dict, ready: set[str], blocked: Mapping[str, list[str]],
             unlocks: Mapping[str, list[str]]) -> dict[str, Any]:
    priority = row.get("priority")
    return {
        "id": row["id"], "title": row["title"][:400], "status": row["status"],
        "board_status": _board_status(row, ready, blocked),
        "priority": priority if type(priority) is int and 0 <= priority <= 4 else None,
        "issue_type": _str(row.get("issue_type"), 40), "labels": _labels(row.get("labels")),
        "assignee": _str(row.get("assignee"), 120),
        "waiting_on": len(blocked.get(row["id"], [])), "unlocks": len(unlocks.get(row["id"], [])),
        "updated_at": _str(row.get("updated_at"), 40), "closed_at": _str(row.get("closed_at"), 40),
    }


def _valid_rows(value: Any) -> list[dict]:
    if not isinstance(value, list):
        raise BeadsReadError("bd returned unreadable issues")
    rows, seen = [], set()
    for row in value:
        if not isinstance(row, dict):
            raise BeadsReadError("bd returned unreadable issues")
        ident, title, status = row.get("id"), row.get("title"), row.get("status")
        if not all(isinstance(v, str) and v.strip() for v in (ident, title, status)) or ident in seen:
            raise BeadsReadError("bd returned unreadable issues")
        seen.add(ident)
        rows.append(row)
    return rows


def _board_inputs(root: Path, env: Mapping[str, str], runner: Runner):
    rows = _valid_rows(_bd(root, ["list", "--all", "--limit", "0"], env, runner))
    ready = {r["id"] for r in _valid_rows(_bd(root, ["ready", "--limit", "0"], env, runner))}
    blocked_rows = _bd(root, ["blocked"], env, runner)
    if not isinstance(blocked_rows, list):
        raise BeadsReadError("bd returned unreadable issues")
    blocked = {str(r.get("id")): [str(b) for b in (r.get("blocked_by") or [])]
               for r in blocked_rows if isinstance(r, dict) and r.get("id")}
    return rows, ready, blocked


def read_board(project: Any, *, child_env: Optional[Mapping[str, str]] = None,
               runner: Optional[Runner] = None, now: Callable[[], float] = time.time) -> dict[str, Any]:
    """The project's board: open issues (all, up to the cap) and the newest closed ones."""
    runner = runner or _run
    root = project_root(project)
    base = {"project_id": project.id, "read_at": int(now())}
    if not _has_beads(root):
        return {**base, "beads_present": False, "issues": [], "done_total": 0, "truncated": False}
    env = _env(child_env)
    rows, ready, blocked = _board_inputs(root, env, runner)
    unlocks = _blocks_links(rows)
    open_rows = [r for r in rows if r["status"] != "closed"]
    closed = sorted((r for r in rows if r["status"] == "closed"),
                    key=lambda r: str(r.get("closed_at") or ""), reverse=True)
    keep_open = open_rows[:MAX_ROWS]
    keep_closed = closed[:max(0, min(DONE_ROWS, MAX_ROWS - len(keep_open)))]
    issues = [_summary(r, ready, blocked, unlocks) for r in keep_open + keep_closed]
    issues.sort(key=lambda i: (i["priority"] if i["priority"] is not None else 9, i["id"]))
    return {**base, "beads_present": True, "issues": issues, "done_total": len(closed),
            "truncated": len(open_rows) > len(keep_open)}


def acceptance_items(text: Optional[str]) -> list[str]:
    """The criteria as items: a Markdown list's items when the whole text is a list, else one item."""
    if not text or not text.strip():
        return []
    lines = [ln for ln in text.strip().splitlines() if ln.strip()]
    items = [_LIST_ITEM.match(ln) for ln in lines]
    if all(items):
        return [m.group(1)[:600] for m in items][:40]
    return [text.strip()[:TEXT_CAP]]


def _link(row: Optional[dict], ident: str) -> dict[str, Any]:
    if row is None:
        return {"id": ident, "title": None, "status": None}
    return {"id": row["id"], "title": row["title"][:400], "status": row["status"]}


def read_issue(project: Any, issue_id: str, *, child_env: Optional[Mapping[str, str]] = None,
               runner: Optional[Runner] = None) -> dict[str, Any]:
    """One issue in full, with what it waits on and what it unlocks."""
    runner = runner or _run
    if not isinstance(issue_id, str) or not _ISSUE_ID.match(issue_id):
        raise ValueError("issue_id is not a Beads issue id")
    root = project_root(project)
    if not _has_beads(root):
        raise BeadsReadError("The project has no Beads")
    env = _env(child_env)
    rows, ready, blocked = _board_inputs(root, env, runner)
    by_id = {r["id"]: r for r in rows}
    if issue_id not in by_id:
        raise LookupError("no such issue")
    shown = _bd(root, ["show", issue_id], env, runner)
    full = shown[0] if isinstance(shown, list) and shown and isinstance(shown[0], dict) else None
    if full is None or full.get("id") != issue_id:
        raise BeadsReadError("bd returned an unreadable issue")
    unlocks = _blocks_links(rows)
    waits = [d for d in full.get("dependencies") or []
             if isinstance(d, dict) and d.get("dependency_type") == _BLOCKING and d.get("id")]
    parent = next((d for d in full.get("dependencies") or []
                   if isinstance(d, dict) and d.get("dependency_type") == "parent-child" and d.get("id")), None)
    criteria = _str(full.get("acceptance_criteria"), TEXT_CAP)
    issue = {
        **_summary(by_id[issue_id], ready, blocked, unlocks),
        "description": _str(full.get("description"), TEXT_CAP), "design": _str(full.get("design"), TEXT_CAP),
        "acceptance_criteria": criteria, "acceptance_items": acceptance_items(criteria),
        "notes": _str(full.get("notes"), TEXT_CAP), "created_at": _str(full.get("created_at"), 40),
        "close_reason": _str(by_id[issue_id].get("close_reason"), 600),
        "comment_count": full.get("comment_count") if isinstance(full.get("comment_count"), int) else 0,
        "waiting_on_issues": [_link(by_id.get(str(d["id"])), str(d["id"])) for d in waits][:40],
        "unlocks_issues": [_link(by_id.get(i), i) for i in unlocks.get(issue_id, [])][:40],
        "parent": _link(by_id.get(str(parent["id"])), str(parent["id"])) if parent else None,
    }
    return {"project_id": project.id, "issue": issue}


__all__ = ["BeadsReadError", "acceptance_items", "project_root", "read_board", "read_issue"]
