# Spec Delta

## Purpose

Hermes creates git worktrees for a repository only inside that repository's `.worktrees` folder,
through one helper, so worktrees never collect in projects roots, sibling folders or the live
install.

## ADDED Requirements

### Requirement: Worktrees live in the repository's .worktrees folder
Every git worktree Hermes creates SHALL be at `<repo>/.worktrees/<name>`, where `<repo>` is the checkout the request was made from (`git rev-parse --show-toplevel`). The checkout that owns it SHALL be used instead when that checkout itself sits directly in a `.worktrees` folder. `<name>` SHALL be a single folder name.

#### Scenario: hermes -w from a canonical checkout
- **WHEN** `hermes -w` runs in `~/Code/proj`
- **THEN** the tree is created at `~/Code/proj/.worktrees/<name>`

#### Scenario: A canonical checkout that is a linked worktree
- **WHEN** a tree is created from `~/Code/hermes-agent`, which is a git worktree of `~/.hermes/hermes-agent`
- **THEN** it is created at `~/Code/hermes-agent/.worktrees/<name>` and nothing is created under `~/.hermes/hermes-agent/.worktrees`

#### Scenario: No nesting
- **WHEN** a tree is created from inside `~/Code/proj/.worktrees/a`
- **THEN** it is created at `~/Code/proj/.worktrees/<name>`, not inside `a`

#### Scenario: Dashboard new worktree
- **WHEN** the dashboard's new-worktree action runs for a checkout, with a new or an existing branch
- **THEN** the tree is created in that checkout's `.worktrees` folder, and `.worktrees/` is in that checkout's `.gitignore`

#### Scenario: Invalid name
- **WHEN** a requested name is empty, `.`, `..` or contains a path separator
- **THEN** no path is returned and the request fails

### Requirement: One helper builds every worktree path
Hermes code SHALL build worktree locations only through `hermes_cli/worktree_paths.py`. No other module, except folder skip-lists, SHALL spell the `.worktrees` folder name. A test SHALL fail when one does.

#### Scenario: A new site builds the path itself
- **WHEN** a module outside the allowed list contains the literal `".worktrees"`
- **THEN** `test_no_code_outside_the_helper_builds_a_worktrees_path` fails and names the file and line

### Requirement: Clean-up and resume follow the same folder
The pruner, sweep, gc, cron worktree maintenance and TUI resume SHALL find Hermes trees in the folder the helper gives for a registered repository. Trees recorded before this change, at `<repo>/.worktrees/<name>`, SHALL still be recognised.

#### Scenario: Resume of a recorded tree
- **WHEN** a resumed session's working folder is a missing tree that the launcher recorded at `<repo>/.worktrees/<name>`
- **THEN** the tree is recreated at that path

### Requirement: Epic-run checkouts live in the repository
Epic-run attempt checkouts SHALL be created at `<repo>/.worktrees/run-<run-id>-<folder>`. The pruner and sweep SHALL never reap them. Snapshots and attempt folders SHALL stay in `run_artifacts_root`. A run SHALL be refused, with a clear reason, when the repository is not inside a writable folder the Docker VM shares.

#### Scenario: A run checkout is made
- **WHEN** a run card's attempt starts
- **THEN** its checkout is at `<repo>/.worktrees/run-<run-id>-<folder>`, and the run-worker container can read and write it

### Requirement: Hermes ships the worktree guard
Hermes SHALL ship a guard, `hermes_cli/worktree_guard.py`, that uses the rule in `hermes_cli/worktree_paths.py`. It SHALL run fast as `<venv>/bin/python -I -m hermes_cli.worktree_guard`, and also as `hermes worktree guard`. It SHALL accept Claude Code (`Bash`) and Hermes (`terminal`) hook payloads.

#### Scenario: Both hook formats
- **WHEN** the guard receives a Claude Code `Bash` payload with `cwd`, or a Hermes `terminal` payload with `tool_input.workdir` (else `extra.terminal_cwd`, else `cwd`)
- **THEN** it judges the command from that folder, and a folder outside any git checkout passes

### Requirement: Agent shell commands follow the rule
Hermes's terminal tool SHALL refuse, as built-in code, a `git worktree add` or `git worktree move` whose target is outside `<repo>/.worktrees/`, with the allowed path at the start of its message. The check SHALL be on by default and SHALL be turned off by `worktrees.guard_shell_commands: false`.

#### Scenario: Stray worktree from a chat
- **WHEN** an agent in a Hermes chat runs `git worktree add ~/Code/foo` from `~/Code/proj`
- **THEN** the command is blocked, and the message names `~/Code/proj/.worktrees/<name>`

#### Scenario: Turned off
- **WHEN** `worktrees.guard_shell_commands` is `false` in config.yaml
- **THEN** the terminal tool runs `git worktree add ../x` without the check
