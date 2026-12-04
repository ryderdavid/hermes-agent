# Spec Delta

## Purpose

Lets an agent running inside the supervised Hermes gateway ask a separate, launchd-supervised
helper to restart the gateway and/or dashboard safely, with validation, rate limiting, verification
and a durable record of every request, without weakening the gateway's own lifecycle guard.

## ADDED Requirements

### Requirement: Request submission through a private file spool
The client SHALL submit a request by writing one JSON file into `<HERMES_HOME>/restart-helper/requests/` using an exclusive-create temporary file followed by an atomic rename to `<id>.json`, with file mode 0600. The client SHALL create the spool directory with mode 0700 if it is missing. The helper SHALL NOT open any network listener.

#### Scenario: Client writes a request atomically
- **WHEN** the agent runs `request-restart --target gateway --reason "deploy"`
- **THEN** exactly one `<id>.json` file with mode 0600 appears in the spool, no partially written file is ever visible under a `.json` name, and the client prints the request id

#### Scenario: Daemon ignores in-progress temporary files
- **WHEN** the spool contains a dot-prefixed temporary file that has not yet been renamed
- **THEN** the daemon does not read, reject or remove it

### Requirement: Strict request schema
The daemon SHALL accept only a JSON object with `version` 1, an `id` of 8-64 characters from `[A-Za-z0-9_-]` equal to the file stem, a `target` of `gateway`, `dashboard` or `both`, a numeric `created_at`, optional bounded strings `reason` and `requested_by`, optional 40-hex `expected_sha` and optional `expected_ref`. Any other key, type or value SHALL be rejected with a named reason.

#### Scenario: Unknown target is rejected
- **WHEN** a request names `target: "sshd"`
- **THEN** the result state is `rejected` with reason `invalid_request` and no command runs

#### Scenario: Unknown field is rejected
- **WHEN** a request carries an extra key such as `command`
- **THEN** the result state is `rejected` with reason `invalid_request`

#### Scenario: Id must match the filename
- **WHEN** the file `abc12345.json` contains `id: "zzz99999"`
- **THEN** the request is rejected with reason `invalid_request`

### Requirement: Request file ownership and permission checks
The daemon SHALL reject, without parsing its content, any spool entry that is a symlink or not a regular file, is not owned by the daemon's uid, is group- or world-writable, or exceeds 4096 bytes. The daemon SHALL keep the spool and results directories at mode 0700.

#### Scenario: Group-writable request is rejected
- **WHEN** a request file has mode 0664
- **THEN** it is rejected with reason `bad_permissions` and no command runs

#### Scenario: Symlinked request is rejected
- **WHEN** a spool entry is a symlink to another file
- **THEN** it is rejected with reason `not_regular_file` and the link target is not read

### Requirement: Fixed command allowlist
The daemon SHALL only run commands built from its own configuration: the configured `hermes` binary with `gateway restart` for the gateway, and `launchctl kickstart -k gui/<uid>/<dashboard label>` for the dashboard, as argv lists without a shell. No string from a request SHALL become part of any executed command.

#### Scenario: Request text never reaches a command line
- **WHEN** a request's `reason` contains shell metacharacters such as `; rm -rf ~`
- **THEN** the commands run are exactly the configured argv lists and the reason appears only in the result and audit records

### Requirement: Request freshness and deduplication
The daemon SHALL reject a request whose `created_at` is older than the configured maximum age (default 300 seconds) with reason `stale`, or more than 60 seconds in the future with reason `clock_skew`. A request whose id already has a result SHALL be discarded with reason `duplicate` without overwriting the existing result.

#### Scenario: Stale request is rejected
- **WHEN** a request was created 10 minutes ago
- **THEN** it is rejected with reason `stale`

#### Scenario: Replayed id keeps the original result
- **WHEN** a request id that already succeeded is submitted again
- **THEN** no command runs, the existing result file is unchanged, and the audit log records a `duplicate` rejection

### Requirement: Restart rate limiting
The daemon SHALL refuse to execute a request with reason `cooldown` when the previous executed request started less than the configured minimum interval ago (default 30 seconds), and with reason `rate_limited` when the configured hourly maximum (default 6) has been reached. Rejected requests SHALL NOT count toward either limit. Limits SHALL survive a daemon restart.

#### Scenario: Back-to-back requests hit the cooldown
- **WHEN** two valid requests arrive 5 seconds apart
- **THEN** the first executes and the second is rejected with reason `cooldown` and a `retry_after_seconds` value

