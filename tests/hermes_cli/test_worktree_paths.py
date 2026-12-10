"""In-repo worktree rule (OpenSpec ``in-repo-worktrees``): every Hermes-made worktree goes in
``<repo>/.worktrees/<name>``, where ``<repo>`` is the checkout being worked in (its owner when that
checkout is itself a Hermes tree), and every creation site builds the path with the helper."""

import re
import shutil
import subprocess
from pathlib import Path

import pytest

from hermes_cli.worktree_paths import (
    WORKTREES_DIR,
    is_managed_worktree,
    owning_repo,
    worktree_path,
    worktrees_dir,
)

REPO_ROOT = Path(__file__).resolve().parents[2]
requires_git = pytest.mark.skipif(shutil.which("git") is None, reason="git required")


# ── helper ────────────────────────────────────────────────────────────────────────────────────


def test_a_plain_checkout_owns_its_worktrees(tmp_path):
    repo = tmp_path / "proj"
    assert owning_repo(repo) == repo
    assert worktrees_dir(repo) == repo / ".worktrees"
    assert worktree_path(repo, "fix-login") == repo / ".worktrees" / "fix-login"


def test_a_tree_made_from_inside_a_hermes_tree_goes_to_its_owner_never_nested(tmp_path):
    repo = tmp_path / "proj"
    inner = repo / ".worktrees" / "a"
    assert owning_repo(inner) == repo
    assert worktree_path(inner, "b") == repo / ".worktrees" / "b"


def test_a_linked_checkout_outside_any_worktrees_folder_owns_its_own(tmp_path):
    """~/Code/hermes-agent is a git worktree of the live install, but it is the checkout Ryder
    works in, so its trees go in ~/Code/hermes-agent/.worktrees, not in the live install."""
    canonical = tmp_path / "Code" / "hermes-agent"
    assert worktree_path(canonical, "x") == canonical / ".worktrees" / "x"


@pytest.mark.parametrize("name", ["", ".", "..", "a/b", "a\\b"])
def test_worktree_names_must_be_one_folder(tmp_path, name):
    with pytest.raises(ValueError):
        worktree_path(tmp_path, name)


def test_is_managed_worktree_recognises_only_the_in_repo_shape(tmp_path):
    assert is_managed_worktree(tmp_path / "proj" / ".worktrees" / "t_abc")
    assert not is_managed_worktree(tmp_path / "proj")
    assert not is_managed_worktree(tmp_path / ".worktrees-other" / "x")
    assert not is_managed_worktree(tmp_path / "Code" / "hermes-epic-1")


# ── enforcement: one place builds the path ───────────────────────────────────────────────────

#: Files allowed to spell the folder name: the helper, and lists of folders to skip or protect.
_ALLOWED = {
    "hermes_cli/worktree_paths.py",
    "hermes_cli/main.py",                      # file-tree walk skip list
    "hermes_cli/profiles.py",                  # profile copy skip lists
    "plugins/disk-cleanup/disk_cleanup.py",    # protected folder names
    "pm/install_states.py",                    # recognises a checkout's own folder shape
    "scripts/check_no_tmp_literals.py",        # lint skip list
    "evals/codebase_navigability/bench.py",
    "evals/codebase_navigability/lookup_sim.py",
    "evals/codebase_navigability/static_metrics.py",
}
_LITERAL = re.compile(r"""["']\.worktrees["']""")


def test_no_code_outside_the_helper_builds_a_worktrees_path():
    offenders = []
    for path in REPO_ROOT.rglob("*.py"):
        rel = path.relative_to(REPO_ROOT).as_posix()
        if rel.split("/", 1)[0] in {"tests", "node_modules", ".venv", "venv", "website", WORKTREES_DIR}:
            continue
        if rel in _ALLOWED or "/node_modules/" in rel:
            continue
        try:
            text = path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            continue
        for n, line in enumerate(text.splitlines(), 1):
            if _LITERAL.search(line):
                offenders.append(f"{rel}:{n}: {line.strip()}")
    assert not offenders, ("build worktree paths with hermes_cli.worktree_paths "
                           "(worktree_path / worktrees_dir):\n" + "\n".join(offenders))


# ── creation sites, against real git ─────────────────────────────────────────────────────────


def _git(cwd, *args):
    return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True).stdout.strip()


@pytest.fixture
def main_and_linked(tmp_path):
    """A main checkout and a linked worktree of it in another folder (the hermes-agent layout:
    live install = main, ~/Code/hermes-agent = linked)."""
    main = tmp_path / "live" / "proj"
    main.mkdir(parents=True)
    _git(main, "init", "-q", "-b", "main")
    _git(main, "config", "user.email", "t@example.com")
    _git(main, "config", "user.name", "t")
    (main / "README").write_text("x\n")
    _git(main, "add", "README")
    _git(main, "commit", "-qm", "init")
    linked = tmp_path / "Code" / "proj"
    linked.parent.mkdir(parents=True)
    _git(main, "worktree", "add", "-q", "-b", "dev", str(linked))
    return main.resolve(), linked.resolve()


