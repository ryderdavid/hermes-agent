# Spec Delta

## Purpose

The host scripts and agent instructions that deploy Hermes and enforce its rules on this Mac are
under version control, with one copy each, and without secrets.

## ADDED Requirements

### Requirement: Host tooling has one versioned copy
`epic-runner-live-deploy.sh`, `hermes-split-live-install.sh`, `worktree-guard`, `worktree-hook`, `hermes-wt` and `bd-spec-check` SHALL be tracked in the overlay repo `~/.hermes` under `scripts/`. Their previous paths SHALL be symlinks to those files.

#### Scenario: A hook still runs from its old path
- **WHEN** Claude Code runs `~/.local/bin/worktree-guard` after the move
- **THEN** it runs the tracked `~/.hermes/scripts/worktree-guard` and behaves as before

#### Scenario: Drift is reported
- **WHEN** `~/.hermes/scripts/check-host-tooling` runs and a listed path is a regular file again, or a tracked script has uncommitted changes
- **THEN** it names each one and exits non-zero; otherwise it prints nothing and exits 0

### Requirement: Hermes agent instructions are tracked
`~/.hermes/AGENTS.md` SHALL be tracked in the overlay repo.

#### Scenario: Rule text changes
- **WHEN** the worktree rule in `~/.hermes/AGENTS.md` is edited
- **THEN** `git -C ~/.hermes status` shows the change

### Requirement: No secrets in version control
`config.yaml`, `.env` and credential files SHALL stay untracked. Settings these changes depend on SHALL be recorded as `hermes config set` lines in `README.local-overlay.md`.

#### Scenario: A commit is checked
- **WHEN** a commit for this change is prepared
- **THEN** its staged diff contains no key, token or password values
