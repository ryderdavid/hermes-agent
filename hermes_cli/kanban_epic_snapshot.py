"""The frozen run snapshot (beads-epic-runner Decision 5).

At run confirmation the run step copies what every worker must read into a
snapshot under the board's root, and records its digest as a run event:

* the OpenSpec change folder (copied from disk, so untracked files count);
* the referenced visuals;
* the required set with probes and each issue's Beads description, design and notes
  (``required-set.json``);
* the epic's own Beads title, description, design and notes (``epic.json``, hermes-agent-dkt.65;
  absent from snapshots frozen before it);
* the check commands, read from the base SHA (``checks/``).

``MANIFEST.json`` lists every file with its SHA-256; the digest is the SHA-256
of that manifest's canonical form. Files and folders are made read-only on the
host; run workers get the folder through a read-only container mount
(:mod:`hermes_cli.kanban_run_worker`), which is the real boundary.
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import sqlite3
import stat
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable, Optional

MANIFEST_NAME = "MANIFEST.json"
SNAPSHOT_EVENT = "snapshot_frozen"
_READ_ONLY_FILE = stat.S_IRUSR | stat.S_IRGRP | stat.S_IROTH
_READ_ONLY_DIR = _READ_ONLY_FILE | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH


class SnapshotError(RuntimeError):
    pass


@dataclass(frozen=True)
class Snapshot:
    path: Path
    digest: str


def board_root_for_db(db_path: os.PathLike | str) -> Path:
    """The board's root: the folder that holds its ``kanban.db``."""
    return Path(db_path).resolve().parent


def run_dir(board_root: os.PathLike | str, run_id: str) -> Path:
    return Path(board_root) / "epic-runs" / run_id


def snapshot_dir(board_root: os.PathLike | str, run_id: str) -> Path:
    return run_dir(board_root, run_id) / "snapshot"


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 16), b""):
            h.update(chunk)
    return h.hexdigest()


def _manifest(root: Path) -> dict[str, str]:
    files: dict[str, str] = {}
    for path in sorted(root.rglob("*")):
        if path.is_symlink():
            raise SnapshotError(f"snapshot holds a symlink: {path}")
        rel = path.relative_to(root).as_posix()
        if path.is_file() and rel != MANIFEST_NAME:
            files[rel] = _sha256_file(path)
    return files


