# Proposal

## Why

OpenSpec owns requirements and Beads owns coordination, but nothing ties the two together when work
finishes. In the Android app repository, 98 of the 180 beads closed since 2026-11-01 name no OpenSpec
change: their behaviour shipped without ever reaching a spec. Epic runs are already spec-linked (a
run cannot start without an OpenSpec change folder, `hermes_cli/kanban_epic_run_start.py`), but the
close note the runner writes does not say which change, and work done outside epic runs (chat
turns, threads, `delegate_task` workers running `bd close` in the terminal) has no check at all.

Claude Code sessions on this Mac now run `~/.local/bin/bd-spec-check` as a PreToolUse hook: in a
repository with an `openspec/` folder it refuses a `bd close` whose reason lacks
`spec: <change or requirement>` or `spec: none - <why>`. Hermes should enforce the same rule, with
the same checker, so both harnesses agree.

## What Changes

- **Runner close note.** `hermes_cli/kanban_run_release.py::_close_reason` appends
  `spec: <change>`, the name of the run's OpenSpec change folder (the proposal snapshot's
  `change_dir`).
- **Terminal folder in hook payloads.** For `terminal` tool calls, the shell-hook payload
  (`agent/shell_hooks.py`) adds `extra.terminal_cwd`: the folder the command will run in (the
  `workdir` argument, else the session shell's current folder). Today the payload's `cwd` is the
  gateway process's folder, so a repository-aware hook cannot tell which repository a command acts on.
- **The checker as a Hermes hook.** `~/.hermes/config.yaml` gains a `pre_tool_call` hook with
  matcher `terminal` running `~/.local/bin/bd-spec-check` (same script and wire as Claude Code; exit
  2 blocks). Applied at deploy with Ryder's OK; first use goes through the existing shell-hook consent.
- **Docs.** `docs/FORK.md` names the rule and the hook.

Not changed: the approval gate, `bd` itself, and repositories without an `openspec/` folder.

## Impact

- Agents in Hermes get the same refusal and fix-it message as in Claude Code when a close lacks its
  spec note. Epic-run closes pass on their own because the runner writes the note.
- Other shell hooks also see `extra.terminal_cwd` (additive field).
