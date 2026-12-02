# Tasks

## 1. Protocol and client

- [x] 1.1 Add `helper/restart-helper/restart_helper_protocol.py` (paths, schema validation, atomic JSON write, terminal states) and verify schema/atomic-write tests in `tests/helper/test_restart_helper_protocol.py` pass
- [x] 1.2 Add the `request-restart` client (submit, `--wait`, `--status`) and verify a test that it writes exactly one 0600 `<id>.json` and reads results back
- [x] 1.3 Add the guard contract test (`scan_gateway_lifecycle` on the agent command line, direct-path invocation, and `check_gateway_lifecycle(script=<client>)`) and verify it passes against the unmodified guard

## 2. Daemon

- [x] 2.1 Add `restart_helper_daemon.py` intake (lstat/owner/mode/size checks, dot-file skip, id/filename match) and verify permission and symlink reject tests pass
- [x] 2.2 Add freshness, dedupe, rate limiting with persisted state, and the checkout guard; verify stale/duplicate/cooldown/rate-limit/dirty/sha/ref tests pass
- [x] 2.3 Add step orchestration (gateway then dashboard, skip on failure), verification polling, result/audit writing at each transition, startup recovery and the single-instance lock; verify a fake-services end-to-end test of the loop in a temp HERMES_HOME passes

## 3. Real services

- [x] 3.1 Add `restart_helper_services.py` (fixed argv, scrubbed env, PID probes, HTTP probes, git probes, dashboard URL discovery) and verify probe tests against a loopback HTTP server and a temp plist/log pass

## 4. Install and docs

- [x] 4.1 Add the plist template and `install.sh` (`install`/`status`/`uninstall`, `--dry-run`, idempotent, prints launchctl lines only) and verify a test that dry-run writes nothing, install renders a lint-clean plist with no secrets, and the guard does not flag `install.sh --dry-run`
- [x] 4.2 Write `helper/restart-helper/README.md` (how it works, threat model, install, usage, failure modes, rollback) and add a section to `docs/FORK.md`; verify the documented commands match the scripts' flags

## 5. Integration

- [x] 5.1 Run `scripts/run_tests.sh tests/helper/` and `python scripts/check`; fix findings introduced by this change
- [x] 5.2 Sandbox smoke test: start the daemon in a temp HERMES_HOME with a fake `hermes` shim, fake health endpoint and a test-only dashboard label, submit via the client with `--wait`, and capture the result JSON and audit line
- [x] 5.3 Run `openspec validate add-restart-helper --strict`

## Workflow follow-up

- User installs with the printed `launchctl bootstrap` line from a real terminal.
- Archive the change after review and a first real restart.
