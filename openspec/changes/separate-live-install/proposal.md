# Proposal

## Why

The live Hermes install, `~/.hermes/hermes-agent`, owns hermes-agent's git data: its `.git` folder
holds the history, branches and the records of about 80 worktrees. The folder Ryder works in,
`~/Code/hermes-agent`, is only a linked worktree of it. The live install and development therefore
share one repository:

- Git maintenance done while developing (`git worktree prune`, gc, branch clean-up, stashes) acts on
  the live install's data. On 2026-12-06 a prune before a repair dropped git's records of moved
  worktrees.
- The live install's `.git` holds development branches, locks and stashes that have nothing to do
  with what is deployed.
- "Git's main checkout" is the live install, not the canonical checkout, which confused the
  worktree rule (OpenSpec `in-repo-worktrees`).

Hermes itself runs from a source checkout by design: upstream's installer `git clone`s into
`~/.hermes/hermes-agent`, and `hermes update` and `hermes pm` expect a source tree. So the fix is to
separate the two checkouts, not to package Hermes.

## What Changes

- **`~/Code/hermes-agent` becomes the real repository.** It owns the git data (`.git` is a folder).
  Every existing worktree, including the archive in `~/Code/.worktrees/hermes-agent/`, is
  re-pointed at it with `git worktree repair`.
- **The live install becomes its own clone.** It is converted in place, so its Python environment,
  ignored files and runtime state stay untouched. It has one remote, `devclone` =
  `~/Code/hermes-agent`, holds one deploy branch, and no development happens there.
- **Deploys fetch from the repository.** `~/Code/handoffs/epic-runner-live-deploy.sh <sha>`
  fetches `<sha>` from `~/Code/hermes-agent` into the live clone, then checks it out and restarts
  `ai.hermes.gateway` and `ai.hermes.dashboard`, as today. Rollback works the same way.
- **Hermes's git helpers resolve the git folder properly.** `hermes_cli/gitlock.py`
  (`clear_stale_git_locks`) and `hermes_cli/git_pack_tidy.py` (`tidy_partial_clone_packs`) build
  `<root>/.git` and silently do nothing when `.git` is a file. They use the same resolution as
  `_early_recovery._git_dir`.
- **Docs and tooling follow.** `docs/FORK.md` "Running the fork in production", `hermes-wt`, the
  Claude Code worktree hooks if they name the live install, `~/.claude/CLAUDE.md` "Hermes names",
  and the Beads memory `worktree-rule-ryder-2026-12-06-no-exceptions`.

This supersedes Scope 5 of the 2026-12-06 handover, which proposed turning the live install into a
worktree of `~/Code/hermes-agent`. A worktree would still share one repository; a separate clone
shares nothing.

## Out of scope

- Packaging Hermes as a wheel, app bundle or Docker image.
- Pushing to GitHub or changing the GitHub remotes.
- Deleting the archived worktrees in `~/Code/.worktrees`.
- The hermes-material Android app.

## Impact

- One-time move of git data on the Mac Studio. It needs a backup, a rehearsal on a copy, and a
  maintenance window when no Hermes turn is running.
- Code: `hermes_cli/gitlock.py`, `hermes_cli/git_pack_tidy.py`, and their tests.
- Scripts outside the repo: `~/Code/handoffs/epic-runner-live-deploy.sh`, `~/.local/bin/hermes-wt`.
