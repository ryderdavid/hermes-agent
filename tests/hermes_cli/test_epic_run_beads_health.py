"""The Beads health check against disposable bd repositories
(hermes-agent-y2n, task 2.3).

Acceptance:
* fork-initialised contributor routing blocks admission, and the offered fix
  clears routing, extra repositories and the upstream sync remote together;
* a store where create succeeds and update fails fails the probe;
* a healthy maintainer repository and its worktree pass;
* no Beads data is moved.

Every repository, the bd planning store and the git/bd user config live
under pytest's tmp dir: bd runs with ``HOME`` and ``TMPDIR`` pointed there
(bd refuses a board outside ``HOME`` or ``TMPDIR``). No real board is read
or written.
"""

from __future__ import annotations

import functools
import json
import os
import shutil
import stat
import subprocess
from pathlib import Path

import pytest

from hermes_cli import beads_health as bh


def _find_bd():
    found = shutil.which("bd")
    if found:
        return found
    for candidate in ("/opt/homebrew/bin/bd", "/usr/local/bin/bd"):
        if os.access(candidate, os.X_OK):
            return candidate
    return None


BD = _find_bd()
pytestmark = pytest.mark.skipif(BD is None, reason="bd is not installed")


class Sandbox:
    """A disposable HOME/TMPDIR for bd and git."""

    def __init__(self, root: Path):
        self.root = root.resolve()
        self.home = self.root / "home"
        (self.home / ".config" / "bd").mkdir(parents=True)
        (self.home / ".config" / "bd" / "config.yaml").write_text(
            "metrics:\n  disabled: true\n  notice_shown: true\n", encoding="utf-8",
        )
        (self.home / ".gitconfig").write_text(
            "[user]\n\tname = Test\n\temail = test@example.invalid\n[init]\n\tdefaultBranch = main\n",
            encoding="utf-8",
        )
        path = os.pathsep.join([str(Path(BD).parent), "/usr/bin", "/bin", os.environ.get("PATH", "")])
        self.env = {"HOME": str(self.home), "TMPDIR": str(self.root), "GIT_CONFIG_NOSYSTEM": "1",
                    "BD_NON_INTERACTIVE": "1", "PATH": path}

    @property
    def planning(self) -> Path:
        return self.home / ".beads-planning"

    def run(self, argv, cwd, extra_env=None, check=True):
        env = {**os.environ, **self.env, **(extra_env or {})}
        proc = subprocess.run(argv, cwd=cwd, env=env, capture_output=True, text=True,
                              timeout=180, stdin=subprocess.DEVNULL, check=False)
        if check and proc.returncode != 0:
            raise AssertionError(f"{argv} failed: {proc.stderr or proc.stdout}")
        return proc

    def bd(self, cwd, *args, **kwargs):
        return self.run([BD, *args], cwd, **kwargs)

    def make_repo(self, name: str, *, upstream: bool) -> Path:
        fork = self.root / f"{name}-fork.git"
        self.run(["git", "init", "-q", "--bare", str(fork)], self.root)
        repo = self.root / name
        self.run(["git", "init", "-q", str(repo)], self.root)
        self.run(["git", "commit", "-q", "--allow-empty", "-m", "init"], repo)
        self.run(["git", "remote", "add", "origin", str(fork)], repo)
        if upstream:
            up = self.root / f"{name}-upstream.git"
            self.run(["git", "init", "-q", "--bare", str(up)], self.root)
            self.run(["git", "remote", "add", "upstream", str(up)], repo)
        self.bd(repo, "init", "--non-interactive", "--prefix", name[:4], "--skip-agents", "--skip-hooks")
        return repo

    def create(self, repo, title, *extra) -> str:
        return self.bd(repo, "create", title, "--silent", *extra).stdout.strip().splitlines()[-1]

    def snapshot(self, repo) -> list[tuple]:
        """Every issue row in the board's own database (``bd export`` reads
        the local store whatever the routing), including hydrated ones."""
        out = self.root / f"export-{os.urandom(4).hex()}.jsonl"
        self.bd(repo, "export", "--all", "-o", str(out))
        rows = [json.loads(line) for line in out.read_text(encoding="utf-8").splitlines() if line.strip()]
        return sorted((r["id"], r["title"], r.get("status"), tuple(sorted(r.get("labels") or [])))
                      for r in rows)

    def files(self, root: Path) -> dict[str, str]:
        """Path -> sha256 of every file under ``root`` (empty if absent)."""
        import hashlib
        if not root.exists():
            return {}
        return {str(p.relative_to(root)): hashlib.sha256(p.read_bytes()).hexdigest()
                for p in sorted(root.rglob("*")) if p.is_file()}

    def check(self, repo, **kwargs) -> bh.BeadsHealth:
        return bh.check_beads_health(str(repo), bd=BD, env=self.env, **kwargs)


