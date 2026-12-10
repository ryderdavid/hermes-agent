"""Cleaning up after a delivered run (hermes-agent-dkt.55).

7.1 left every attempt's ``wt/<task>-r<n>`` branch and checkout behind, the repository's tracked
``.beads/interactions.jsonl`` modified by the run's own Beads writes, and the epic open with no
word about it. The run now ends tidy:

* **closeout** is the last delivery step (:func:`hermes_cli.kanban_run_delivery.delivery_phase`):
  once delivery is otherwise confirmed and nothing of the run is outstanding, one ``closeout``
  action, key ``closeout:<sha>:<round>``, runs on the executor outside the board lock
  (:func:`run_closeout`). The run is delivered only after it is accepted. It

  - removes every attempt checkout the run made (each ``run_checkout`` event of the run's cards)
    and its ``wt/`` branch. A failed attempt's checkout is kept while the run lives (1.6) and goes
    now, because the run ends;
  - moves the lines the run's Beads actor appended to ``.beads/interactions.jsonl`` into
    ``<run dir>/beads-interactions.jsonl``, so the main working tree is back to what the run found.
    Lines anyone else wrote stay;
  - reads the epic and its children in Beads, and reports any change left in the main working
    tree that the run did not make.

  A removal that fails is a failed round: the step retries after a back-off and asks after
  :data:`~hermes_cli.kanban_run_delivery.MAX_ROUNDS`. Every part is idempotent, so an interrupted
  closeout is settled as failed (:func:`observe_closeout`) and the next round runs it again.
* **The epic** is never closed by the run. When the closeout read shows every child closed and the
  epic still open, a delivered hook (:func:`ask_about_epic`) sends one message, key ``close_epic``,
  asking whether to close it. The run has ended by then, so the message says how to close it.
"""

from __future__ import annotations

import json
import os
import sqlite3
from pathlib import Path
from typing import Any, Callable, Optional

from hermes_cli import kanban_epic_runs as runs

CLOSEOUT_KIND = "closeout"
ARCHIVE_NAME = "beads-interactions.jsonl"
INTERACTIONS = Path(".beads") / "interactions.jsonl"
EPIC_MESSAGE_KEY = "close_epic"
HOOK_NAME = "close_epic"
_CLOSED = ("closed", "tombstone")

EpicReader = Callable[[str, str], Optional[dict]]


# --------------------------------------------------------------------------
# Board side
# --------------------------------------------------------------------------

def recorded_checkouts(conn: sqlite3.Connection, run_id: str) -> list[dict]:
    """Every attempt checkout made for the run's cards, oldest first."""
    from hermes_cli.kanban_run_checkouts import CHECKOUT_EVENT
    out, seen = [], set()
    for row in conn.execute(
            "SELECT e.task_id, e.payload FROM task_events e JOIN epic_run_requirements q ON q.task_id = e.task_id "
            "WHERE q.run_id = ? AND e.kind = ? ORDER BY e.id", (run_id, CHECKOUT_EVENT)):
        try:
            payload = json.loads(row["payload"] or "{}")
        except ValueError:
            continue
        checkout, branch = payload.get("checkout"), payload.get("branch")
        if not (checkout and branch) or (checkout, branch) in seen:
            continue
        seen.add((checkout, branch))
        out.append({"task_id": row["task_id"], "attempt": payload.get("attempt"),
                    "checkout": checkout, "branch": branch})
    return out


def _archive_path(conn: sqlite3.Connection, run_id: str) -> str:
    from hermes_cli.kanban_epic_snapshot import run_dir
    from hermes_cli.kanban_run_checkouts import _artifacts_root
    try:
        root = _artifacts_root(conn)
    except Exception:
        root = Path(".")
    return str(run_dir(root, run_id) / ARCHIVE_NAME)


def closeout_inputs(conn: sqlite3.Connection, run: sqlite3.Row, repo: Optional[str]) -> dict:
    """The ``closeout`` action's inputs: the Git repository, the run's checkouts, and the Beads
    repository, actor and epic."""
    from hermes_cli.kanban_epic_run_beads_claims import _repo_path as beads_repo
    from hermes_cli.kanban_epic_run_beads_claims import run_actor
    return {"repo": repo, "checkouts": recorded_checkouts(conn, run["id"]),
            "beads_repo": beads_repo(run) or repo, "actor": run_actor(run), "epic_id": run["epic_id"],
            "archive": _archive_path(conn, run["id"])}


def epic_question(delivery: dict) -> Optional[str]:
    """The question to ask about the epic, or None when there is nothing to ask."""
    epic = (delivery.get("closeout") or {}).get("epic")
    if not isinstance(epic, dict) or epic.get("error") or epic.get("status") in _CLOSED:
        return None
    if not epic.get("children") or epic.get("open_children"):
        return None
    epic_id = epic.get("id")
    count = int(epic["children"])
    return (f"Every child of epic {epic_id} is closed in Beads ({count} issue{'' if count == 1 else 's'}), and the epic "
            f"is still open. Should it be closed? The run never closes it; if it should be, run "
            f"`bd close {epic_id}` in the repository.")


