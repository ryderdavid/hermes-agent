"""The Beads side of a run: file the issue, claim it, note progress, close it on promote.

Every call runs the ``bd`` CLI with the target repository's MAIN checkout as its working
directory, so the repository's own board is the one written. The runner is injectable: tests
record calls instead of touching a board.
"""

from __future__ import annotations

import json
import logging
import re
import subprocess
from pathlib import Path
from typing import Callable, Optional

logger = logging.getLogger(__name__)

BdRunner = Callable[[list, Path], subprocess.CompletedProcess]
_ID = re.compile(r"\b([A-Za-z][A-Za-z0-9_]*(?:-[A-Za-z0-9_.]+)+)\b")
_TYPES = {"bug": "bug", "feature": "feature", "idea": "feature"}
LABEL = "self-build"


class BeadsError(Exception):
    pass


def _bd(args: list, cwd: Path) -> subprocess.CompletedProcess:
    return subprocess.run(["bd", *args], cwd=str(cwd), capture_output=True, timeout=120, check=False,
                          text=True, encoding="utf-8", errors="replace")


def parse_created_id(stdout: str) -> Optional[str]:
    """The new issue's id from ``bd create --json`` output (an object or a one-item list), else
    the first id-shaped token of plain output."""
    text = (stdout or "").strip()
    start = min((i for i in (text.find("{"), text.find("[")) if i >= 0), default=-1)
    if start >= 0:
        try:
            data = json.loads(text[start:])
        except ValueError:
            data = None
        if isinstance(data, list) and data:
            data = data[0]
        if isinstance(data, dict):
            found = data.get("id") or (data.get("issue") or {}).get("id")
            if isinstance(found, str) and found:
                return found
    match = _ID.search(text)
    return match.group(1) if match else None


class Beads:
    def __init__(self, runner: Optional[BdRunner] = None):
        self._run = runner or _bd

    def create(self, repo: Path, *, title: str, kind: str, body_file: Path) -> str:
        args = ["create", title, "--type", _TYPES.get(kind, "bug"), "--priority", "2",
                "--body-file", str(body_file), "--labels",
                LABEL if kind != "idea" else f"{LABEL},idea", "--json"]
        try:
            proc = self._run(args, repo)
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise BeadsError(f"bd create could not run: {exc}") from exc
        bead = parse_created_id(proc.stdout) if proc.returncode == 0 else None
        if not bead:
            detail = (proc.stderr or proc.stdout or "").strip()[-400:]
            raise BeadsError(f"bd create failed (exit {proc.returncode}): {detail}")
        return bead

    def _best_effort(self, repo: Path, args: list) -> bool:
        """A board update that must not fail the run: the code result matters more."""
        try:
            proc = self._run(args, repo)
        except (OSError, subprocess.TimeoutExpired):
            logger.warning("selfbuild: bd %s could not run", args[0], exc_info=True)
            return False
        if proc.returncode != 0:
            logger.warning("selfbuild: bd %s failed: %s", " ".join(map(str, args[:3])),
                           (proc.stderr or proc.stdout or "").strip()[-300:])
        return proc.returncode == 0

    def claim(self, repo: Path, bead: str) -> bool:
        return self._best_effort(repo, ["update", bead, "--claim"])

    def note(self, repo: Path, bead: str, text: str) -> bool:
        return self._best_effort(repo, ["update", bead, "--append-notes", text])

    def close(self, repo: Path, bead: str, reason: str) -> bool:
        return self._best_effort(repo, ["close", bead, "--reason", reason])