def _without_probe(rows):
    return [r for r in rows if bh.PROBE_LABEL not in r[3]]


@pytest.fixture(scope="module")
def sandbox(tmp_path_factory):
    return Sandbox(tmp_path_factory.mktemp("beads-health"))


@pytest.fixture(scope="module")
def maintainer(sandbox):
    repo = sandbox.make_repo("maint", upstream=False)
    epic = sandbox.create(repo, "maintainer epic", "--type", "epic")
    worktree = sandbox.root / "maint-wt"
    sandbox.run(["git", "worktree", "add", "-q", str(worktree), "-b", "wt"], repo)
    # bd init commits .beads/config.yaml, so the worktree has the config but no database.
    assert not (worktree / ".beads" / "embeddeddolt").exists()
    return repo, worktree, epic


# --------------------------------------------------------------------------
# A healthy maintainer repository and its worktree pass
# --------------------------------------------------------------------------

def test_a_healthy_maintainer_repository_and_its_worktree_pass(sandbox, maintainer):
    repo, worktree, epic = maintainer
    board = str(repo / ".beads")
    for checkout in (repo, worktree):
        health = sandbox.check(checkout, epic_id=epic, intended_board=board)
        assert health.healthy, health.summary
        assert os.path.realpath(health.board) == os.path.realpath(board)
        assert health.epic_resolves
        assert health.settings["role"] == "maintainer"
        assert health.settings["sync_remote_verdict"] == "fork"
        assert health.probe["ok"] is True
        assert health.fixes == []
    assert sandbox.check(worktree).context["is_worktree"] is True
    # The probe issue is reused, not created again, and stays closed.
    probes = [r for r in sandbox.snapshot(repo) if bh.PROBE_LABEL in r[3]]
    assert len(probes) == 1
    assert probes[0][2] == "closed"


# --------------------------------------------------------------------------
# Fork-initialised contributor routing: blocked, one combined fix, no data moved
# --------------------------------------------------------------------------