@requires_git
def test_hermes_w_from_a_linked_checkout_lands_in_that_checkout(main_and_linked):
    from hermes_cli.worktree_ops import _setup_worktree
    main, linked = main_and_linked
    info = _setup_worktree(str(linked), sync_base=False, name="feat")
    assert Path(info["path"]) == linked / ".worktrees" / "feat"
    assert Path(info["path"]).is_dir() and not (main / ".worktrees").exists()
    assert ".worktrees/" in (linked / ".gitignore").read_text().splitlines()


@requires_git
def test_hermes_w_from_inside_a_hermes_tree_does_not_nest(main_and_linked):
    from hermes_cli.worktree_ops import _setup_worktree
    _main, linked = main_and_linked
    first = _setup_worktree(str(linked), sync_base=False, name="one")
    second = _setup_worktree(first["path"], sync_base=False, name="two")
    assert Path(second["path"]) == linked / ".worktrees" / "two"
    assert not (Path(first["path"]) / ".worktrees").exists()


@requires_git
def test_dashboard_new_worktree_lands_in_the_checkout_it_was_asked_from(main_and_linked):
    from hermes_cli.web_git import worktree_add
    main, linked = main_and_linked
    added = worktree_add(str(linked), {"name": "panel"})
    assert Path(added["path"]) == linked / ".worktrees" / "panel"
    assert not (main / ".worktrees").exists()
    nested = worktree_add(added["path"], {"name": "again"})
    assert Path(nested["path"]) == linked / ".worktrees" / "again"


@requires_git
def test_dashboard_existing_branch_checkout_lands_in_the_checkout(main_and_linked):
    from hermes_cli.web_git import worktree_add
    main, linked = main_and_linked
    _git(main, "branch", "topic")
    added = worktree_add(str(linked), {"existingBranch": "topic"})
    assert Path(added["path"]) == linked / ".worktrees" / "topic"


@requires_git
def test_subagent_worktree_lands_in_the_owning_checkout(main_and_linked):
    from tools.subagent_worktree import create_subagent_worktree
    _main, linked = main_and_linked
    info = create_subagent_worktree(str(linked), "s1")
    if info is None:
        pytest.skip("subagent isolation unavailable here")
    assert Path(info["path"]).parent == linked / ".worktrees"


# ── trees another lifecycle owns (milestone 2: epic-run checkouts) ──────────────────────────


def test_owned_elsewhere_names_kanban_and_run_checkouts_only():
    from hermes_cli.worktree_paths import owned_elsewhere, run_checkout_name
    assert "kanban" in owned_elsewhere("t_0a1b2c")
    assert "epic-run" in owned_elsewhere(run_checkout_name("er_ab12", "t_0a1b2c-attempt-3"))
    for name in ("feat-x", "run-fast", "hermes-1234abcd", "run-er_1-t_2"):
        assert owned_elsewhere(name) is None, name


def test_the_pruner_never_ages_out_a_run_checkout(tmp_path):
    import os, time
    from hermes_cli.worktree_ops import _prune_candidates
    from hermes_cli.worktree_paths import run_checkout_name
    wt = tmp_path / ".worktrees"
    old = time.time() - 30 * 24 * 3600
    for name in (run_checkout_name("er_ab12", "t_0a1b2c-attempt-1"), "t_0a1b2c", "hermes-deadbeef"):
        (wt / name).mkdir(parents=True)
        os.utime(wt / name, (old, old))
    names = [entry.name for entry, _mtime, _force in _prune_candidates(wt, 24, time.time())]
    assert names == ["hermes-deadbeef"]


@requires_git
def test_worktrees_are_excluded_without_touching_tracked_files(tmp_path):
    from hermes_cli.worktree_paths import ensure_worktrees_excluded
    repo = tmp_path / "proj"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    (repo / ".worktrees" / "x").mkdir(parents=True)
    (repo / ".worktrees" / "x" / "f").write_text("y")
    ensure_worktrees_excluded(repo)
    ensure_worktrees_excluded(repo)  # idempotent
    assert subprocess.run(["git", "-C", str(repo), "status", "--porcelain"], capture_output=True,
                          text=True, check=True).stdout == ""
    assert (repo / ".git" / "info" / "exclude").read_text().splitlines().count(".worktrees/") == 1
    assert not (repo / ".gitignore").exists()
