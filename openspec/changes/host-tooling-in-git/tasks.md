# Tasks

## 1. Inventory (done 2026-12-06)

- [x] 1.1 List every file changed for `in-repo-worktrees` and `separate-live-install` and whether it is versioned (see proposal.md). Done: only the hermes-agent repo content is; it is local-only; Time Machine was failing.

## 2. Overlay repo

- [ ] 2.1 Move the six scripts into `~/.hermes/scripts/` and leave symlinks at the old paths. Verify each old path still runs (`worktree-guard --show`, `hermes-wt status`, `bash -n` for the two shell scripts).
- [ ] 2.2 Track `~/.hermes/AGENTS.md`.
- [ ] 2.3 Add `scripts/check-host-tooling` and verify it prints nothing when clean and names a planted regular file.
- [ ] 2.4 Note in `README.local-overlay.md` what is tracked now and that `config.yaml` stays out. Remove the obsolete `worktrees: {projects_root, worktrees_root}` section from `config.yaml` once the parent session confirms no reader uses it.
- [ ] 2.5 Commit only these files, after checking the staged diff for secrets. Don't commit the unrelated pending overlay entries.

## 3. Ryder's decisions

- [ ] 3.1 Where `~/.claude/CLAUDE.md` and `~/.codex/AGENTS.md` are versioned (overlay or a dotfiles repo), then do it.
- [ ] 3.2 Off-machine copy of `~/Code/hermes-agent` (GitHub push, another remote, or Time Machine fixed).
- [ ] 3.3 Push the overlay repo to `ryderdavid/hermes-local-overlay`, or not.
