# Tasks

## 0. Precondition

- [x] 0.1 Confirm milestone 1 of `in-repo-worktrees` (commit `1fb53b595a` or a descendant) is deployed: the live install's HEAD contains it and the gateway health check is ok. If not, stop and report. Done 2026-12-06: live HEAD `56e58f1085`, health ok.

## 1. Git helpers

- [x] 1.1 Make `gitlock.clear_stale_git_locks` and `git_pack_tidy.tidy_partial_clone_packs` resolve the git folder like `_early_recovery._git_dir` (folder, or `gitdir:` file). Verify with tests for both layouts. Gate: no new failures against `~/Code/handoffs/epic-runner-baseline-failures.txt`. Done 2026-12-06: 5 new tests (4 fail on the old code); 22 related test files, run serially, gave 16 failed both before and after, the same 16, and 5 more passed.
- [ ] 1.2 Commit, and deploy with Ryder's go-ahead.

## 2. Rehearsal

- [x] 2.1 Build a scratch copy of the live layout: main checkout, linked canonical checkout, a handful of worktrees. Done with a synthetic repo of the same shape, not a copy of the real `.git`: `git worktree repair` run in a copy of the real git data would rewrite the real worktrees' `.git` files to point at the copy.
- [x] 2.2 Run the full move there: the repository first, then the live clone, then the worktree repairs.
- [x] 2.3 Write the exact commands and the rollback into `design.md`.
- [x] 2.4 Check the rehearsal against every requirement in the spec.

## 3. The move (Ryder's go-ahead, maintenance window)

- [ ] 3.1 Preconditions: no running turn, both checkouts clean. Back up `~/.hermes/hermes-agent/.git` (tar) and `git worktree list --porcelain`.
- [ ] 3.2 Make `~/Code/hermes-agent` the repository, then `git worktree repair` every worktree. Repair before any prune.
- [ ] 3.3 Convert the live install into a standalone clone of `~/Code/hermes-agent` at the deployed SHA, in place.
- [ ] 3.4 Re-point other clones that used the live install as a remote.

## 4. Deploy path

- [ ] 4.1 Update `~/Code/handoffs/epic-runner-live-deploy.sh` to fetch the target SHA from `devclone` first.
- [ ] 4.2 Rehearse a deploy of the current SHA and a rollback. Show the health check ok and the dashboard model picker answering.

## 5. Docs and tooling

- [ ] 5.1 `docs/FORK.md` "Running the fork in production".
- [ ] 5.2 `hermes-wt`.
- [ ] 5.3 `~/.claude/CLAUDE.md` "Hermes names" and the Beads memory `worktree-rule-ryder-2026-12-06-no-exceptions`.
- [ ] 5.4 Leave a note in the side-session notes folder.
