# Proposal

## Why

Agents and Hermes features made git worktrees all over the host. On 2026-12-06 about 110 stray
Hermes worktrees had to be moved by hand, 77 of them `~/Code/hermes-epic-*` folders that agents
created with their own `git worktree add`. Ryder wants one enforced rule for where a worktree may go.

A first plan put every worktree in a shared `~/Code/.worktrees/<project>/<name>` folder, set in
`~/.hermes/config.yaml`. That plan was dropped the same day, for two reasons:

- Hermes already assumes `<repo>/.worktrees` in about 25 places across 18 files: creation, the
  pruner, sweep, gc, archive, resume, Kanban and subagents.
- If the pruner were pointed at a shared folder, it would delete hand-made trees there.

Ryder's decision (2026-12-06): "configure Hermes to enforceably create work trees for a repository
exclusively within a dot folder that's in the repository in question." The trees already in
`~/Code/.worktrees` are an archive. They stay where they are, and Ryder will delete them later.

## What Changes

- **The rule.** Every worktree Hermes creates goes in `<repo>/.worktrees/<name>`.
  - `<repo>` is the checkout being worked in (`git rev-parse --show-toplevel`).
  - When that checkout itself sits directly in a `.worktrees` folder, `<repo>` is the checkout
    that owns it. Trees never nest.
  - For hermes-agent this means `~/Code/hermes-agent/.worktrees`, not the live install. The
    epic-run Docker VM shares `~/Code` but not `~/.hermes`.
- **One helper.** `hermes_cli/worktree_paths.py` provides `worktree_path(repo, name)`,
  `worktrees_dir`, `owning_repo` and `is_managed_worktree`.
  - Every creation site and every folder scan uses it.
  - A test fails when other code spells `".worktrees"` itself.
- **Sites switched in milestone 1.**
  - creation: `hermes -w` and `/worktree new` (`worktree_ops._setup_worktree`), the dashboard's
    new worktree (`web_git.worktree_add`, including existing-branch checkouts), subagent trees,
    Kanban project-task trees and their fallback, and archive restore
  - folder scans: the pruner, sweep, gc and cron maintenance
  - resume: accepts trees whose parent folder is the one the helper gives
- **Dashboard change.** The dashboard used git's main checkout as `<repo>`. It now uses the
  checkout it was asked from, like `hermes -w`, and git-ignores `.worktrees/` there.
- **Milestone 2.** Epic-run checkouts move from
  `<run_artifacts_root>/runs/<run>/checkouts/<folder>` to `<repo>/.worktrees/run-<run>-<folder>`.
  Snapshots and attempt folders stay in `run_artifacts_root`.
- **Milestone 3.** Agent shell commands are held to the rule. The guard ships inside Hermes
  (`hermes_cli/worktree_guard.py`, fast path `python -I -m hermes_cli.worktree_guard`, CLI
  `hermes worktree guard`) with the same rule as the helper. The terminal tool runs the same check
  as built-in code (`worktrees.guard_shell_commands`, default true), so no hook is needed in Hermes.
  The rule is added to `~/.hermes/AGENTS.md`.
- **Final rule for other apps (Ryder, 2026-12-06):** "They just shouldn't be in the main project
  root ... Hermes just puts it on that repo." Worktrees never sit beside the projects in `~/Code`.
  Each app keeps its default: Claude Code `<repo>/.claude/worktrees`, Codex `~/.codex/worktrees`,
  Hermes `<repo>/.worktrees`. Claude Code's hook (`~/.local/bin/worktree-guard`) is a standalone
  script that blocks only the projects-root sibling; it does not call the Hermes guard. The Hermes
  guard (built in, plus `python -I -m hermes_cli.worktree_guard`) keeps the stricter
  `<repo>/.worktrees` rule for Hermes agents.

## Out of scope

- Moving or deleting the existing trees in `~/Code/.worktrees`.
- Claude Code's hooks and docs (`worktree-guard`, `worktree-hook`, `hermes-wt`, CLAUDE.md,
  AGENTS.md). Another session updates those to the same rule.
- Moving hermes-agent's git data from the live install into `~/Code/hermes-agent`.
- Settings UI. The rule has no setting, so there is nothing to edit.

## Impact

- Code: `hermes_cli/worktree_paths.py` (new), `worktree_ops.py`, `web_git.py`,
  `tools/subagent_worktree.py`, `kanban_db.py`, `kanban_db_workspace.py`, `worktree_archive.py`,
  `worktree_gc.py`, `worktree_sweep.py`, `tui_worktree_resume.py`, `cron/scheduler.py`.
- The `worktrees:` section at the end of `~/.hermes/config.yaml` is not read by Hermes. It becomes
  obsolete once the Claude Code hooks stop reading it.
