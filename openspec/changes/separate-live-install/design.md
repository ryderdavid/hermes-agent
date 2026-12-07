# Design

## Context (2026-12-06)

- `~/.hermes/hermes-agent/.git` is a folder holding all git data. `git worktree list` there shows
  81 entries: the live install, `~/Code/hermes-agent` (branch `local/epic-runner`), about 78
  archived trees in `~/Code/.worktrees/hermes-agent/`, and feature worktrees.
- The live install is on branch `local/deploy-epic-runner-20261206`. Its remotes include `devclone`
  (`~/Code/hermes-agent`) and `coordinator` (`~/Code/hermes-agent-coordinator`).
- Services run from it under launchd: `ai.hermes.gateway`, `ai.hermes.dashboard`,
  `ai.hermes.autoupdate` (parked by design, see `docs/FORK.md`), and `ai.hermes.green.dashboard`.
- The deploy script runs `git stash push -u`, `git checkout -B <branch> <sha>` and restarts both
  services. It keeps the previous SHA for rollback.
- `gitlock.clear_stale_git_locks` and `git_pack_tidy.tidy_partial_clone_packs` assume
  `<root>/.git` is a folder. `_early_recovery._git_dir` already handles the `gitdir:` file.

## Decisions

1. **A separate clone, not a worktree, for the live install.** Nothing shared: development git
   commands can't touch production data, and the live clone's history is only what was deployed.
2. **Convert both folders in place; don't re-clone into new folders.**
   - The live folder keeps its venv, `node_modules`, ignored files and runtime state. Only its
     `.git` is replaced.
   - `~/Code/hermes-agent` keeps its working files and branch. Only its `.git` file becomes the
     real git folder.
3. **Order: the repository first, then the live clone.** Outline (the session refines it in this
   file after the rehearsal):
   1. Preconditions: no Hermes turn running; both checkouts clean (`git status --short` empty);
      milestone 1 of `in-repo-worktrees` deployed and healthy.
   2. Backup: a tar of `~/.hermes/hermes-agent/.git` and a note of every worktree's path, branch
      and HEAD (`git worktree list --porcelain`).
   3. Move the git folder to `~/Code/hermes-agent/.git`. Make `~/Code/hermes-agent` the main
      worktree: its HEAD and index come from its old `worktrees/hermes-agent` entry. Drop that
      entry and the live install's registration.
   4. `git worktree repair` for every other registered worktree. Repair always comes before any
      prune.
   5. Live install: `git init`, add `devclone`, fetch the deployed SHA, put the deploy branch on it
      without touching the working files (`git reset --soft`, or `read-tree` plus a checkout
      check), and confirm `git status` is clean.
   6. Update the deploy script to fetch the target SHA from `devclone` first. Rehearse a deploy of
      the current SHA and a rollback.
4. **Rehearse on a copy first.** Copy both folders (git data plus a few worktrees) into a scratch
   folder, run the exact commands there, and record them in this file before touching the real
   folders.
5. **Fix the two git helpers first.** It's a small code change with tests, deployed before the
   move, so the lock sweep and pack tidy keep working in `~/Code/hermes-agent`'s worktrees and in
   any future linked layout.

## Risks

- **A half-finished move leaves both folders without working git data.** Mitigation: the backup
  tar, the rehearsal, and a written rollback (restore the tar, put back the `.git` file in
  `~/Code/hermes-agent`, `git worktree repair`).
- **Stashes, reflogs and hooks live in the git folder.** They move with it to
  `~/Code/hermes-agent`. The live clone starts with none. The deploy script's stash safety net then
  works per clone.
- **`hermes update` and `ai.hermes.autoupdate`** must still treat the live clone as parked. Check
  `updates.auto_switch_parked_branch` and the deploy branch name.
- **Other clones pointing at the live install:** none found on 2026-12-06 (no repo directly in
  `~/Code` has a remote URL naming `~/.hermes/hermes-agent`). The live install's `coordinator` remote
  names `~/Code/hermes-agent-coordinator`, which no longer exists. It stays in the moved repository's
  config and is not copied into the live clone.

## Rehearsed procedure (2026-12-06)

The whole move is one script, `~/Code/handoffs/hermes-split-live-install.sh`, so the rehearsal and
the real run use the same commands. On the real live install it refuses unless `CONFIRM=yes`, and on
any checkout with uncommitted changes or a prunable worktree it refuses outright.

