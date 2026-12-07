# Tasks

## 1. Milestone 1: one helper, every Hermes creation site

- [x] 1.1 Add `hermes_cli/worktree_paths.py` (`WORKTREES_DIR`, `owning_repo`, `worktrees_dir`, `worktree_path`, `is_managed_worktree`). Verify the helper cases in `tests/hermes_cli/test_worktree_paths.py`: plain checkout, nested tree, linked checkout outside any `.worktrees` folder, invalid names, managed shape.
- [x] 1.2 Switch `hermes -w` / `/worktree new` (`worktree_ops._setup_worktree`). It records the owning checkout for the pruner and resume. Verify with real git that a tree made from a linked checkout lands in that checkout's `.worktrees` and one made from inside a tree does not nest.
- [x] 1.3 Switch the dashboard's `web_git.worktree_add` (new and existing-branch) to the checkout it was asked from, and git-ignore `.worktrees/` there. Verify with real git that nothing is created under git's main checkout.
- [x] 1.4 Switch subagent trees (`tools/subagent_worktree.py`), Kanban project-task trees and their fallback (`kanban_db.py`, `kanban_db_workspace.py`) and archive restore (`worktree_archive.py`).
- [x] 1.5 Point the folder scans (pruner, sweep, gc, cron maintenance) and TUI resume at `worktrees_dir`.
- [x] 1.6 Add the enforcement test. Only the helper and folder skip-lists may spell `".worktrees"`.
- [x] 1.7 Run the worktree, Kanban, dashboard-git and subagent tests against the baseline. Gate: no new failures.
- [x] 1.8 Deploy with `~/Code/handoffs/epic-runner-live-deploy.sh <sha>` (Ryder's go-ahead). Show `git worktree list` with a dashboard new worktree and a `hermes -w` tree landing in `~/Code/hermes-agent/.worktrees/`. Done 2026-12-06: deployed `56e58f1085` (healthy); `web_git.worktree_add` and `_setup_worktree` on `~/Code/hermes-agent` made `.worktrees/verify-dashboard-m1` and `.worktrees/verify-hermes-w-m1`, nothing under the live install; both removed. The dashboard model picker was not checked (needs a dashboard sign-in).

## 2. Milestone 2: epic-run checkouts

- [ ] 2.1 Make the pruner and sweep skip `run-*` trees, like Kanban `t_<hex>` trees. Verify a run checkout older than the prune age is kept.
- [ ] 2.2 Create attempt checkouts at `worktree_path(repo, f"run-{run_id}-{folder}")` (`kanban_run_checkouts.attempt_checkout`). Keep snapshots and attempt folders in `run_artifacts_root`. Keep reading recorded old checkout paths for verify and closeout.
- [ ] 2.3 Bind the checkout from the repo in the run-worker container. Refuse a run whose repo is not inside a writable `vm_mounts` folder, with a short reason.
- [ ] 2.4 End to end on the epic-runner Colima profile: one run card's checkout lands in `<repo>/.worktrees/run-…`, the container writes to it, and closeout removes it.

## 3. Milestone 3: agent shell commands

- [x] 3.1 Ship the guard inside Hermes (Ryder, 2026-12-06: "Ship the guard inside Hermes then!"): `hermes_cli/worktree_guard.py`, using the rule in `worktree_paths`. It reads Claude Code (`Bash`, `cwd`) and Hermes `pre_tool_call` (`terminal`, folder from `tool_input.workdir`, then `extra.terminal_cwd`, then `cwd`) payloads, parses `git worktree add|move` with `-C`, a leading `cd`, and `-b`/`-B`/`--reason` values, and refuses `$` or backtick targets. Exit 2 with the fix first. Fast hook path: `<venv>/bin/python -I -m hermes_cli.worktree_guard` (about 0.04 s). CLI: `hermes worktree guard [--show | --path DIR [NAME]]` (about 0.8 s). `~/.local/bin/worktree-guard` remains the reference and a fallback for machines without Hermes. Verify `tests/hermes_cli/test_worktree_guard.py`.
- [ ] 3.2 Deploy (Ryder's go-ahead), then point Claude Code's PreToolUse hook at the fast path (parent session).
- [ ] 3.3 Register it as a Hermes `pre_tool_call` hook on `terminal` next to `bd-spec-check`. Ryder approves the hook at the hermes chat prompt.
- [ ] 3.4 Add the rule to `~/.hermes/AGENTS.md`.
- [ ] 3.5 In a hermes chat, show that `git worktree add ~/Code/foo` is blocked and `git worktree add .worktrees/foo` runs.