#### Scenario: Hourly cap
- **WHEN** the hourly maximum of executed requests has been reached
- **THEN** the next valid request is rejected with reason `rate_limited`

### Requirement: Checkout guard
Before executing, the daemon SHALL reject a request with reason `dirty_tree` when the configured checkout has modified tracked files (unless disabled in configuration), with reason `sha_mismatch` when `expected_sha` is given and differs from `HEAD`, and with reason `ref_mismatch` when `expected_ref` names neither the current branch nor a tag pointing at `HEAD`.

#### Scenario: Pinned SHA does not match
- **WHEN** a request pins `expected_sha` to a commit other than the checkout's `HEAD`
- **THEN** it is rejected with reason `sha_mismatch` and the result records the actual `HEAD`

#### Scenario: Dirty tree
- **WHEN** a tracked file in the checkout has uncommitted changes
- **THEN** the request is rejected with reason `dirty_tree`

### Requirement: Ordered drain-first restarts
For `both`, the daemon SHALL restart the gateway first and the dashboard second, and SHALL skip the dashboard when the gateway step does not succeed. The gateway restart SHALL go through the configured `hermes gateway restart`, which drains active work before restarting.

#### Scenario: Gateway failure skips the dashboard
- **WHEN** a `both` request's gateway step fails
- **THEN** the dashboard is not restarted, its step is recorded as `skipped`, and the overall state is `failed`

### Requirement: Post-restart verification
A step SHALL succeed only when, before its deadline, the service reports a PID different from the PID recorded before the restart and its health probe passes: gateway `/health` on the configured port returns 200; the dashboard's `/api/status` answers with any non-5xx HTTP status. Exceeding the deadline SHALL produce `timed_out`.

#### Scenario: Gateway comes back healthy with a new PID
- **WHEN** the gateway restart command exits 0, `gateway.pid` names a new PID and `/health` returns 200
- **THEN** the gateway step and the request are `succeeded` with old and new PIDs recorded

#### Scenario: Gateway never becomes healthy
- **WHEN** `/health` does not return 200 before the gateway deadline
- **THEN** the request state is `timed_out`

### Requirement: Durable results and audit log
The daemon SHALL atomically write `<HERMES_HOME>/restart-helper/results/<id>.json` at every state transition (`accepted`, `running`, then one of `succeeded`, `failed`, `timed_out`, or `rejected` with a reason) and append one JSON line per transition to an append-only audit log. Results SHALL be written by the daemon regardless of whether the requester is still alive.

#### Scenario: Requester dies during the restart
- **WHEN** the requesting process is terminated by the gateway restart it asked for
- **THEN** the result file still reaches a terminal state and can be read later with `request-restart --status <id>`

#### Scenario: Interrupted helper
- **WHEN** the helper itself restarts while a request is `running`
- **THEN** on startup it finalizes that result as `failed` with detail naming the interruption

### Requirement: Single helper instance
The daemon SHALL hold an exclusive lock for its lifetime and exit without processing requests when another instance holds it.

#### Scenario: Second instance exits
- **WHEN** a second daemon starts against the same HERMES_HOME
- **THEN** it exits non-zero without touching the spool

### Requirement: Guard-clean agent-side client
The agent-side command line (`python3 helper/restart-helper/request-restart --target <t> --wait`), the client run directly by path, and the client file as a scanned script SHALL all pass `cron.lifecycle_guard` without modifying the guard.

#### Scenario: Guard does not flag the client
- **WHEN** the lifecycle guard scans the agent-side command line and the client source
- **THEN** neither is reported unsafe

### Requirement: User-run installation
`install.sh` SHALL render the LaunchAgent plist (label `ai.hermes.restart-helper`, KeepAlive, RunAtLoad, explicit HERMES_HOME, logs under `<HERMES_HOME>/logs/`) and the helper config with absolute paths, contain no secrets, be idempotent, support `--dry-run`, `status` and `uninstall`, and print, never run, the `launchctl bootstrap` or `bootout` command.

#### Scenario: Dry run writes nothing
- **WHEN** the user runs `install.sh --dry-run`
- **THEN** the rendered plist and config are printed and no file is created or changed

#### Scenario: Install prints the load command
- **WHEN** the user runs `install.sh`
- **THEN** the plist and config are written and the output ends with the exact `launchctl bootstrap gui/<uid> <plist>` line for the user to run
