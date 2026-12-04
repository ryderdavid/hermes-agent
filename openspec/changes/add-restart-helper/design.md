# Design

## Context

- The guard (`cron/lifecycle_guard.py::scan_gateway_lifecycle`) runs only when the caller is the
  supervised gateway itself (`tools/process_registry.py::_is_supervised_gateway_process`). It reads
  scripts a command executes by path or through a shell (`_references_at`), so a client run as
  `helper/restart-helper/request-restart` is scanned as shell text; one run as `python3 <path>` is
  not read at all. Both forms must pass.
- Production (`docs/FORK.md`) runs `ai.hermes.gateway` and `ai.hermes.dashboard` LaunchAgents from
  `~/.hermes/hermes-agent` on branch `release`. The dashboard plist carries `--host <tailnet ip>
  --port 9119`; the gateway's API server listens on 8642 unless configured otherwise.
- `hermes gateway restart`, run from outside the gateway, drains active work and restarts through
  launchd. It is the drain-first path for the gateway.

## Goals / Non-Goals

**Goals:** a narrow, file-based request channel; a daemon that can do nothing but restart two
named services with fixed argv; loop prevention; verifiable outcomes that survive the requester
dying.

**Non-Goals:** deploying code (fetch/merge stays manual or a separate step); restarting other
profiles or arbitrary services; Linux/systemd support; sandboxing the agent from its own uid (see
Risks); a Hermes tool or skill; changing the guard.

## Decisions

1. **Out-of-tree stdlib Python under `helper/restart-helper/`.** The helper must keep working when
   the Hermes venv is mid-rebuild or broken, so it imports nothing from Hermes and runs under the
   system `/usr/bin/python3` (3.9+). Alternative considered: a `hermes` subcommand — rejected, it
   would run inside the very environment being restarted and add core surface.
2. **File spool + polling (1 s), no socket.** A directory with 0700 permissions gives uid-scoped
   access control for free, survives helper restarts, and needs no auth protocol. Alternatives:
   Unix socket (needs a protocol and liveness of the helper at submit time), HTTP on loopback
   (reachable by any local process; rejected).
3. **Atomic submit.** The client writes `.<id>.tmp` with `O_CREAT|O_EXCL`, mode 0600, fsyncs, then
   hard-links it to `<id>.json` (a link, unlike a rename, never clobbers an existing request) and
   removes the temp name. The daemon only considers non-dot `*.json` names, so it never sees a
   partial file. After handling, the daemon unlinks the request; the result file is the record.
4. **Module split.**
   - `restart_helper_protocol.py`: paths, schema validation, atomic JSON write, terminal states.
     Shared by client and daemon; contains no lifecycle-shaped text.
   - `restart_helper_daemon.py`: the loop, spool intake (lstat/owner/mode/size), dedupe, freshness,
     rate limiting (persisted in `state.json`), checkout guard, step orchestration, result/audit
     writing, startup recovery, single-instance `flock`.
   - `restart_helper_services.py`: the only module that builds commands (`LaunchdServices`):
     restart argv, PID probes (`gateway.pid`; `launchctl print` for the dashboard), HTTP health
     probes, git probes, dashboard URL discovery.
   - `restart_helper_config.py`: the daemon-owned config file and its validation.
   - `restart_helper_install.py` behind `install.sh`: plist/config rendering, status, uninstall.
   - `request-restart`: client CLI (submit, `--wait`, `--status <id>`).
   The daemon takes a `services` object (restart/pid/health/checkout) so tests inject a fake.
5. **Configuration is the daemon's, not the request's.** `install.sh` writes
   `<HERMES_HOME>/restart-helper/config.json` (0600) with absolute `hermes_bin`, `checkout`,
   `git_bin`, `launchctl_bin`, dashboard label, gateway port and the limits. The daemon reads it at
   startup and refuses to start on missing/invalid values or a group/world-writable config.
6. **Checkout pin without passing request text to git.** `expected_sha` is compared to
   `git rev-parse HEAD`; `expected_ref` is compared in Python against `git symbolic-ref --short
   HEAD` and `git tag --points-at HEAD`. The request string is never an argv element.
7. **Verification.** Record the old PID before the restart, run the command with a timeout, then
   poll (1 s) until `new_pid not in (None, old_pid)` and the health probe passes, or the per-target
   deadline (gateway 900 s, long enough for `hermes gateway restart`'s drain budget; dashboard
   90 s by default) expires → `timed_out`. Non-zero exit →
   `failed` (with output tail). Dashboard URL: `config.dashboard_url`, else `--host/--port` from the
   dashboard's LaunchAgent plist, else the last `Dashboard binding to <host>` in `logs/gui.log`,
   else `127.0.0.1:9119`. Dashboard "reachable" means any HTTP status below 500 (the auth gate may
   answer 401).
8. **Rate limits count executions, not submissions.** `state.json` keeps timestamps of executed
   requests (pruned to 1 h). Rejections never extend the cooldown, so a flood of bad requests
   cannot starve a good one, and a restart loop is bounded at `max_per_hour`.
9. **Child environment.** Restart commands get `HOME`, `HERMES_HOME`, a fixed `PATH`, `LANG`; no
   inherited `_HERMES_GATEWAY`/supervisor markers, so `hermes gateway restart` sees a plain outside
   caller.
10. **install.sh prints, never loads.** The agent cannot (and must not) run `launchctl bootstrap`
    from inside the gateway; the user runs the printed line from a real terminal. Text such as
    `launchctl bootstrap` only appears inside `printf` arguments, so a guard scan of install.sh run
    by the agent (`--dry-run`, `status`) does not flag it.

## Risks / Trade-offs

- [Same-uid agent can still edit config/plist] → Out of scope by design: the agent already runs as
  the user. The helper's boundary is "no request content is executed, only two fixed actions, and
  loops are bounded"; config changes need a helper restart the user performs. Documented in README.
- [Gateway restart kills the requester's `--wait`] → Results are written by the helper; the client
  supports `--status <id>`; the result is terminal even if no one is waiting.
- [Helper crash mid-request leaves `running`] → Startup recovery finalizes as `failed`
  (`helper_interrupted`).
- [Dashboard URL discovery misses] → Falls back to loopback and records the URL used; a
  connection failure reports `timed_out`, never a silent success.
- [System python3 missing] → `install.sh --python <path>` override; daemon is 3.9-compatible.

## Migration Plan

Install: `helper/restart-helper/install.sh` then the printed `launchctl bootstrap` line. Rollback:
`install.sh uninstall` then the printed `launchctl bootout` line; Hermes itself is untouched and
the manual restart procedure in `docs/FORK.md` keeps working.
