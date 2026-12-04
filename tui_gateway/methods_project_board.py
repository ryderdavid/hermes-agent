"""The Android project board's reads: ``projects.beads``, ``projects.beads.issue``, ``epic_runs.live``
and ``epic_runs.card`` (contracts in ``contracts/project_board.py``). Read-only and profile-scoped:
the project comes from this profile's ``projects.db`` by id, the runs from the project's Kanban board.

Bodies are rebound onto server.py's globals (method_ctx.bind_module) and reference them bare.
"""

from __future__ import annotations

from .method_ctx import HandlerRegistry, bind_module

_registry = HandlerRegistry()
method = _registry.method
_profile_scoped = _registry.profile_scoped

# Generic failure / no such project / bad argument / no such issue or run.
_E_BOARD, _E_BOARD_NO_PROJECT, _E_BOARD_ARG, _E_BOARD_NOT_FOUND = 5064, 5062, 5063, 5065


def _board_project(params: dict):
    from hermes_cli import projects_db as pdb
    with pdb.connect_closing() as conn:
        project = pdb.get_project(conn, str(params.get("id") or ""))
    return project


def _board_child_env():
    from tools.environments.local import served_profile_child_env
    return served_profile_child_env()


def _board_answer(rid, read):
    from hermes_cli.project_beads import BeadsReadError
    try:
        return _ok(rid, read())
    except BeadsReadError as e:
        return _err(rid, _E_BOARD, str(e))
    except LookupError as e:
        return _err(rid, _E_BOARD_NOT_FOUND, str(e).strip("'\""))
    except ValueError as e:
        return _err(rid, _E_BOARD_ARG, str(e))
    except Exception:
        logger.warning("project board read failed", exc_info=True)
        return _err(rid, _E_BOARD, "The project board read failed")


@method("projects.beads")
@_profile_scoped
def _(rid, params: dict) -> dict:
    from hermes_cli.project_beads import read_board
    project = _board_project(params)
    if project is None:
        return _err(rid, _E_BOARD_NO_PROJECT, "no such project")
    return _board_answer(rid, lambda: read_board(project, child_env=_board_child_env()))


@method("projects.beads.issue")
@_profile_scoped
def _(rid, params: dict) -> dict:
    from hermes_cli.project_beads import read_issue
    project = _board_project(params)
    if project is None:
        return _err(rid, _E_BOARD_NO_PROJECT, "no such project")
    return _board_answer(rid, lambda: read_issue(project, str(params.get("issue_id") or ""),
                                                 child_env=_board_child_env()))


def _board_runs_conn(project):
    from hermes_cli import kanban_db_connect as kbc
    return kbc.connect_closing(board=getattr(project, "board_slug", None) or None)


@method("epic_runs.live")
@_profile_scoped
def _(rid, params: dict) -> dict:
    from hermes_cli.project_beads import project_root
    from hermes_cli.project_epic_runs import live
    project = _board_project(params)
    if project is None:
        return _err(rid, _E_BOARD_NO_PROJECT, "no such project")

    def read():
        root = project_root(project)
        with _board_runs_conn(project) as conn:
            return {"project_id": project.id, **live(conn, root)}
    return _board_answer(rid, read)


@method("epic_runs.card")
@_profile_scoped
def _(rid, params: dict) -> dict:
    from hermes_cli.project_epic_runs import card
    project = _board_project(params)
    if project is None:
        return _err(rid, _E_BOARD_NO_PROJECT, "no such project")

    def read():
        with _board_runs_conn(project) as conn:
            return card(conn, str(params.get("run_id") or ""), str(params.get("issue_id") or ""))
    return _board_answer(rid, read)


def register(server) -> None:
    bind_module(globals(), server, skip=("_",))
    # bd and git run as subprocesses (up to seconds): keep them off the request reader.
    server._LONG_HANDLERS = server._LONG_HANDLERS | _registry.names()
