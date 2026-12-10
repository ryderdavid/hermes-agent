# Self-build: `@Hermes fix this` becomes an issue, a dev build, and an owner-approved release

## Why

The owner finds problems while using Hermes: in the Android app, in a dashboard chat, in a
messaging chat. Today the fix path leaves the conversation: open a terminal, describe the problem
again, start an agent, build, install. The context that showed the problem is lost on the way.

Self-build keeps it in the conversation. The owner writes `@Hermes fix this issue I found`. The
gateway captures what the conversation was about, files a Beads issue in the right repository, has
a coding agent work it in its own git worktree until the repository's checks pass, and publishes a
tagged build to a **dev** channel. Nothing reaches the main channel until the owner promotes it,
and the owner can roll either channel back.

## What Changes

- **The tag.** A message that starts with `@Hermes` is a self-build request on every surface. It
  never starts a model turn and never interrupts one. The transcript gets the message and one short
  assistant row (`Filed hc-123 (app). I'll tell you when a dev build is ready.`).
- **Runs.** A durable run record per request with eleven states, kept under the profile home
  (`<HERMES_HOME>/selfbuild/`). Failed and abandoned runs stay listed. A run a restart cut off is
  marked failed (`interrupted`) and can be retried; nothing resumes on its own.
- **Routing and filing.** Target (`app` or `gateway`) from an explicit hint, then keywords, then one
  auxiliary-model call, else a question to the owner. One Beads issue per run, in the target
  repository's own board, labelled `self-build`.
- **Pipeline.** Worktree `<repo>/.worktrees/sb-<bead>` on branch `selfbuild/<bead>`; a worker agent
  (a configurable command, by default a headless `hermes chat`); the runner, not the agent, runs the
  checks, commits, builds, verifies and tags. One repair round when a check fails.
- **Channels.** `dev` and `stable` for the app and for the gateway, each with a current and a
  previous build. An app dev build is a debug APK with the `.dev` package. A gateway dev build runs
  in a separate dev instance (own checkout, profile, ports and launchd jobs).
- **Owner actions.** Promote, rollback, retry, abandon and answer exist only as JSON-RPC methods
  (`selfbuild.*`). None is a model tool.
- **Surfaces.** `selfbuild.run` event to every connected client of the owner; REST for polling and
  for APK bytes; `hermes selfbuild dev-gateway ...` for the dev instance.
- **Off by default.** `selfbuild.enabled: true` in `config.yaml` turns it on.

The wire contract is `docs/self-build-protocol.md`.

## Capabilities

### New Capabilities

- `self-build`: tag recognition, run lifecycle, routing, the build pipeline, dev and stable
  channels, owner-only promote and rollback, events and REST.

## Impact

- New package `gateway/selfbuild/`; new `tui_gateway/methods_selfbuild.py`,
  `tui_gateway/contracts/selfbuild.py`, `hermes_cli/web_routers/selfbuild.py`,
  `hermes_cli/subcommands/selfbuild.py`.
- Call-outs in `gateway/run_inbound.py` (tag check first in `_handle_message`),
  `gateway/session_controls.py` (file a queued viewer message at once),
  `gateway/platforms/api_server.py` (session chats), `gateway/run_startup.py` (watcher),
  `hermes_state_detached_results.py` (one keyed transcript writer).
- New config root `selfbuild`. Generated gateway contract files change.
- Runs `bd`, `git`, Gradle and the Android build tools as child processes on the gateway host. The
  worker agent runs with `--yolo` inside its worktree: this feature is for a single-owner machine.
