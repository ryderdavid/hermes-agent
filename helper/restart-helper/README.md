# Hermes restart helper

A small launchd-supervised daemon that restarts the production gateway and/or dashboard
**on request from the agent**, from outside the gateway's process tree.

The gateway refuses lifecycle commands issued from inside itself
(`tools/terminal_tool_guards.py::gateway_lifecycle_block`, backed by
`cron/lifecycle_guard.py`). The block is deliberate and cannot be bypassed with `force`: if the
gateway restarts itself, the command dies partway and launchd's KeepAlive can turn that into a
restart loop. This helper is a separate LaunchAgent, so the guard does not apply to it. The agent
writes a request file, and the helper checks it, restarts the service, confirms it came back and
records what happened. The guard is unchanged.

Stdlib-only Python 3.9+, so it runs under `/usr/bin/python3` even while the Hermes environment is
being rebuilt. Nothing in Hermes imports it.

## How it works

```
agent (inside gateway)                       ai.hermes.restart-helper (LaunchAgent)
──────────────────────                       ─────────────────────────────────────
request-restart --target gateway   ──►  <HERMES_HOME>/restart-helper/requests/<id>.json
                                           │  polled every 1 s
                                           ▼
                                        intake → schema → dedupe → freshness → rate limit
                                        → checkout guard → restart → verify
                                           │
request-restart --status <id>     ◄──  results/<id>.json   +   audit.jsonl (append-only)
```

| File | Role |
|---|---|
| `request-restart` | Agent-side client: writes the request, `--wait` for the result, `--status <id>` |
| `restart_helper_protocol.py` | Request schema, spool layout, atomic JSON writes (shared) |
| `restart_helper_daemon.py` | The daemon loop and every admission rule |
| `restart_helper_services.py` | The only code that builds commands or probes services |
| `restart_helper_config.py` | Daemon config (`config.json`), validated at startup |
| `restart_helper_install.py`, `install.sh` | Render plist + config; print the `launchctl` line |
| `ai.hermes.restart-helper.plist.template` | LaunchAgent template |

State lives in `<HERMES_HOME>/restart-helper/` (mode 0700): `requests/`, `results/`,
`quarantine/`, `audit.jsonl`, `state.json` (rate-limit timestamps), `config.json` (0600),
`daemon.lock`. Logs: `<HERMES_HOME>/logs/restart-helper.log` and `restart-helper.error.log`.

### Request

```json
{"version": 1, "id": "<8-64 of [A-Za-z0-9_-]>", "target": "gateway|dashboard|both",
 "created_at": 1796200000.0, "reason": "deployed v0.23.0-you.4", "requested_by": "agent",
 "expected_sha": "<optional 40-hex>", "expected_ref": "<optional branch or tag>"}
```

The client writes `.<id>.tmp` with `O_EXCL` and mode 0600, then hard-links it to `<id>.json`, so
the daemon never sees a half-written file and an existing request is never overwritten.

### What the daemon does with each request

1. **Intake.** The entry must be a regular file (a symlink is removed and rejected, other file
   types are quarantined), owned by the helper's uid, not group- or world-writable, and at most
   4 KiB. The request file is deleted after reading.
2. **Schema.** Exactly the keys above, with strict types. The `id` must match the file name.
3. **Dedupe.** If a result already exists for the `id`, the request is logged as `duplicate` and
   the existing result is left alone.
4. **Freshness.** Rejected as `stale` if older than `max_request_age_seconds` (300), or as
   `clock_skew` if more than 60 s in the future.
5. **Rate limit.** Rejected as `cooldown` within `min_interval_seconds` (30) of the last
   executed request, or as `rate_limited` once `max_per_hour` (6) is reached. Only executed
   requests count, and the timestamps survive helper restarts.
6. **Checkout guard** (on `checkout`, default `<HERMES_HOME>/hermes-agent`). Rejected as
   `dirty_tree` if tracked files are modified (`require_clean_tree`), as `sha_mismatch` if
   `expected_sha` is not `HEAD`, or as `ref_mismatch` if `expected_ref` is neither the current
   branch nor a tag on `HEAD`. The ref is compared in Python and is never passed to git.
7. **Restart**, gateway first, then dashboard. Commands are fixed argv lists with no shell and a
   clean environment (`HOME`, `HERMES_HOME`, `PATH`, `LANG`):
   - gateway: `<hermes_bin> gateway restart`, Hermes's own drain-first restart, which waits for
     active turns before restarting;
   - dashboard: `/bin/launchctl kickstart -k gui/<uid>/<dashboard_label>`.
   If the gateway step fails, the dashboard step is `skipped`.
8. **Verify.** A step succeeds only when a **new** PID is up and the health probe passes before
   the deadline (`gateway_timeout_seconds` 900, which covers the drain;
   `dashboard_timeout_seconds` 90):
   - gateway: PID from `<HERMES_HOME>/gateway.pid`, and `GET http://127.0.0.1:<gateway_port>/health`
     returns 200;
   - dashboard: PID from `launchctl print`, and `GET <dashboard>/api/status` returns any non-5xx
     status (the auth gate may answer 401). The dashboard URL comes from `dashboard_url` in the
     config, else the `--host/--port` in the dashboard's LaunchAgent plist, else the last
     `Dashboard binding to <host>` line in `logs/gui.log`, else `127.0.0.1:9119`.