def test_fork_initialised_contributor_routing_blocks_admission_and_the_fix_clears_it_together(tmp_path):
    sandbox = Sandbox(tmp_path)  # its own planning store
    repo = sandbox.make_repo("contrib", upstream=True)
    # bd init on a fork set all three: role, extra repository, upstream sync remote.
    assert sandbox.run(["git", "config", "--get", "beads.role"], repo).stdout.strip() == "contributor"
    epic = sandbox.create(repo, "the epic", "--type", "epic", "--repo", ".")  # in this board
    routed = sandbox.create(repo, "made while routed")  # routed to the planning store
    board_before = sandbox.snapshot(repo)
    planning_before = sandbox.files(sandbox.planning)
    assert planning_before  # routing created the planning store
    assert epic in {r[0] for r in board_before}
    assert routed not in {r[0] for r in board_before}  # it lives in the planning store

    health = sandbox.check(repo, epic_id=epic, intended_board=str(repo / ".beads"))
    assert not health.healthy
    codes = {p.code for p in health.problems}
    assert {"contributor_routing", "extra_repositories"} <= codes
    assert "read-only" in health.summary
    assert health.epic_resolves
    assert health.probe["ok"] is None  # not probed: it would write into the planning store
    # The database copy of sync.remote names upstream (fork init); config.yaml names the fork.
    rows = {(r["source"], r["verdict"]) for r in health.settings["sync_remote_rows"]}
    assert ("database", "upstream") in rows

    assert [f.id for f in health.fixes] == ["clear_contributor_routing"]
    fix = health.fixes[0]
    assert set(fix.clears) == {"role", "routing", "extra repositories", "upstream sync remote"}
    flat = [" ".join(map(str, s.get("argv", []))) for s in fix.steps]
    assert any("beads.role maintainer" in f for f in flat)
    assert any("routing.mode maintainer" in f for f in flat)
    assert any("repos.additional" in f for f in flat)
    assert any("sync.remote" in f and str(sandbox.root / "contrib-fork.git") in f for f in flat)
    for f in flat:  # nothing that moves, deletes or rehydrates issues
        assert not any(bad in f for bad in ("repo remove", "migrate", "delete", " mv ", "import", "rename"))

    # Offering is not applying: nothing changed yet.
    assert sandbox.run(["git", "config", "--get", "beads.role"], repo).stdout.strip() == "contributor"

    # The owner agrees; the fix runs as one step and the recheck passes.
    done = bh.apply_fix(fix, env=sandbox.env)
    assert all(d["ok"] for d in done), done
    after = sandbox.check(repo, epic_id=epic, intended_board=str(repo / ".beads"))
    assert after.healthy, after.summary
    assert after.probe["ok"] is True
    assert after.settings["repos_additional"] == []
    assert after.settings["sync_remote_verdict"] == "fork"

    # No Beads data moved: the board's rows are unchanged apart from the new
    # probe, and not one file in the planning store changed.
    assert _without_probe(sandbox.snapshot(repo)) == board_before  # the routed issue was not moved in
    assert sandbox.files(sandbox.planning) == planning_before


def test_an_upstream_sync_remote_alone_is_refused_with_a_fix_to_remove_it(sandbox, maintainer):
    repo, _worktree, epic = maintainer
    sandbox.run(["git", "remote", "add", "upstream", str(sandbox.root / "maint-upstream.git")], repo)
    sandbox.bd(repo, "config", "set", "sync.remote", "upstream")
    try:
        health = sandbox.check(repo, epic_id=epic, intended_board=str(repo / ".beads"))
        assert not health.healthy
        assert [p.code for p in health.problems] == ["upstream_sync_remote"]
        assert [f.id for f in health.fixes] == ["remove_upstream_sync_remote"]
        # Without an epic resolving in the intended board, no fix is offered.
        lost = sandbox.check(repo, epic_id="maint-nope", intended_board=str(repo / ".beads"))
        assert {p.code for p in lost.problems} == {"upstream_sync_remote", "epic_missing"}
        assert lost.fixes == []
    finally:
        sandbox.bd(repo, "config", "set", "sync.remote", str(sandbox.root / "maint-fork.git"))
        sandbox.run(["git", "remote", "remove", "upstream"], repo)
    assert sandbox.check(repo, epic_id=epic).healthy


# --------------------------------------------------------------------------
# Create succeeds, update fails
# --------------------------------------------------------------------------

def test_create_succeeds_but_update_fails_fails_the_probe_naturally(tmp_path):
    """bd 1.2.2 reproduces it: under fork-initialised contributor routing a
    create lands in the planning store and the update there fails."""
    sandbox = Sandbox(tmp_path)
    repo = sandbox.make_repo("natural", upstream=True)
    probe = bh.run_write_probe(str(repo), bd=BD, env=sandbox.env)
    assert probe["ok"] is False
    assert probe["created"] is True and probe["issue_id"]
    assert probe["step"] == "update"
    assert "read-only" in probe["error"]