def _digest(files: dict[str, str]) -> str:
    return hashlib.sha256(json.dumps(files, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def _inside(root: Path, rel: str) -> Path:
    target = (root / rel).resolve()
    if target != root.resolve() and root.resolve() not in target.parents:
        raise SnapshotError(f"path escapes its root: {rel}")
    return target


def _copy_file(src: Path, dest: Path) -> None:
    dest.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(src, dest)


def _git_show(repo: Path, sha: str, rel: str) -> bytes:
    result = subprocess.run(
        ["git", "-C", str(repo), "show", f"{sha}:{rel}"],
        capture_output=True, timeout=30, check=False,
    )
    if result.returncode != 0:
        raise SnapshotError(
            f"check file {rel!r} is not in base {sha}: {result.stderr.decode(errors='replace').strip()}")
    return result.stdout


def _seal(root: Path) -> None:
    for path in sorted(root.rglob("*"), key=lambda p: len(p.parts), reverse=True):
        os.chmod(path, _READ_ONLY_DIR if path.is_dir() else _READ_ONLY_FILE)
    os.chmod(root, _READ_ONLY_DIR)


def _unseal(root: Path) -> None:
    os.chmod(root, stat.S_IRWXU)
    for path in root.rglob("*"):
        os.chmod(path, stat.S_IRWXU if path.is_dir() else stat.S_IRUSR | stat.S_IWUSR)


def _required_set_rows(conn: sqlite3.Connection, run_id: str) -> list[dict[str, Any]]:
    rows = conn.execute(
        "SELECT issue_id, title FROM epic_run_requirements WHERE run_id = ? ORDER BY issue_id",
        (run_id,),
    ).fetchall()
    return [{"issue_id": r["issue_id"], "title": r["title"]} for r in rows]


def get_snapshot(conn: sqlite3.Connection, run_id: str) -> Optional[Snapshot]:
    """The run's recorded snapshot, or ``None`` before confirmation froze one."""
    row = conn.execute(
        "SELECT payload FROM epic_run_events WHERE run_id = ? AND kind = ? ORDER BY id DESC LIMIT 1",
        (run_id, SNAPSHOT_EVENT),
    ).fetchone()
    if row is None:
        return None
    payload = json.loads(row["payload"])
    return Snapshot(Path(payload["path"]), payload["digest"])


def freeze_snapshot(
    conn: sqlite3.Connection,
    run_id: str,
    *,
    board_root: os.PathLike | str,
    repo: os.PathLike | str,
    change_dir: os.PathLike | str,
    visuals: Iterable[str] = (),
    required_set: Optional[list[dict[str, Any]]] = None,
    epic: Optional[dict[str, Any]] = None,
    check_paths: Iterable[str] = (),
    check_commands: Iterable[str] = (),
) -> Snapshot:
    """Copy the run's evidence into ``<board>/epic-runs/<run>/snapshot`` and record its digest.

    ``visuals`` and ``check_paths`` are repository-relative. Visuals and the change folder are
    copied from disk; check files are read from the run's ``base_sha``. ``required_set`` (issue
    IDs, Beads text, criteria and probes) defaults to the run's requirement rows. ``epic`` (the epic's
    Beads title, description, design and notes) is written to ``epic.json`` when given. Idempotent: a run whose
    snapshot is already recorded gets that one back, unchanged.
    """
    from hermes_cli import kanban_epic_runs as runs

    existing = get_snapshot(conn, run_id)
    if existing is not None:
        return existing
    run = runs.get_run(conn, run_id)
    if run is None:
        raise SnapshotError(f"unknown run {run_id}")
    base_sha = run["base_sha"]
    repo = Path(repo).resolve()
    change = Path(change_dir).resolve()
    if not change.is_dir():
        raise SnapshotError(f"OpenSpec change folder not found: {change}")
    check_paths = list(check_paths)
    if check_paths and not base_sha:
        raise SnapshotError("check commands are read from the base SHA, and this run has none")

    dest = snapshot_dir(board_root, run_id)
    staging = dest.with_name("snapshot.partial")
    if staging.exists():
        _unseal(staging)
        shutil.rmtree(staging)
    if dest.exists():
        # Copied by a confirmation that crashed before recording it: rebuild from the sources.
        _unseal(dest)
        shutil.rmtree(dest)
    staging.mkdir(parents=True)
    try:
        for src in sorted(change.rglob("*")):
            if src.is_symlink():
                raise SnapshotError(f"OpenSpec change holds a symlink: {src}")
            if src.is_file():
                _copy_file(src, staging / "openspec" / change.name / src.relative_to(change))
        for rel in sorted(set(visuals)):
            src = _inside(repo, rel)
            if not src.is_file():
                raise SnapshotError(f"referenced visual not found: {rel}")
            _copy_file(src, _inside(staging / "visuals", rel))
        for rel in sorted(set(check_paths)):
            target = _inside(staging / "checks", rel)
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(_git_show(repo, base_sha, rel))
        rows = required_set if required_set is not None else _required_set_rows(conn, run_id)
        (staging / "required-set.json").write_text(json.dumps(rows, indent=2, sort_keys=True) + "\n")
        if epic is not None:
            (staging / "epic.json").write_text(json.dumps(dict(epic), indent=2, sort_keys=True) + "\n")
        commands = list(check_commands)
        if commands:
            (staging / "checks").mkdir(exist_ok=True)
            (staging / "checks" / "commands.json").write_text(
                json.dumps({"base_sha": base_sha, "commands": commands}, indent=2) + "\n")
        files = _manifest(staging)
        digest = _digest(files)
        (staging / MANIFEST_NAME).write_text(json.dumps(
            {"run_id": run_id, "base_sha": base_sha, "change": change.name, "files": files,
             "digest": digest}, indent=2, sort_keys=True) + "\n")
        staging.rename(dest)
    except BaseException:
        if staging.exists():
            shutil.rmtree(staging, ignore_errors=True)
        raise
    _seal(dest)
    # Nested allowed: the chat start freezes the snapshot inside its confirmation transaction.
    with runs._write_txn(conn, allow_nested=True):
        runs._insert_event(conn, run_id, SNAPSHOT_EVENT, {"path": str(dest), "digest": digest})
    return Snapshot(dest, digest)


def verify_snapshot(snapshot: Snapshot) -> bool:
    """True when the snapshot's files still hash to its recorded digest and nothing was added."""
    root = Path(snapshot.path)
    try:
        manifest = json.loads((root / MANIFEST_NAME).read_text())
        return _manifest(root) == manifest["files"] and _digest(manifest["files"]) == snapshot.digest
    except (OSError, ValueError, KeyError, SnapshotError):
        return False
