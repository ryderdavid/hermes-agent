"""A chat with an unfinished epic run reaches only that run's Beads board (hermes-agent-dkt.64).

``bd`` takes its board from ``BEADS_DIR`` before it walks up from the working directory, and
``BEADS_DB`` wins over both. So every child process of such a chat (terminal foreground and
background, ``execute_code``; ``tools.environments.local._inject_session_context_env``) runs with
``BEADS_DIR`` set to the run's board and ``BEADS_DB`` removed: a plain ``bd`` call reaches the run's
board whatever ``workdir`` the agent names. The local terminal keeps both names out of its shared
shell snapshot, so an ``export`` in one command neither overrides the pin nor outlives it.

* **Which run.** The chat's unfinished runs: origin names its session, or a session it continues
  by compression, in this profile home (as ``kanban_epic_run_chat.chat_runs``), on any board of the
  profile; the newest when there are several. Once the run ends the chat is unpinned.
* **Which board.** The run's ``beads.beads_dir`` when its proposal named one, else the first
  ``.beads`` folder at or above its repository (the board ``bd`` finds there).

Not enforced: a command that names a board itself (``bd -C <dir>``, ``bd --db``), unsets the
variable, or edits board files directly still reaches that board. The chat's terminal is
unrestricted; this keeps an ordinary ``bd`` call on the run's board, nothing more. Run workers need
none of it: their terminal and file tools run in a sealed container that mounts no board
(``kanban_run_worker``).
"""

from __future__ import annotations

import logging
import sqlite3
from contextlib import closing
from pathlib import Path
from typing import Any, Iterable, Optional

_log = logging.getLogger(__name__)

PIN_ENV = "BEADS_DIR"
# Names that would take the board away from BEADS_DIR; removed while a pin applies.
OVERRIDE_ENVS = ("BEADS_DB",)
SNAPSHOT_EXCLUDED = (PIN_ENV, *OVERRIDE_ENVS)


def run_board(run: Any) -> Optional[str]:
    """The Beads board folder of ``run`` (an ``epic_runs`` row), or ``None`` when none is found."""
    from hermes_cli import kanban_epic_runs as runs
    terms = runs._loads(run["terms"]) or {}
    terms = terms if isinstance(terms, dict) else {}
    beads = terms.get("beads") if isinstance(terms.get("beads"), dict) else {}
    named = beads.get("beads_dir") or terms.get("beads_dir")
    if isinstance(named, str) and named:
        return str(Path(named).expanduser())
    repo = beads.get("repo_path") or terms.get("repo_path") or run["repo"]
    if not isinstance(repo, str) or not repo:
        return None
    start = Path(repo).expanduser()
    for folder in (start, *start.parents):
        if (folder / ".beads").is_dir():
            return str(folder / ".beads")
    return None


def _board_dbs() -> list[Path]:
    """Every existing board database of the active profile; never creates one."""
    from hermes_cli import kanban_db as kb
    from hermes_cli.kanban_db_boards import list_boards
    seen: list[Path] = []
    for meta in list_boards(include_archived=False):
        slug = meta.get("slug") if isinstance(meta, dict) else None
        if not isinstance(slug, str) or not slug:
            continue
        try:
            path = kb.kanban_db_path(board=slug).resolve(strict=True)
        except (OSError, RuntimeError, ValueError):
            continue
        if path not in seen:
            seen.append(path)
    return seen


def _open_runs(home: str) -> list[sqlite3.Row]:
    """Unfinished runs started from a chat in profile ``home``, on every board."""
    from hermes_cli.kanban_epic_run_chat import _origin, _same_home
    found: list[sqlite3.Row] = []
    for path in _board_dbs():
        try:
            with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=5)) as conn:
                conn.row_factory = sqlite3.Row
                rows = conn.execute(
                    "SELECT * FROM epic_runs WHERE ended_at IS NULL AND origin IS NOT NULL").fetchall()
        except sqlite3.Error:
            continue  # no run tables yet, or a board being written
        found += [r for r in rows if _same_home(_origin(r).get("home"), home)]
    return found


def _lineage(session_id: str) -> set[str]:
    """``session_id`` and the stored sessions it continues by compression."""
    ids = {session_id}
    try:
        from hermes_constants import get_hermes_home
        from hermes_state import SessionDB
        db = SessionDB(db_path=get_hermes_home() / "state.db", read_only=True)
    except Exception:
        return ids
    try:
        ids |= set(db.get_compression_lineage(session_id) or ())
    except Exception:
        _log.debug("Beads pin: compression lineage unavailable for %s", session_id, exc_info=True)
    finally:
        db.close()
    return ids


def _chat_run(candidates: Iterable[sqlite3.Row], session_ids: set[str]) -> Optional[sqlite3.Row]:
    from hermes_cli.kanban_epic_run_chat import _origin
    mine = [r for r in candidates if _origin(r).get("session_id") in session_ids]
    return max(mine, key=lambda r: (r["created_at"] or 0, r["id"])) if mine else None


def session_beads_env(session_id: str) -> dict[str, Optional[str]]:
    """The Beads env a child of chat ``session_id`` runs with (``None``: unset the name).
    Empty when the chat has no unfinished run, or its board is not found. Never raises."""
    if not session_id:
        return {}
    try:
        from hermes_constants import get_hermes_home
        candidates = _open_runs(str(get_hermes_home().resolve()))
        if not candidates:
            return {}
        run = _chat_run(candidates, {session_id}) or _chat_run(candidates, _lineage(session_id))
        board = run_board(run) if run is not None else None
    except Exception:
        _log.debug("Beads pin: could not resolve the run of %s", session_id, exc_info=True)
        return {}
    if not board:
        if run is not None:
            _log.warning("Beads pin: run %s has no Beads board under %s; its chat is not pinned",
                         run["id"], run["repo"])
        return {}
    return {PIN_ENV: board, **{name: None for name in OVERRIDE_ENVS}}
