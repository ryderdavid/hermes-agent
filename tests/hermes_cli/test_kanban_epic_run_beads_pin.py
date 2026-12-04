"""A chat with an unfinished epic run reaches only that run's Beads board (hermes-agent-dkt.64).

During a practice run the chat agent ran ``bd comment hermes-agent-dkt.61 ...`` through its
terminal with ``workdir`` set to another repository, and Beads, walking up from that directory,
wrote to that repository's board. A run's chat now runs every child with ``BEADS_DIR`` set to the
run's own board (which ``bd`` prefers to the working directory) and ``BEADS_DB`` removed.
"""

from __future__ import annotations

import os
from contextlib import closing

import pytest

from gateway.session_context import clear_session_vars, set_session_vars
from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_connect as kbc
from hermes_cli import kanban_epic_run_beads_pin as pin
from hermes_cli import kanban_epic_runs as runs

CHAT = "chat-a"


@pytest.fixture
def kanban_home(tmp_path, monkeypatch):
    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    for var in ("HERMES_KANBAN_TASK", "HERMES_KANBAN_DB", "HERMES_KANBAN_RUN_ID", "HERMES_KANBAN_BOARD",
                "BEADS_DIR", "BEADS_DB"):
        monkeypatch.delenv(var, raising=False)
    kb._INITIALIZED_PATHS.clear()
    kb.init_db()
    return home


@pytest.fixture
def boards(tmp_path):
    """The run's repository and another one, each with its own board."""
    out = {}
    for name in ("app", "other"):
        (tmp_path / name / ".beads").mkdir(parents=True)
        out[name] = tmp_path / name
    return out


def _run(home, repo, *, session_id=CHAT, beads_dir=None, epic_id="bd-epic"):
    with closing(kbc.connect()) as conn:
        return runs.create_run(conn, epic_id=epic_id, repo=str(repo),
                               terms={"beads": {"repo_path": str(repo), "beads_dir": beads_dir}},
                               origin={"session_id": session_id, "home": str(home.resolve())})


def _end(run_id):
    with closing(kbc.connect()) as conn, kb.write_txn(conn):
        conn.execute("UPDATE epic_runs SET status = 'done', ended_at = 1 WHERE id = ?", (run_id,))


def _as_session(session_id, fn):
    tokens = set_session_vars(session_key=f"k-{session_id}", session_id=session_id, source="api_server",
                              cron_session="")
    try:
        return fn()
    finally:
        clear_session_vars(tokens)


def test_the_runs_chat_is_pinned_to_the_runs_board_until_the_run_ends(kanban_home, boards):
    assert pin.session_beads_env(CHAT) == {}
    run_id = _run(kanban_home, boards["app"])
    assert pin.session_beads_env(CHAT) == {"BEADS_DIR": str(boards["app"] / ".beads"), "BEADS_DB": None}
    assert pin.session_beads_env("chat-b") == {}          # another chat of the profile
    assert pin.session_beads_env("") == {}
    _end(run_id)
    assert pin.session_beads_env(CHAT) == {}               # an ordinary chat again


def test_the_same_session_id_in_another_profile_home_is_not_pinned(kanban_home, boards, tmp_path):
    other = tmp_path / "other-home"
    other.mkdir()
    with closing(kbc.connect()) as conn:
        runs.create_run(conn, epic_id="bd-epic", repo=str(boards["app"]),
                        terms={"beads": {"repo_path": str(boards["app"])}},
                        origin={"session_id": CHAT, "home": str(other)})
    assert pin.session_beads_env(CHAT) == {}


def test_the_board_is_the_named_one_else_the_first_at_or_above_the_repository(kanban_home, boards, tmp_path):
    nested = boards["app"] / "pkg" / "sub"
    nested.mkdir(parents=True)
    run_id = _run(kanban_home, nested)
    assert pin.session_beads_env(CHAT)["BEADS_DIR"] == str(boards["app"] / ".beads")
    _end(run_id)
    named = tmp_path / "shared-board" / ".beads"
    named.mkdir(parents=True)
    _run(kanban_home, boards["app"], beads_dir=str(named), epic_id="bd-epic-2")
    assert pin.session_beads_env(CHAT)["BEADS_DIR"] == str(named)


def test_no_board_found_means_no_pin(kanban_home, tmp_path):
    bare = tmp_path / "bare"
    bare.mkdir()
    _run(kanban_home, bare)
    assert pin.session_beads_env(CHAT) == {}


def test_a_chat_continued_by_compression_keeps_the_pin(kanban_home, boards):
    from hermes_state import SessionDB
    db = SessionDB(db_path=kanban_home / "state.db")
    try:
        db.create_session(CHAT, "api_server")
        db.end_session(CHAT, "compression")
        db.create_session("chat-a-2", "api_server", parent_session_id=CHAT)
    finally:
        db.close()
    _run(kanban_home, boards["app"])
    assert pin.session_beads_env("chat-a-2")["BEADS_DIR"] == str(boards["app"] / ".beads")


def test_the_runs_chat_children_get_the_pin_and_lose_beads_db(kanban_home, boards, monkeypatch):
    from tools.environments.local import build_subprocess_env
    monkeypatch.setenv("BEADS_DB", str(boards["other"] / ".beads" / "beads.db"))
    _run(kanban_home, boards["app"])
    child = _as_session(CHAT, build_subprocess_env)
    assert child["BEADS_DIR"] == str(boards["app"] / ".beads") and "BEADS_DB" not in child
    other = _as_session("chat-b", build_subprocess_env)    # not the run's chat: untouched
    assert "BEADS_DIR" not in other and other["BEADS_DB"] == os.environ["BEADS_DB"]


@pytest.mark.platforms("posix")  # the shared bash snapshot path
def test_a_command_in_another_repository_still_sees_the_runs_board(kanban_home, boards):
    """The incident's shape: the terminal runs in another repository's folder, after an earlier
    command exported another board. Neither the workdir nor the shell snapshot moves the pin, and
    the export does not leak into another chat's commands."""
    from tools.environments.local import LocalEnvironment
    _run(kanban_home, boards["app"])
    shell = LocalEnvironment(cwd=str(boards["other"]), timeout=30)
    try:
        def run(sid, command):
            return _as_session(sid, lambda: shell.execute(command, cwd=str(boards["other"]))["output"].strip())

        run(CHAT, f"export BEADS_DIR={boards['other'] / '.beads'}")
        assert run(CHAT, 'echo "$PWD|${BEADS_DIR-unset}"') == f"{boards['other']}|{boards['app'] / '.beads'}"
        assert run("chat-b", 'echo "${BEADS_DIR-unset}"') == "unset"
    finally:
        shell.cleanup()
