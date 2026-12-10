# Tasks

## 1. Inventory (done 2026-12-06)

- [x] 1.1 List every file changed for `in-repo-worktrees` and `separate-live-install` and whether it is versioned (see proposal.md). Done: only the hermes-agent repo content is; it is local-only; Time Machine was failing.

## 2. Overlay repo

- [x] 2.1 Move the six scripts into `~/.hermes/scripts/` and leave symlinks at the old paths. Verify each old path still runs (`worktree-guard --show`, `hermes-wt status`, `bash -n` for the two shell scripts).
- [x] 2.2 Track `~/.hermes/AGENTS.md`.
- [x] 2.3 Add `scripts/check-host-tooling` and verify it prints nothing when clean and names a planted regular file.
- [x] 2.4 Note in `README.local-overlay.md` what is tracked now and that `config.yaml` stays out. Remove the obsolete `worktrees: {projects_root, worktrees_root}` section from `config.yaml` once the parent session confirms no reader uses it.
- [x] 2.5 Commit only these files, after checking the staged diff for secrets. Don't commit the unrelated pending overlay entries.

Done 2026-12-06, overlay commits `1b6ec06` and `5007deb`:
- Seven scripts are tracked in `~/.hermes/scripts/` (the six planned plus `epic-runner-gate.sh`, which moved its gate into `~/Code/hermes-agent/.worktrees/epic-gate`). Their old paths are symlinks, swapped in by atomic rename.
- `AGENTS.md` and `scripts/check-host-tooling` are tracked. The check is silent with exit 0 when clean, and names every problem when the overlay is missing.
- Each staged diff passed gitleaks. The 197 unrelated overlay entries were left alone.
- Verified through the symlinks:
  - `worktree-guard`: `../x` exits 2 with the fix first; `.worktrees/x` exits 0.
  - `bd-spec-check`: in a folder with both `.beads` and `openspec/`, a close without a spec exits 2 and one with a spec exits 0.
  - `hermes-wt status` exits 0, and both shell scripts parse.
- The obsolete `worktrees: {projects_root, worktrees_root}` keys were removed from `config.yaml` by the parent session.
- Not a change, noted: `~/Code/hermes-agent` has no repo-local `.beads`, so `bd-spec-check` doesn't apply there. It didn't before the split either.

## 3. Ryder's decisions

- [ ] 3.1 Where `~/.claude/CLAUDE.md` and `~/.codex/AGENTS.md` are versioned (overlay or a dotfiles repo), then do it.
- [ ] 3.2 Off-machine copy of `~/Code/hermes-agent` (GitHub push, another remote, or Time Machine fixed).
- [ ] 3.3 Push the overlay repo to `ryderdavid/hermes-local-overlay`, or not.