Result states: `accepted` → `running` → `succeeded` | `failed` | `timed_out`, or `rejected` with
a `reason` (`invalid_request`, `bad_owner`, `bad_permissions`, `not_regular_file`, `too_large`,
`stale`, `clock_skew`, `cooldown`, `rate_limited`, `dirty_tree`, `sha_mismatch`, `ref_mismatch`,
`checkout_unavailable`, `duplicate`). Every transition rewrites `results/<id>.json` atomically
and appends a line to `audit.jsonl`. The daemon writes these files itself, so the record is
complete even when the gateway restart kills the client that asked for it.

## Threat model

- **The boundary:** request content is data, never code. Nothing from a request ends up in a
  command line. The helper can only perform two fixed actions, on services named in its own
  config, and the rate limits cap how many times per hour it will do so.
- **Who can submit:** only processes running as the same user. The spool is 0700 and request
  files must be owned by the helper's uid and not group- or world-writable. There is no network
  listener.
- **Out of scope:** stopping the agent from abusing its own user account. The agent runs as the
  same user, so it could already edit `config.json`, the plist, or `~/.zshrc`. The helper reads
  its config only at startup, so a changed config does nothing until the user restarts the
  helper. The aim is to make the safe path easy and loop-proof, not to sandbox the agent.
- **Loop prevention:** a request is counted toward the rate limit *before* the restart runs, so
  a helper that dies mid-restart still respects the limits. A result left `running` by an
  interrupted helper is finalized as `failed` (`helper_interrupted`) on the next start, never
  retried.
- **Single instance:** an exclusive `flock` on `daemon.lock`. A second copy exits with code 75.

## Install

From a real terminal (not from inside Hermes), on the production Mac:

```bash
cd ~/.hermes/hermes-agent          # or any checkout containing helper/restart-helper
helper/restart-helper/install.sh --dry-run     # show what would be written
helper/restart-helper/install.sh               # write plist + config, print the next command
launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/ai.hermes.restart-helper.plist
helper/restart-helper/install.sh status
```

Options: `--hermes-home`, `--python` (default `/usr/bin/python3`), `--hermes-bin` (default
`<HERMES_HOME>/hermes-agent/.hermes/bin/hermes`), `--checkout`, `--gateway-port` (8642),
`--dashboard-label` (`ai.hermes.dashboard`), `--dashboard-url`, `--rewrite-config`.

Running it again is safe: the plist is rewritten only when it changes, and an existing
`config.json` is kept unless you pass `--rewrite-config`. After changing the config or moving the
checkout, reload with `launchctl bootout gui/$(id -u)/ai.hermes.restart-helper` followed by the
`bootstrap` line. The plist holds the helper's own script path, so install from a checkout that
stays put; the production clone is the natural choice.

`install.sh` never runs `launchctl bootstrap` itself. From inside the gateway that would be
blocked, and loading a persistent job should be a deliberate step by a person anyway.

## Usage (agent side)

```bash
python3 helper/restart-helper/request-restart --target gateway --reason "deployed v0.23.0-you.4" --wait
python3 helper/restart-helper/request-restart --target both --expected-ref release --wait
python3 helper/restart-helper/request-restart --status <id>
```

Exit codes: 0 = submitted (without `--wait`) or succeeded; 1 = rejected, failed or timed out;
2 = bad arguments; 3 = no final result yet. A gateway restart usually ends the turn that asked
for it, so after reconnecting, read the outcome with `--status <id>` or from
`<HERMES_HOME>/restart-helper/results/<id>.json`. Restart **between sessions** where possible
(`docs/FORK.md`).

## Failure modes

| Symptom | Meaning / action |
|---|---|
| Result stays absent | The helper is not running: run `install.sh status` and read `logs/restart-helper.error.log` |
| Daemon exits 78 at start | `config.json` is missing, invalid or group/world-writable; rerun `install.sh --rewrite-config` |
| `rejected: cooldown` / `rate_limited` | Wait `retry_after_seconds`; the limits are working as intended |
| `rejected: dirty_tree` | The production checkout has local edits; resolve them first (see `docs/FORK.md`) |
| `rejected: sha_mismatch` / `ref_mismatch` | The checkout is not at the pinned release; deploy first, or fix the pin |
| `failed` (gateway) | `steps[0].command.output_tail` has the `hermes gateway restart` output; the dashboard was skipped |
| `timed_out` | No new healthy PID before the deadline; check `logs/gateway*.log` and `/health` by hand |
| `failed: helper_interrupted` | The helper restarted mid-request; check whether the service actually came back |

## Roll back / uninstall

```bash
launchctl bootout gui/$(id -u)/ai.hermes.restart-helper
helper/restart-helper/install.sh uninstall            # removes the plist, keeps results + audit
helper/restart-helper/install.sh uninstall --purge    # also removes <HERMES_HOME>/restart-helper
```

Hermes itself is untouched; the manual restart procedure in `docs/FORK.md` keeps working.

## Tests

`scripts/run_tests.sh tests/helper/`. The daemon takes an injectable service object, so no test
touches launchd, the gateway or the dashboard. One test checks that the agent-side command and
the client source pass `cron.lifecycle_guard` without any change to the guard.
