# Tasks

## 1. Core

- [x] 1.1 Tag parser (`gateway/selfbuild/tag.py`)
- [x] 1.2 Settings with defaults, off by default (`settings.py`)
- [x] 1.3 Durable store: runs, channels, events, builds, logs (`store.py`)
- [x] 1.4 Router: hint, keywords, auxiliary model, question (`router.py`)
- [x] 1.5 Intake: origin, context snapshot, issue body (`intake.py`, `beads.py`)

## 2. Pipeline

- [x] 2.1 Worktree, worker process, budget, cancel (`pipeline.py`, `proc.py`)
- [x] 2.2 Runner-run checks, one repair round, runner commit
- [x] 2.3 App dev build: build, verify package and signature, tag, publish (`publish.py`)
- [x] 2.4 Gateway dev build: deploy to the dev instance, health check, tag, publish
- [x] 2.5 Dev gateway instance and `hermes selfbuild dev-gateway` (`devgateway.py`)

## 3. Owner actions

- [x] 3.1 Answer, abandon, retry (`service.py`)
- [x] 3.2 Dev rollback (swap), stable app rollback (roll forward), stable gateway rollback
- [x] 3.3 Promote app: merge, bump, checks, signed release, tag, publish (`release.py`)
- [x] 3.4 Promote gateway: merge, checks, tag, detached live deploy, finish after restart
- [x] 3.5 Restart recovery: interrupted runs, finished deploys

## 4. Surfaces

- [x] 4.1 Tag check in `_handle_message`, queued viewer messages, API session chats (`chat.py`)
- [x] 4.2 Transcript rows and notices (ready, failed, promoted)
- [x] 4.3 `selfbuild.*` RPC and `selfbuild.run` event with contracts
- [x] 4.4 REST: run list, APK bytes
- [x] 4.5 Startup watcher

## 5. Verification

- [x] 5.1 Unit tests with fake worker, fake build tools, real git, recorded `bd`
- [x] 5.2 Safety invariants: failed build changes no channel; pipeline never reaches main; no model tool
- [ ] 5.3 Install the dev gateway on the host (`hermes selfbuild dev-gateway install`) and run one
      gateway request end to end (owner step; not done by the implementing agent)
- [ ] 5.4 Turn on `selfbuild.enabled` on the live profile and run one app request end to end
