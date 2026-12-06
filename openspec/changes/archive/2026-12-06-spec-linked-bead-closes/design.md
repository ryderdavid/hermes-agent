# Design

## Context

- The rule lives in one script, `~/.local/bin/bd-spec-check`, already used by Claude Code. It reads
  hook JSON on stdin (`tool_name` `Bash` or `terminal`, `tool_input.command`, folder hints) and exits
  2 to block, which Hermes shell hooks already honour for `pre_tool_call` (`agent/shell_hooks.py`).
- Repository detection follows `bd`'s own: the nearest folder holding `.beads`, from the command's
  folder after any leading `cd`. The rule applies only when that folder also holds `openspec/`.
  `bdg` (the personal master board) is exempt.

## Decisions

1. **One checker, two harnesses.** Hermes calls the same script rather than re-implementing the
   rule in the gateway, so the two cannot drift. The cost is a dependency on a user-level script;
   when it is missing the hook fails open (Hermes default), and the runner's own close note still
   carries the spec link for epic runs.
2. **Folder hint order:** `tool_input.workdir`, then `extra.terminal_cwd`, then the payload `cwd`.
3. **Block, not warn, for new closes.** Passing is one phrase (`spec: none - build only` is
   enough), and a refused close tells the agent exactly what to add, so blocking costs one retry.
   The backlog of earlier spec-less beads is handled separately (an as-built backfill change in the
   app repository and `/board` flags), not by this check.
4. **Runner note from the snapshot.** The change name is `Path(proposal.snapshot.change_dir).name`,
   recorded at start, so a later rename of the folder does not alter the note.

## Risks

- A command that changes folder in a way the checker cannot follow (a subshell, a variable `cd`)
  may be checked against the wrong repository. The checker errs toward passing: it only blocks when
  it positively finds an OpenSpec repository and a close without the note.
- Live config change: adding the hook edits `~/.hermes/config.yaml`; done at deploy, with consent.