def ask_about_epic(ctx: runs.RunStepContext, delivery: dict) -> None:
    """Delivered hook: ask once whether to close the epic (the stable key makes a second call a no-op)."""
    body = epic_question(delivery)
    if body is None:
        return
    _, created = runs.record_message(ctx.conn, ctx.run_id, EPIC_MESSAGE_KEY, f"Run {ctx.run_id}: {body}",
                                     kind="notice")
    if created:
        ctx.event("epic_close_asked", {"epic_id": ctx.run["epic_id"]})


def receipt_line(delivery: dict) -> Optional[str]:
    """One receipt line about the cleanup, or None for a run delivered before closeout existed."""
    result = delivery.get("closeout")
    if not isinstance(result, dict):
        return None
    line = "Cleanup: no attempt checkout or wt/ branch of this run is left"
    dirty = result.get("dirty") or []
    if dirty:
        shown = ", ".join(dirty[:5]) + (f" and {len(dirty) - 5} more" if len(dirty) > 5 else "")
        return line + f"; the working tree still has changes the run did not make: {shown}."
    return line + "; the working tree is clean."


def install() -> None:
    from hermes_cli.kanban_run_delivery import register_delivered_hook
    register_delivered_hook(HOOK_NAME, ask_about_epic)


# --------------------------------------------------------------------------
# Executor side (outside the board lock)
# --------------------------------------------------------------------------

def _git(repo: Path, *args: str):
    from hermes_cli import kanban_db_workspace as kbw
    return kbw._git(repo, *args, timeout=60)


def _worktrees(repo: Path) -> dict[str, str]:
    """``{resolved worktree path: branch ref}`` of the repository's linked worktrees."""
    out, path = {}, None
    for line in (_git(repo, "worktree", "list", "--porcelain").stdout or "").splitlines():
        if line.startswith("worktree "):
            path = str(Path(line[len("worktree "):]).resolve())
            out[path] = ""
        elif line.startswith("branch ") and path is not None:
            out[path] = line[len("branch "):]
    return out


def _branch_exists(repo: Path, branch: str) -> bool:
    return _git(repo, "show-ref", "--verify", "--quiet", f"refs/heads/{branch}").returncode == 0


def _remove_checkouts(repo: Path, checkouts: list[dict]) -> tuple[list[str], list[str], list[str], list[str]]:
    """Remove each recorded checkout and its ``wt/`` branch: ``(checkouts, branches, errors, refused)``.
    ``refused`` (a subset of ``errors``) names the checkouts left alone because they do not match
    their record: a branch that is not ``wt/``, a checkout on another branch or a detached HEAD
    (hermes-agent-dkt.66), or a folder that is not a worktree of the repository."""
    removed, branches, errors, refused = [], [], [], []

    def refuse(why: str) -> None:
        errors.append(why)
        refused.append(why)

    trees = _worktrees(repo)
    for c in checkouts:
        path, branch = str(Path(c["checkout"]).resolve()), str(c["branch"])
        if not branch.startswith("wt/"):
            refuse(f"{branch} is not an attempt branch; left alone")
            continue
        if path in trees:
            if trees[path] != f"refs/heads/{branch}":
                refuse(f"{path} is on {trees[path] or 'a detached HEAD'}, not {branch}; left alone")
                continue
            done = _git(repo, "worktree", "remove", "--force", path)
            if done.returncode != 0:
                errors.append(f"could not remove {path}: {(done.stderr or done.stdout or '').strip()}")
                continue
            removed.append(path)
        elif Path(path).exists():
            refuse(f"{path} is not a worktree of {repo}; left alone")
            continue
        if _branch_exists(repo, branch):
            done = _git(repo, "branch", "-D", branch)
            if done.returncode != 0:
                errors.append(f"could not delete {branch}: {(done.stderr or done.stdout or '').strip()}")
                continue
            branches.append(branch)
    _git(repo, "worktree", "prune")
    return removed, branches, errors, refused


def _actor(line: str) -> Optional[str]:
    try:
        row = json.loads(line)
    except ValueError:
        return None
    return row.get("actor") if isinstance(row, dict) else None


