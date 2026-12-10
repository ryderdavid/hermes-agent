# Proposal

## Why

The terminal guard (`tools/terminal_tool_guards.py::gateway_lifecycle_block`, backed by
`cron/lifecycle_guard.py`) hard-blocks every gateway lifecycle command issued from inside the
supervised gateway process, with no `force` bypass. That guard is correct: a self-restart from
inside the gateway kills the command mid-flight and can turn into a SIGTERM-respawn loop. But it
leaves the agent with no supported way to ask for a restart after deploying a release to the
production clone (`docs/FORK.md` § Running the fork in production); a human has to open a terminal
every time. A separate, launchd-supervised helper outside the gateway process tree can do the
restart safely, because the guard only applies to the gateway process itself.

## What Changes

- New out-of-tree helper under `helper/restart-helper/` (stdlib-only Python, runs under any
  python3 ≥ 3.9), not imported by Hermes and not shipped in the wheel:
  - a daemon run by its own LaunchAgent (`ai.hermes.restart-helper`) that polls a private request
    spool, validates each request, restarts the gateway and/or dashboard with fixed argv, verifies
    the result and records it;
  - a client, `request-restart`, that writes a small JSON request file atomically and can wait for
    and print the result. It contains no text the lifecycle guard flags;
  - `install.sh` (`install` / `status` / `uninstall`, each with `--dry-run`) that renders the plist
    and config with absolute paths and prints the exact `launchctl` command for the user to run from
    a real terminal; it never loads the job itself;
  - `README.md` covering design, threat model, install, usage, failure modes and rollback.
- Tests under `tests/helper/` with an injectable service layer so no test touches real services,
  including a contract test that the agent-side command and client source pass the lifecycle guard.
- `docs/FORK.md` gains a pointer to the helper.
- The lifecycle guard is **not** changed or weakened.

## Capabilities

### New Capabilities

- `service-restart-helper`: an out-of-process, launchd-supervised helper that accepts restart
  requests for the gateway and dashboard through a file spool, validates and rate-limits them,
  performs drain-first restarts with fixed commands, verifies the new processes, and records every
  outcome in per-request result files and an append-only audit log.

### Modified Capabilities

(none)

## Impact

- New files only: `helper/restart-helper/**`, `tests/helper/**`, `openspec/**`, plus a section in
  `docs/FORK.md`. No change to `gateway/`, `tools/`, `cron/` or `hermes_cli/`.
- Runtime state lives under `<HERMES_HOME>/restart-helper/` (spool, results, audit log, state,
  config) and logs under `<HERMES_HOME>/logs/restart-helper*.log`.
- Installing it is a manual, user-run step (`launchctl bootstrap gui/$(id -u) …`); nothing is
  loaded automatically. Uninstalling removes the LaunchAgent and leaves Hermes untouched.
