# Tasks

## 0. Precondition

- [x] 0.1 Confirm milestone 1 of `in-repo-worktrees` (commit `1fb53b595a` or a descendant) is deployed: the live install's HEAD contains it and the gateway health check is ok. If not, stop and report. Done 2026-12-06: live HEAD `56e58f1085`, health ok.

## 1. Git helpers

- [x] 1.1 Make `gitlock.clear_stale_git_locks` and `git_pack_tidy.tidy_partial_clone_packs` resolve the git folder like `_early_recovery._git_dir` (folder, or `gitdir:` file). Verify with tests for both layouts. Gate: no new failures against `~/Code/handoffs/epic-runner-baseline-failures.txt`. Done 2026-12-06: 5 new tests (4 fail on the old code); 22 related test files, run serially, gave 16 failed both before and after, the same 16, and 5 more passed.
- [x] 1.2 Commit, and deploy with Ryder's go-ahead. Done 2026-12-06: deployed `0208f4a8ed` at 20:28, healthy.

## 2. Rehearsal

- [x] 2.1 Build a scratch copy of the live layout: main checkout, linked canonical checkout, a handful of worktrees. Done with a synthetic repo of the same shape, not a copy of the real `.git`: `git worktree repair` run in a copy of the real git data would rewrite the real worktrees' `.git` files to point at the copy.
- [x] 2.2 Run the full move there: the repository first, then the live clone, then the worktree repairs.
- [x] 2.3 Write the exact commands and the rollback into `design.md`.
- [x] 2.4 Check the rehearsal against every requirement in the spec.

## 3. The move (Ryder's go-ahead, maintenance window)

- [x] 3.1 Preconditions: no running turn, both checkouts clean. Back up `~/.hermes/hermes-agent/.git` (tar) and `git worktree list --porcelain`.
- [x] 3.2 Make `~/Code/hermes-agent` the repository, then `git worktree repair` every worktree. Repair before any prune.
- [x] 3.3 Convert the live install into a standalone clone of `~/Code/hermes-agent` at the deployed SHA, in place.
- [x] 3.4 Re-point other clones that used the live install as a remote. None existed.

Done 2026-12-06 20:29 with Ryder's go-ahead ("Approved to work this to completion"): `CONFIRM=yes ~/Code/handoffs/hermes-split-live-install.sh ~/.hermes/hermes-agent ~/Code/hermes-agent`. Hermes was idle and both checkouts were clean. All 7 checks passed. Afterwards, all 80 worktrees resolved their git dir, the 3 stashes were in `~/Code/hermes-agent`, the live remotes were `devclone` and `origin`, and the gateway health check was ok without a restart. Backup: `~/Code/handoffs/hermes-split-backup-20261206-202920`.

## 4. Deploy path

- [x] 4.1 Update `~/Code/handoffs/epic-runner-live-deploy.sh` to fetch the target SHA from `devclone` first.
- [ ] 4.2 Rehearse a deploy of the current SHA and a rollback. Show the health check ok and the dashboard model picker answering.
  - 2026-12-06, partly done:
    - Deploy path proven: `c2afa138b1`, which the live clone did not have, was fetched from `devclone` and deployed healthy at 20:33.
    - The script's automatic rollback ran twice, and both times returned a healthy `c2afa138b1`.
    - Not done: a spaced manual rollback (deploy `0208f4a8ed`, then forward again). The run was refused by the permission check and is waiting for Ryder. The model picker is not checked either; it needs a dashboard sign-in.
    - Finding, a separate issue: a deploy that restarts a gateway only about 30 s old fails. The new gateway can't bind `0.0.0.0:8642` ("address already in use"), parks `api_server` and stays DEGRADED, so the health check fails. Seen at 20:34 and 20:43, both right after a restart. Deploys spaced minutes apart worked all day. What holds the port is unknown; a guess is a child of the old gateway.
    - Fixed on 2026-12-06 in `gateway/platforms/api_server_bind.py` (Ryder: "Fix it now"). The startup bind waits up to 15 s. A conflict stays retryable for 10 minutes after the port was first found busy, so the reconnect watcher binds once it frees. After that it is non-retryable as before, so #52132 can't return. The error names the process holding the port, via `lsof`. The old gateway's log shows it released 8642 at 20:42:44 and exited at 20:42:46, yet the bind still failed at 20:43:10. So the holder was another process, and the next occurrence's log will name it.

## 5. Docs and tooling

- [x] 5.1 `docs/FORK.md` "Running the fork in production".
- [x] 5.2 `hermes-wt`.
- [x] 5.3 `~/.claude/CLAUDE.md` "Hermes names" and the Beads memory `worktree-rule-ryder-2026-12-06-no-exceptions`.
- [ ] 5.4 Leave a note in the side-session notes folder.
