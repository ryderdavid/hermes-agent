# Spec Delta

## Purpose

hermes-agent's development repository and the live install are separate git repositories, so
development work can never change production's git data, and production runs only commits that
were deliberately deployed.

## ADDED Requirements

### Requirement: The canonical checkout owns the repository
`~/Code/hermes-agent` SHALL hold hermes-agent's git data in a `.git` folder. Every hermes-agent worktree SHALL be registered with it, and none with the live install.

#### Scenario: Worktree records after the move
- **WHEN** `git -C ~/Code/hermes-agent worktree list --porcelain` runs after the move
- **THEN** it lists every worktree recorded in the pre-move backup, none is marked prunable, and the live install is not among them

### Requirement: The live install is a separate clone
`~/.hermes/hermes-agent` SHALL be a standalone clone whose only source is `~/Code/hermes-agent`. It SHALL keep its Python environment and runtime files through the conversion, and SHALL have no linked worktrees.

#### Scenario: Live install after conversion
- **WHEN** the conversion finishes
- **THEN** `git -C ~/.hermes/hermes-agent rev-parse --git-dir` is `.git`, its HEAD is the SHA that was deployed before the conversion, `git status --short` is empty, and the gateway health check reports ok

### Requirement: Deploys fetch from the repository
`~/Code/handoffs/epic-runner-live-deploy.sh <sha>` SHALL fetch `<sha>` from `~/Code/hermes-agent` into the live clone, check it out, and restart both `ai.hermes.gateway` and `ai.hermes.dashboard`. Rollback SHALL restore the previous SHA the same way.

#### Scenario: Deploy and roll back
- **WHEN** a commit made in `~/Code/hermes-agent` is deployed and then rolled back
- **THEN** the live clone is at that commit after the deploy and at the previous one after the rollback, and both times the gateway health check is ok and the dashboard model picker answers without HTTP 503

### Requirement: Git helpers find the git folder
`clear_stale_git_locks` and `tidy_partial_clone_packs` SHALL resolve the git folder of a checkout whose `.git` is a `gitdir:` file, and SHALL keep working for a `.git` folder.

#### Scenario: Stale lock in a linked worktree's repository
- **WHEN** a stale `index.lock` sits in the git folder that a checkout's `.git` file points to
- **THEN** `clear_stale_git_locks` on that checkout removes it, under the same age and no-running-git rules as for a `.git` folder
