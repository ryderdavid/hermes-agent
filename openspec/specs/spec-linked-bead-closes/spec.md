# spec-linked-bead-closes Specification

## Purpose
Ties finished work in Beads to OpenSpec: a Beads close in a repository that uses OpenSpec says which
spec it belongs to, whether it comes from an epic run or from an agent's terminal.

## Requirements

### Requirement: Epic-run closes name their OpenSpec change
When an epic run closes a Beads issue, the close reason SHALL end with `spec: <change>`, where
`<change>` is the name of the OpenSpec change folder recorded in the run's proposal snapshot.

#### Scenario: Integrated issue closes
- **WHEN** an epic run started from change folder `openspec/changes/thread-composer-tray` closes issue `hmy-1` after integration
- **THEN** the close reason ends with `spec: thread-composer-tray`

### Requirement: Shell hooks know the terminal's folder
For `terminal` tool calls, the shell-hook payload SHALL carry `extra.terminal_cwd`: the folder the command will run in, taken from the call's `workdir` argument or else the session shell's current folder.

#### Scenario: Shell changed folder earlier
- **WHEN** an agent ran `cd ~/Code/app` in one terminal call and then runs `bd close hmy-1` in the next
- **THEN** the `pre_tool_call` payload for the second call has `extra.terminal_cwd` equal to `~/Code/app`

### Requirement: Terminal closes without a spec note are refused
With the checker registered as a `pre_tool_call` hook, a terminal command that closes a Beads issue in a repository holding both `.beads` and `openspec/` SHALL be refused unless its close reason contains `spec: <change or requirement>` or `spec: none - <why>`. The refusal SHALL tell the agent what to add. Commands in other repositories, and `bdg` closes, SHALL run unchanged.

#### Scenario: Close without the note
- **WHEN** an agent runs `bd close hmy-1 --reason "done"` in a repository with an `openspec/` folder
- **THEN** the command does not run and the agent is told to add `spec: <change or requirement>` or `spec: none - <why>`

#### Scenario: Close with the note
- **WHEN** the agent runs `bd close hmy-1 --reason "done; spec: none - build only"`
- **THEN** the command runs

#### Scenario: Repository without OpenSpec
- **WHEN** an agent runs `bd close x-1 --reason "done"` in a repository with no `openspec/` folder
- **THEN** the command runs