def tidy_interactions(beads_repo: Path, actor: str, archive: Path) -> int:
    """Move the lines ``actor`` appended to ``.beads/interactions.jsonl`` (lines not in the committed
    file) into ``archive``; return how many moved. Lines anyone else wrote stay."""
    path = beads_repo / INTERACTIONS
    if not actor or not path.is_file():
        return 0
    shown = _git(beads_repo, "show", f"HEAD:{INTERACTIONS.as_posix()}")
    committed = set((shown.stdout or "").splitlines()) if shown.returncode == 0 else set()
    lines = path.read_text(encoding="utf-8").splitlines(keepends=True)
    ours = [i for i, line in enumerate(lines)
            if line.rstrip("\r\n") not in committed and _actor(line) == actor]
    if not ours:
        return 0
    archive.parent.mkdir(parents=True, exist_ok=True)
    kept_before = set(archive.read_text(encoding="utf-8").splitlines()) if archive.is_file() else set()
    with archive.open("a", encoding="utf-8") as out:
        for i in ours:
            if lines[i].rstrip("\r\n") not in kept_before:
                out.write(lines[i].rstrip("\r\n") + "\n")
    drop = set(ours)
    rest = "".join(line for i, line in enumerate(lines) if i not in drop)
    tmp = path.with_name(path.name + ".hermes-tidy")
    tmp.write_text(rest, encoding="utf-8")
    os.replace(tmp, path)
    return len(ours)


def _dirty(repo: Path) -> Optional[list[str]]:
    status = _git(repo, "status", "--porcelain", "--untracked-files=all")
    if status.returncode != 0:
        return None
    return [line[3:] for line in (status.stdout or "").splitlines() if line.strip()]


def read_epic(beads_repo: str, epic_id: str) -> Optional[dict]:
    """The epic's status and its children's, read with ``bd`` (read only); None without a Beads folder."""
    if not (Path(beads_repo) / ".beads").exists():
        return None
    from hermes_cli.beads_health import _make_bd
    bd = _make_bd(str(beads_repo))
    shown, err = bd.bd_json("show", epic_id)
    if err or not isinstance(shown, list) or not shown:
        return {"id": epic_id, "error": err or "bd show returned nothing"}
    children, err = bd.bd_json("list", "--parent", epic_id, "--all", "--limit", "0")
    if err or not isinstance(children, list):
        return {"id": epic_id, "error": err or "bd list returned nothing"}
    return {"id": epic_id, "status": shown[0].get("status"), "children": len(children),
            "open_children": sorted(str(c.get("id")) for c in children if c.get("status") not in _CLOSED)}


def run_closeout(inputs: dict, *, epic_reader: EpicReader = read_epic) -> tuple[str, dict, Optional[str]]:
    """Clean up after the run: ``(outcome, result, reason)``. Idempotent."""
    repo = Path(str(inputs.get("repo") or ""))
    if not inputs.get("repo") or not repo.is_dir():
        return "failed", {}, f"the run's repository {inputs.get('repo')!r} is not a folder"
    beads_repo = Path(str(inputs.get("beads_repo") or repo))
    epic = None
    if inputs.get("epic_id"):
        try:
            epic = epic_reader(str(beads_repo), str(inputs["epic_id"]))
        except Exception as exc:  # a read: the cleanup goes on without it
            epic = {"id": inputs["epic_id"], "error": str(exc)}
    removed, branches, errors, refused = _remove_checkouts(repo, list(inputs.get("checkouts") or []))
    archived = 0
    if inputs.get("archive"):
        try:
            archived = tidy_interactions(beads_repo, str(inputs.get("actor") or ""), Path(inputs["archive"]))
        except OSError as exc:
            errors.append(f"could not tidy {INTERACTIONS}: {exc}")
    dirty = _dirty(repo)
    result = {"removed_checkouts": removed, "removed_branches": branches, "left": leftovers(inputs),
              "beads_lines_archived": archived, "archive": inputs.get("archive") if archived else None,
              "dirty": dirty or [], "clean": dirty == [], "epic": epic, "errors": errors, "refused": refused}
    return ("failed", result, "; ".join(errors)) if errors else ("succeeded", result, None)


def leftovers(inputs: dict) -> list[str]:
    """The recorded checkouts and ``wt/`` branches that still exist."""
    repo = Path(str(inputs.get("repo") or ""))
    if not repo.is_dir():
        return []
    trees = _worktrees(repo)
    left = []
    for c in inputs.get("checkouts") or []:
        if str(Path(c["checkout"]).resolve()) in trees:
            left.append(str(c["checkout"]))
        if str(c["branch"]).startswith("wt/") and _branch_exists(repo, str(c["branch"])):
            left.append(str(c["branch"]))
    return left


def observe_closeout(inputs: dict) -> tuple[str, dict, Optional[str]]:
    """Settle an interrupted closeout as ``failed``, naming what is left: every part is idempotent,
    so the next round simply runs it again and reports in full."""
    left = leftovers(inputs)
    return "failed", {"left": left}, ("interrupted; still there: " + ", ".join(left) if left
                                      else "interrupted; the next round runs it again")


__all__ = ["ARCHIVE_NAME", "CLOSEOUT_KIND", "EPIC_MESSAGE_KEY", "ask_about_epic", "closeout_inputs", "epic_question",
           "install", "leftovers", "observe_closeout", "read_epic", "receipt_line", "recorded_checkouts",
           "run_closeout", "tidy_interactions"]
