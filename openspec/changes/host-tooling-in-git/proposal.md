# Proposal

## Why

Ryder asked on 2026-12-06: "Are all these changes and configs kept to a version control repo?" Only
part of them are.

- **Versioned:** all Hermes code, the OpenSpec changes `in-repo-worktrees`, `separate-live-install`
  and this one, and `docs/FORK.md`. They are in `~/Code/hermes-agent`, but only locally: nothing is
  pushed, and GitHub `origin/main` is from 2026-11-28.
- **Not versioned at all:**
  - `~/Code/handoffs/epic-runner-live-deploy.sh` (it now fetches from `devclone`) and
    `~/Code/handoffs/hermes-split-live-install.sh` (the split and its rollback)
  - `~/.local/bin/worktree-guard`, `worktree-hook`, `hermes-wt` and `bd-spec-check`
  - `~/.claude/CLAUDE.md` and `~/.codex/AGENTS.md`
- **Present but untracked** in Ryder's overlay repo `~/.hermes` (remote
  `ryderdavid/hermes-local-overlay`): `AGENTS.md` and `config.yaml`. `config.yaml` is deliberately
  untracked because it holds keys; the overlay README records settings as `hermes config set` lines
  instead. 198 overlay files are uncommitted or untracked.
- **No off-machine copy.** Since the split, the hermes-agent repository lives only in
  `~/Code/hermes-agent/.git`. Time Machine reported "Failed to mount destination" on 2026-12-06.

The deploy and split scripts now decide how production changes, and the hooks enforce rules. A lost
or silently edited script would go unnoticed.

## What Changes

- **The overlay repo `~/.hermes` becomes the versioned home** for the host tooling that sets up and
  operates Hermes on this Mac. It already exists for "the custom setup needed after a stock Hermes
  install". The tooling goes in `~/.hermes/scripts/`: `epic-runner-live-deploy.sh`,
  `hermes-split-live-install.sh`, `worktree-guard`, `worktree-hook`, `hermes-wt`, `bd-spec-check`.
  The old paths become symlinks, so every hook, doc and habit keeps working.
- **Tracked in the overlay:** `~/.hermes/AGENTS.md`.
- **Settings stay out of git, as the overlay already does.** Non-default settings these changes rely
  on are recorded in `README.local-overlay.md`. Today there are none: the guard is on by default. The
  obsolete `worktrees: {projects_root, worktrees_root}` section at the end of `config.yaml` is
  removed once no reader uses it.
- **A check** (`~/.hermes/scripts/check-host-tooling`) lists any tracked path whose old location is
  not a symlink into the overlay, and any overlay file with uncommitted changes. It prints nothing
  when all is well.
- **Open decisions (Ryder):**
  1. Where `~/.claude/CLAUDE.md` and `~/.codex/AGENTS.md` are versioned: in the overlay repo too, or
     in a separate dotfiles repo.
  2. An off-machine copy of `~/Code/hermes-agent`: push to GitHub (a separate decision, since GitHub
     is far behind), a second remote, or a fixed Time Machine.
  3. Whether to push the overlay repo to its GitHub remote.

## Out of scope

- Versioning `config.yaml` itself, or any secret.
- Committing the 198 existing overlay changes that have nothing to do with this work. They are
  listed for Ryder, not committed.