def test_create_succeeds_but_update_fails_blocks_an_otherwise_healthy_repository(sandbox, maintainer, tmp_path):
    """Simulated: a bd wrapper passes everything through except ``update``,
    which fails the way a read-only store does. Settings are clean, so only
    the probe can catch it."""
    repo, _worktree, epic = maintainer
    wrapper = tmp_path / "bd-update-fails"
    wrapper.write_text(
        "#!/bin/sh\n"
        'if [ "$1" = "update" ]; then\n'
        '  echo "Error updating $2: embeddeddolt: store is read-only" >&2\n'
        "  exit 1\n"
        "fi\n"
        f'exec "{BD}" "$@"\n',
        encoding="utf-8",
    )
    wrapper.chmod(wrapper.stat().st_mode | stat.S_IXUSR)
    before = sandbox.snapshot(repo)
    sandbox.bd(repo, "update", before[0][0], "--notes", "real bd still writes")  # the store itself is fine

    # Called by bare name through PATH: the suite's live-system guard blocks
    # any command line holding both "hermes" (in pytest's tmp path) and "update".
    env = {**sandbox.env, "PATH": f"{tmp_path}{os.pathsep}{sandbox.env['PATH']}"}
    health = bh.check_beads_health(str(repo), epic_id=epic, intended_board=str(repo / ".beads"),
                                   bd=wrapper.name, env=env)
    assert not health.healthy
    assert [p.code for p in health.problems] == ["probe_failed"]
    assert health.probe["step"] == "update" and "read-only" in health.probe["error"]
    assert "the update failed" in health.summary
    assert health.fixes == []  # no safe fix for a store that will not write


# --------------------------------------------------------------------------
# End to end: the observe action and the admission hook with the real check
# --------------------------------------------------------------------------

def test_contributor_routing_blocks_admission_through_the_executor(tmp_path, monkeypatch):
    from gateway import epic_run_beads_health as gw_health
    from gateway.epic_run_executor import ActionKindRegistry, EpicRunExecutor, ObserveTargets
    from hermes_cli import kanban_db as kb
    from hermes_cli import kanban_db_connect as kbc
    from hermes_cli import kanban_epic_run_beads_health as health
    from hermes_cli import kanban_epic_runs as runs

    sandbox = Sandbox(tmp_path / "bd")
    repo = sandbox.make_repo("e2e", upstream=True)
    epic = sandbox.create(repo, "e2e epic", "--type", "epic", "--repo", ".")

    hermes_home = tmp_path / ".hermes"
    hermes_home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(hermes_home))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    kb.init_db()
    saved = dict(runs._PHASES)
    registry, targets = ActionKindRegistry(), ObserveTargets()
    gw_health.install(registry=registry, targets=targets,
                      check=functools.partial(bh.check_beads_health, bd=BD, env=sandbox.env))
    ex = EpicRunExecutor(lambda: [kb.DEFAULT_BOARD], registry=registry)
    conn = kbc.connect()
    try:
        run_id = runs.create_run(conn, epic_id=epic, repo=str(repo), status="proposed",
                                 terms={"beads": {"repo_path": str(repo), "beads_dir": str(repo / ".beads")}})
        health.request_beads_health(conn, run_id, "confirmation")
        ex.poll_once()
        assert ex.wait_idle(timeout=120)
        runs.run_step(conn)
        refusal = health.beads_admission_refusal(conn, run_id)
        assert refusal and "read-only" in refusal
        status = health.beads_health_status(conn, run_id)
        assert status["state"] == "unhealthy"
        assert [f["id"] for f in status["fixes"]] == ["clear_contributor_routing"]
    finally:
        conn.close()
        ex.shutdown(wait=False)
        runs._PHASES.clear()
        runs._PHASES.update(saved)
