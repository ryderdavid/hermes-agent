"""File a run handoff's discovery in Beads, once (hermes-agent-dkt.19, task 3.4).

Design Decision 12 of ``beads-epic-runner``. The executor runs these outside the board lock
(:mod:`gateway.epic_run_discoveries`); the board side is :mod:`hermes_cli.kanban_run_discoveries`.

Every filed issue carries the label :data:`DISCOVERY_LABEL` and the external reference
:func:`external_ref` of its discovery ID. bd 1.2.2 has no idempotent create (an external
reference is not unique, and a repeated ``--id`` is accepted again), so :func:`file_discovery`
finds the issue by that reference first and creates it only when none exists. An issue found
that way is reused, which is how a crash right after filing files nothing new.

:func:`file_discovery` may also add one ``blocks`` dependency: the discovering issue depends on
the filed child (a discovery under an existing criterion). ``bd dep add`` is idempotent.

:func:`read_filed` only reads. It settles a filing whose outcome is unknown.

Outcomes: ``succeeded`` (the issue exists, with its dependency), ``failed`` (it does not, or its
dependency is missing; ``beads_id`` names an issue found without it) and ``unknown`` (bd may
have written without saying so, for example a timeout during the create).
"""

from __future__ import annotations

from dataclasses import asdict, dataclass
from typing import Optional

from hermes_cli.beads_health import DEFAULT_TIMEOUT, Runner, _Bd, _error_text, _make_bd

DISCOVERY_LABEL = "hermes-discovery"
EXTERNAL_REF_PREFIX = "hermes-discovery:"
_TIMED_OUT = 124


def external_ref(discovery_id: str) -> str:
    """The external reference a filed discovery carries: its discovery ID, prefixed."""
    return f"{EXTERNAL_REF_PREFIX}{discovery_id}"


@dataclass(frozen=True)
class FileResult:
    outcome: str
    discovery_id: str
    beads_id: Optional[str] = None
    # True when the issue already existed and nothing was created.
    found_existing: bool = False
    # The issue that depends on the filed one, when the filing asked for that dependency.
    blocks: Optional[str] = None
    dependency: Optional[bool] = None
    error: Optional[str] = None

    @property
    def filed(self) -> bool:
        return self.outcome == "succeeded"

    def to_dict(self) -> dict:
        return {**asdict(self), "filed": self.filed}

    @property
    def summary(self) -> str:
        if self.filed:
            return f"discovery {self.discovery_id} is filed as {self.beads_id}"
        return self.error or f"discovery {self.discovery_id} is not filed"


def _find(bd: _Bd, ref: str) -> tuple[Optional[dict], Optional[str]]:
    """(the issue carrying ``ref``, or None; error text when Beads could not be read)."""
    data, err = bd.bd_json("list", "--all", "--label", DISCOVERY_LABEL, "--limit", "0")
    if err and not isinstance(data, list):
        return None, err
    if data is None:
        data = []
    if not isinstance(data, list):
        return None, f"bd list returned {type(data).__name__}"
    matches = sorted((i for i in data if isinstance(i, dict) and i.get("external_ref") == ref),
                     key=lambda i: str(i.get("created_at") or ""))
    return (matches[0] if matches else None), None


def _depends_on(bd: _Bd, issue_id: str, depends_on: str) -> Optional[bool]:
    """Whether ``issue_id`` depends on ``depends_on``; None when it cannot be read."""
    data, err = bd.bd_json("show", issue_id)
    if err or not (isinstance(data, list) and data and isinstance(data[0], dict)):
        return None
    deps = data[0].get("dependencies") or []
    return any(isinstance(d, dict) and d.get("id") == depends_on for d in deps)


