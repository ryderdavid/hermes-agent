# Hermes Agent — ryderdavid fork

This repository (`ryderdavid/hermes-agent`) is a fork of
[`NousResearch/hermes-agent`](https://github.com/NousResearch/hermes-agent).
It carries personal gateway customizations (currently: semantic tool-activity
labels on gateway events for the Android app) while staying rebased on
upstream `main`.

Fork-only gateway features and their wire contracts:

- Coordinator threads (coordinator mode, thread messages, continue, thread
  approvals): [`docs/coordinator-threads.md`](coordinator-threads.md).

## Why a fork

The Android app (`ryderdavid/hermes-android`) renders gateway `tool.*` events
as activity cards. Upstream ships a redacted 80-char `context`/`label` preview
and full `args`; the fork composes a proper semantic label (curated verb +
preview, localized via `display.language`) into the event payloads so clients
can show "Editing …/card.dart" / "Running the test suite" without re-deriving
it. Core-surface changes follow upstream's footprint ladder (AGENTS.md): the
payload change is presentation-only, in `tui_gateway/`.

## Staying current with upstream

`scripts/sync-upstream.sh` mirrors the pattern from `ryderdavid/hermes-android`:

1. `git fetch upstream`, fast-forward local `main` to `upstream/main`,
2. rebase the work branch onto it,
3. run a smoke test subset (`python -m pytest tests/ -q -k "tool_progress or session_history or display"`),
4. on rebase conflict: stop and file a bead (`bd create`) describing the
   conflict so the integration is tracked, never force-pushed over.

Nothing is pushed unless `--push` is given.

Run it via the slash command in `commands/sync-upstream.md` (symlink or copy
that file into `~/.hermes/commands/` once), or directly:

```bash
scripts/sync-upstream.sh                 # sync current work branch
scripts/sync-upstream.sh --branch feat/x --push
```

## Update contract with the Android app

The gateway advertises `version` in `session.info`
(`tui_gateway/server.py::_session_info`). Stamping the fork name and release
there, so the app can show a "gateway update available" banner, is planned
and not yet implemented (app-side bead `hmy-41b`).

## Releases

The fork is released from `main` with tags of the form
`v<upstream version>-you.<n>` (for example `v0.23.0-you.1`), the same
scheme as `ryderdavid/hermes-android`. `<upstream version>` is the upstream
release the fork is based on (`git describe --tags --match 'v[0-9]*'`).
Upstream's own tags never use the `-you.` suffix.

To release:

1. Merge the work branch into `main` with a merge commit. Do not squash.
2. Run `scripts/run_tests.sh` and `ruff check ./`. If
   `tui_gateway/contracts/` changed, run
   `scripts/gen_gateway_contracts.py --check` too.
3. Write notes in `docs/releases/v<version>.md`, including which
   `hermes-android` release it works with.
4. Tag `v<version>` on `main`, push the branch and the tag, and publish a
   GitHub release on this fork with the notes.

Tag every build that goes into production, so there is always a last
working release to return to.

## Running the fork in production

Production on the Mac Studio runs from a clone at `~/.hermes/hermes-agent`
under launchd (`ai.hermes.gateway`, `ai.hermes.dashboard`,
`ai.hermes.autoupdate`). The clone sits on a local branch named `release`
that points at a release tag. It follows releases, not `main` and not a work
branch.

`release` is deliberately not `main`. The nightly `hermes update` job treats
any other branch as parked and, with `updates.auto_switch_parked_branch:
false` in `config.yaml`, skips the code update. So nothing reaches
production until someone moves `release`. (The job reports "code update
SKIPPED" and exits 1 every night; that is expected.)

Restart **between sessions**: a restart ends any turn that is running.

### Repository layout on the Mac Studio (since 2026-12-06)

Development and production are separate git repositories (OpenSpec change
`separate-live-install`):

- `~/Code/hermes-agent` (branch `local/epic-runner`) owns the repository and
  every hermes-agent worktree. Work happens here, in `.worktrees/<name>`.
- `~/.hermes/hermes-agent` is a standalone clone that only receives deploys.
  Its remotes are `devclone` (= `~/Code/hermes-agent`) and `origin`. Never
  develop or run `git worktree` there.

Deploys go through `~/Code/handoffs/epic-runner-live-deploy.sh <sha>`. It
fetches `<sha>` from `devclone`, checks it out on a `local/deploy-*` branch
(parked for `hermes update`), restarts both `ai.hermes.gateway` and
`ai.hermes.dashboard`, health-checks, and rolls back on failure. To roll back
by hand, deploy the previous SHA the same way.

The split was made by `~/Code/handoffs/hermes-split-live-install.sh`. Its
backup and `--rollback` are described in
`openspec/changes/separate-live-install/design.md`.

### Deploy a release

```bash
cd ~/.hermes/hermes-agent
git status --short                      # must print nothing
git fetch origin --tags
git merge --ff-only v<version>          # on branch release
# if dependencies changed: ./.hermes/bin/hermes pm install (see below)
launchctl kickstart -k gui/$(id -u)/ai.hermes.gateway
launchctl kickstart -k gui/$(id -u)/ai.hermes.dashboard
curl -s http://127.0.0.1:8642/health    # expect "status": "ok"
```

If `pyproject.toml` or `uv.lock` changed between the two tags, sync the
production environment after the merge and before the restart:

```bash
./.hermes/bin/hermes pm install
./.hermes/bin/hermes pm doctor          # every line should be ✓ or n/a
```

First used for `v0.23.0-you.2`, which added one dependency. The release
notes say when a release needs this.

### Roll back to the last working release

```bash
cd ~/.hermes/hermes-agent
git switch -C release v<last good version>
launchctl kickstart -k gui/$(id -u)/ai.hermes.gateway
launchctl kickstart -k gui/$(id -u)/ai.hermes.dashboard
```

`release` exists only in the production clone, so moving it backwards
rewrites nothing that was pushed. Session data in `~/.hermes` is not
touched by either procedure. A release that changes the state database
schema must say so in its notes, with its own downgrade step.

### Agent-requested restarts (restart helper)

The gateway refuses lifecycle commands from inside itself (no `force`
override), so an agent cannot run the `launchctl kickstart` lines above.
The optional restart helper in
[`helper/restart-helper/`](../helper/restart-helper/README.md) is a
separate LaunchAgent (`ai.hermes.restart-helper`). The agent writes a
request with
`python3 helper/restart-helper/request-restart --target gateway|dashboard|both --wait`,
and the helper validates it, rate-limits it, checks that the checkout is
clean (and at the pinned SHA or ref, if one was given), drains and
restarts the gateway with `hermes gateway restart`, then the dashboard,
checks each one came back with a new PID and a passing health probe,
and writes the result to `<HERMES_HOME>/restart-helper/results/<id>.json`.

Install it once from a real terminal with
`helper/restart-helper/install.sh` followed by the `launchctl bootstrap`
line it prints. Remove it with `launchctl bootout
gui/$(id -u)/ai.hermes.restart-helper` and `install.sh uninstall`. The
manual procedure above keeps working either way.

### Beads closes name their OpenSpec spec

OpenSpec owns requirements; Beads owns coordination. In a repository that has both `.beads` and
`openspec/`, a Beads close says which spec the work belongs to: its reason contains
`spec: <change or requirement>`, or `spec: none - <why>` for work with no behaviour change (builds,
research, docs). OpenSpec change `spec-linked-bead-closes`.

- **Epic runs** write it themselves: the close reason ends with `spec: <change>`, the run's OpenSpec
  change folder (`hermes_cli/kanban_run_release.py`).
- **Agents' terminal commands** are checked by `~/.local/bin/bd-spec-check`, the same script Claude
  Code runs as a PreToolUse hook. It refuses a `bd close` without the note and tells the agent what
  to add. Register it in `~/.hermes/config.yaml`:

  ```yaml
  hooks:
    pre_tool_call:
      - matcher: terminal
        command: ~/.local/bin/bd-spec-check
        timeout: 10
  ```

  The first run asks for shell-hook consent. Hook payloads carry `extra.terminal_cwd` (the folder
  the terminal command runs in), which the checker uses to find the repository.
