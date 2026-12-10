# Tasks

## 1. Runner close note

- [x] 1.1 `_close_reason` in `hermes_cli/kanban_run_release.py` appends `spec: <change>` from the run's proposal snapshot; verify a test that an epic-run close reason ends with the change name, and that a run whose terms lack a change folder keeps today's note

## 2. Terminal folder in hook payloads

- [x] 2.1 `agent/shell_hooks.py` adds `extra.terminal_cwd` for `terminal` calls (the `workdir` argument, else the session shell's current folder); verify a test with a session whose shell changed folder in an earlier command
- [x] 2.2 Regenerate any affected contracts and run the shell-hook tests and the broad suite (in the git-free copy); note any baseline failures
  Done 2026-12-06: no contracts affected (extra is free-form). Broad suite in the git-free copy: 74274 passed; every failing file also fails on the pre-change tree with scripts/run_tests.sh, except one flaky wecom test that passed on rerun. Pre-existing: docs-drift flags kanban.run_worker.* and /epic on HEAD too.

## 3. Hook and docs

- [x] 3.1 `docs/FORK.md`: the spec-note rule, the checker and how to register it
- [x] 3.2 Test the checker end to end through Hermes's hook runner (`hermes hooks test pre_tool_call` with a terminal `bd close` payload) and verify it blocks without the note and passes with it

## 4. Deploy (Ryder's OK)

- [x] 4.1 Deploy, then add the `pre_tool_call` hook (matcher `terminal`, command `~/.local/bin/bd-spec-check`) to `~/.hermes/config.yaml`, approve it through shell-hook consent, and verify from a Hermes chat that a close without the note is refused with the fix-it message
  Done 2026-12-06: deployed 3aa321a417 (rollback 57afbce0fe); hook added to ~/.hermes/config.yaml and approved by Ryder. `hermes hooks test` blocks without the note (also after a leading cd) and passes with it; a live `hermes chat` turn was refused with the fix-it message. Hermes keeps only 400 characters of a hook message, so the checker's message was shortened to 298 so both options show.