def _read(bd: _Bd, discovery_id: str, blocks: Optional[str]) -> FileResult:
    ref = external_ref(discovery_id)
    issue, err = _find(bd, ref)
    if err:
        return FileResult("unknown", discovery_id, blocks=blocks, error=f"could not read Beads: {err}")
    if issue is None:
        return FileResult("failed", discovery_id, blocks=blocks, error=f"no issue carries {ref}")
    beads_id = str(issue.get("id"))
    if not blocks:
        return FileResult("succeeded", discovery_id, beads_id, found_existing=True)
    linked = _depends_on(bd, blocks, beads_id)
    if linked is None:
        return FileResult("unknown", discovery_id, beads_id, True, blocks,
                          error=f"could not read {blocks}'s dependencies")
    if not linked:
        return FileResult("failed", discovery_id, beads_id, True, blocks, False,
                          error=f"{blocks} does not depend on {beads_id} yet")
    return FileResult("succeeded", discovery_id, beads_id, True, blocks, True)


def read_filed(repo: str, discovery_id: str, *, blocks: Optional[str] = None, bd: Optional[str] = None,
               env: Optional[dict] = None, timeout: float = DEFAULT_TIMEOUT,
               runner: Optional[Runner] = None) -> FileResult:
    """Whether ``discovery_id`` is filed (and linked to ``blocks``); never writes."""
    return _read(_make_bd(repo, bd=bd, env=env, timeout=timeout, runner=runner), discovery_id, blocks)


def file_discovery(
    repo: str, discovery_id: str, *, title: str, description: str, actor: str,
    parent: Optional[str] = None, blocks: Optional[str] = None, discovered_from: Optional[str] = None,
    issue_type: str = "task", bd: Optional[str] = None, env: Optional[dict] = None,
    timeout: float = DEFAULT_TIMEOUT, runner: Optional[Runner] = None,
) -> FileResult:
    """File ``discovery_id`` unless an issue already carries its reference; then make ``blocks``
    depend on it when asked."""
    runner_bd = _make_bd(repo, bd=bd, env=env, timeout=timeout, runner=runner)
    ref = external_ref(discovery_id)
    issue, err = _find(runner_bd, ref)
    if err:
        # Nothing is written when Beads cannot be read: a create now could file it twice.
        return FileResult("failed", discovery_id, blocks=blocks, error=f"could not read Beads: {err}")
    found_existing = issue is not None
    beads_id = str(issue.get("id")) if issue else None
    if beads_id is None:
        argv = ["create", title, "--type", issue_type, "--labels", DISCOVERY_LABEL, "--external-ref", ref,
                "--description", description, "--actor", actor, "--silent"]
        if parent:
            argv += ["--parent", parent]
        if discovered_from and discovered_from != parent:
            argv += ["--deps", f"discovered-from:{discovered_from}"]
        proc = runner_bd.bd_run(*argv)
        # Read back by reference whatever bd printed: the output can be lost while the write landed.
        issue, err = _find(runner_bd, ref)
        if issue is None:
            if err or proc.returncode == _TIMED_OUT:
                return FileResult("unknown", discovery_id, blocks=blocks,
                                  error=err or _error_text(proc))
            return FileResult("failed", discovery_id, blocks=blocks,
                              error=_error_text(proc) if proc.returncode else f"no issue carries {ref}")
        beads_id = str(issue.get("id"))
    if not blocks:
        return FileResult("succeeded", discovery_id, beads_id, found_existing=found_existing)
    proc = runner_bd.bd_run("dep", "add", blocks, beads_id, "--actor", actor)
    linked = _depends_on(runner_bd, blocks, beads_id)
    if linked:
        return FileResult("succeeded", discovery_id, beads_id, found_existing, blocks, True)
    # The issue exists; the next round finds it and adds the dependency again.
    return FileResult("failed", discovery_id, beads_id, found_existing, blocks, linked,
                      error=f"{blocks} could not be made to depend on {beads_id}: {_error_text(proc)}")


__all__ = ["DISCOVERY_LABEL", "EXTERNAL_REF_PREFIX", "FileResult", "external_ref", "file_discovery",
           "read_filed"]