Real move (Ryder's go-ahead, no Hermes turn running):

```bash
CONFIRM=yes ~/Code/handoffs/hermes-split-live-install.sh ~/.hermes/hermes-agent ~/Code/hermes-agent
```

What it does, in order:

1. **Checks** both checkouts are clean, that `~/Code/hermes-agent` is a worktree of the live install,
   and that no worktree is prunable. It records the live branch and SHA and the canonical branch and SHA.
2. **Backs up** into `~/Code/handoffs/hermes-split-backup-<time>/`:
   - a tar of `~/.hermes/hermes-agent/.git` (1.2 GB today)
   - `git worktree list --porcelain`
   - the live remotes
   - `~/Code/hermes-agent/.git` (the `gitdir:` file)
   - `facts.env`, with both folders' branches and SHAs
3. **Moves** `~/.hermes/hermes-agent/.git` to `~/Code/hermes-agent/.git`. This is a rename, since
   both folders are on the same disk.
   - The canonical checkout's own entry (`worktrees/hermes-agent-epic-runner`) supplies `HEAD`,
     `index` and `logs/HEAD`, then the entry is removed.
   - The self-referencing `devclone` remote is removed.
4. **Repairs** with `git worktree repair` from `~/Code/hermes-agent`, which rewrites every linked
   worktree's `.git` file to the new location. It never prunes.
5. **Live clone.** `git init` in `~/.hermes/hermes-agent`, adds remote `devclone` =
   `~/Code/hermes-agent` (plus `origin`), fetches the deploy branch, points `HEAD` at it, and runs
   `git reset` (mixed) so only the index is rebuilt. The working files, venv and runtime state are
   not touched.
6. **Verifies:**
   - `~/Code/hermes-agent` is a `.git` folder, on its branch and SHA, and clean
   - worktrees registered = before - 1 (the live install leaves the list), none prunable
   - the live install is a standalone `.git` folder, on its deploy branch and SHA, and clean

No service restart is needed: the live install's files do not change.

Rollback (restores the exact starting state; rehearsed):

```bash
~/Code/handoffs/hermes-split-live-install.sh --rollback ~/Code/handoffs/hermes-split-backup-<time>
```

- It restores the live `.git` from the tar and puts back the `gitdir:` file, then re-runs
  `git worktree repair`.
- The post-move git folders are set aside inside the backup folder, never inside a working folder.
- Commits made in `~/Code/hermes-agent` after the move exist only in that set-aside folder, so roll
  back before doing new work, or recover them from there.

Rehearsal: a synthetic copy of the real shape, in a scratch folder:
- a main checkout on a deploy branch, with ignored `venv/` and `state/` folders, 1-2 stashes, and an
  `origin` remote plus a dead `coordinator` remote
- a linked canonical checkout with its own commit and a nested `.worktrees/feat`
- two archive worktrees elsewhere, one locked

Results:
- **Move.** All 7 checks passed. Every worktree, including the nested and the locked one, pointed
  at the new repository and reported its branch. The stashes and the lock moved with it. The venv
  and state files were intact. The live remotes were `devclone` and `origin`.
- **Deploy path.** After a new commit in the canonical checkout, the live clone fetched from
  `devclone`, checked out that SHA, and rolled back to the previous one.
- **Rollback.** A snapshot of `worktree list --porcelain`, both statuses and the `gitdir:` file was
  identical before the move and after the rollback.
- **Guards.** A dirty checkout and the real live install without `CONFIRM=yes` were refused before
  anything changed.

The real run differs from the rehearsal in scale (about 80 worktrees, 1.2 GB) and timing: the first
fetch into the new live clone copies the full history locally, a minute or two. During the move,
anything that runs git in the live install fails until step 5 finishes, so run it with no Hermes
turn running.

Deploy script change for task 4.1, not yet applied. Before the checkout in
`~/Code/handoffs/epic-runner-live-deploy.sh`, add:

```bash
git fetch -q devclone '+refs/heads/*:refs/remotes/devclone/*' || echo "WARNING: fetch from devclone failed"
git cat-file -e "$TARGET^{commit}" || { echo "target $TARGET not found after fetch"; exit 2; }
```
