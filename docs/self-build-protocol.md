# Self-build protocol (gateway <-> clients)

Contract between the gateway (`hermes-agent`) and the Compose app (`hermes-compose`)
for "Hermes improves itself". The same file lives in both repositories at
`docs/self-build-protocol.md`; change both together.

Name: the feature is called **self-build** in code (`selfbuild`), and
**Improvements** in the UI. It is not the older "self-improvement" (skill and memory
review cards), which is unrelated.

## 1. The tag

A message is a self-build request when, after trimming, it **starts with** the
mention `@Hermes` (case-insensitive), followed by end of text, whitespace, `,` or
`:`. A mention anywhere else in the text is ordinary text. Text inside a code fence
never counts.

Optional routing hint as the next word: `app`, `android`, `compose` -> target
`app`; `gateway`, `server`, `agent`, `dashboard` -> target `gateway`. Example:
`@Hermes app: the model picker flickers`.

The gateway recognizes the tag for every surface (app, dashboard, TUI, messaging),
before slash-command dispatch and whether or not the session is busy. A tagged
message never starts a model turn in that session and never interrupts a running
one. The gateway stores the user's message in the transcript, then one short
assistant row acknowledging it (`Filed hc-123 (app). I'll tell you when a dev build
is ready.`), so clients that know nothing of self-build still show what happened.

Clients may also start a run without a tag: `selfbuild.start`.

## 2. Run object

```json
{
  "id": "sb_01HZX...",
  "created_at": 1765400000.0,
  "updated_at": 1765400100.0,
  "state": "working",
  "target": "app",
  "kind": "bug",
  "title": "Model picker flickers when the list reloads",
  "request": "@Hermes the model picker flickers",
  "bead_id": "hc-a1b",
  "origin": {"session_id": "...", "session_title": "Trip planning",
             "platform": "app", "project_name": null},
  "phase_text": "Running unit tests",
  "attempt": 1,
  "build": null,
  "error": null,
  "question": null,
  "actions": ["abandon"]
}
```

`state` is one of:

| state | meaning |
| --- | --- |
| `filing` | context captured, bead being created, target being decided |
| `needs_input` | `question` is set; waits for `selfbuild.answer` |
| `working` | an agent is changing code in its own worktree |
| `checking` | the repository's checks are running |
| `building` | the dev build is being produced / the dev gateway is being started |
| `ready` | a dev build is published; `build` is set |
| `promoting` | the owner asked to promote; release build / live deploy running |
| `promoted` | on the main channel |
| `failed` | `error` is set; nothing was published; the previous build is untouched |
| `abandoned` | stopped by the owner |
| `rolled_back` | its build was the current one and the owner rolled it back |

`target`: `app` | `gateway` | `null` (not decided yet). `kind`: `bug` | `feature` | `idea`.

`build` (set from `ready` on):

```json
{"id": "app-dev-0007", "target": "app", "channel": "dev",
 "version": "3.0.0-compose.16-dev.7", "tag": "dev/hc-a1b-1", "commit": "abc123...",
 "notes": "- The model list keeps its rows while it reloads.",
 "created_at": 1765400900.0,
 "apk": {"sha256": "...", "size": 12345678, "package": "com.ryderdavid.hermes_you.compose.dev"},
 "gateway": null}
```

For `target: "gateway"`, `apk` is null and `gateway` is
`{"url": "https://host:9121", "api_port": 8652, "healthy": true}`.

Dev builds also carry `includes` and `left_out`, each a list of `{"bead_id", "title"}`: the other
fixes waiting on dev that this build was assembled with, and the ones that did not merge or build
with it. Both default to `[]` and are absent on builds made before 2026-12-10. `commit` and `tag`
name the assembled commit; the run's own fix stays on `selfbuild/<bead>` and is what promote
merges. A dev build made again for the same attempt is tagged `dev/<bead>-<attempt>.<build number>`.

`error`: `{"phase": "checking", "summary": "2 unit tests failed", "log_tail": "..."}`.
`question`: `{"text": "Is this about the app or the gateway?", "options": [{"id": "app", "label": "The app"}, {"id": "gateway", "label": "The gateway"}]}`.
`actions`: what the server will accept now, any of `answer`, `abandon`, `retry`,
`promote`, `rollback`. (Install is a client action on `ready` app builds.)

## 3. Channels object

```json
{"app": {"dev": {"current": <build|null>, "previous": <build|null>},
         "stable": {"current": <build|null>, "previous": <build|null>}},
 "gateway": {"dev": {"current": <build|null>, "previous": <build|null>},
             "stable": {"current": <build|null>, "previous": <build|null>}}}
```

`previous` is the last working build before `current`: what a rollback returns to.

## 4. JSON-RPC methods (existing WebSocket, `/api/ws`)

| method | params | result |
| --- | --- | --- |
| `selfbuild.list` | `{limit?: 50, include_closed?: true}` | `{runs: [run], channels, enabled}` newest first; `enabled` is the feature switch |
| `selfbuild.get` | `{id}` | `{run}` |
| `selfbuild.start` | `{text, session_id?, target?}` | `{run}` |
| `selfbuild.answer` | `{id, option_id?, text?}` | `{run}` |
| `selfbuild.abandon` | `{id}` | `{run}` |
| `selfbuild.retry` | `{id}` | `{run}` (new attempt, same bead) |
| `selfbuild.promote` | `{id}` | `{run}` (state `promoting`) |
| `selfbuild.rollback` | `{target, channel}` | `{channels, run?}` |
| `selfbuild.log` | `{id, tail?: 200}` | `{text}` |

Unknown ids answer JSON-RPC error `-32004`. Only the owner may call the mutating
methods; none of them is exposed to the model as a tool.

## 5. Event

`selfbuild.run`, payload `{"run": <run>, "channels": <channels>}`, sent on every
state or phase change to every connected client of the owner. `session_id` on the
envelope is the origin session when there is one, otherwise absent. Clients must
accept it whether or not that session is open.

## 6. REST (dashboard auth, same as other `/api/*`)

- `GET /api/selfbuild/runs?limit=50` -> same body as `selfbuild.list`. For polling
  when no socket is open.
- `GET /api/selfbuild/builds/{build_id}/apk` -> the APK bytes
  (`application/vnd.android.package-archive`), 404 when the build has none.

## 7. Rules both sides rely on

- The agent never publishes to the main channel. `promote` and `rollback` only run
  from an owner call.
- A build is published only after the checks pass and the artifact is verified
  (APK: package name and signature; gateway: health check on the dev instance). A
  failed attempt changes no channel.
- Every published build has a git tag: `dev/<bead>-<attempt>` for dev, the
  repository's release tag for main.
- Dev app builds all carry the same `versionCode`, so any dev build installs over
  any other without a downgrade error; builds are told apart by `version` and
  `build.id`. They install as `com.ryderdavid.hermes_you.compose.dev`, beside the
  main app, signed with the repository's shared debug key.
- Failed and abandoned runs stay in `selfbuild.list`.

## 8. Server notes (added with the gateway implementation)

These narrow or extend the sections above; clients should read them as part of the contract.

- **Failed promote.** When a promote fails, the run is `failed` with
  `error.phase: "promoting"`, `build` still holds the dev build (it is still the dev
  channel's build), and `actions` includes `promote` as well as `retry`: the owner can
  promote the same dev build again without a new agent run. Nothing on the main channel
  changed.
- **Interrupted runs.** A run cut off by a restart is `failed` with
  `error.phase: "interrupted"`.
- **Gateway promote** returns `promoting` and stays there across the live restart; the
  run turns `promoted` or `failed` when the live deploy command has ended. The gateway
  release branch moves only after the live deploy succeeded.
- **Stable app rollback** cannot install an older APK over a newer one, so it rolls
  forward: the promote's merge is reverted and a new version is released. The stable
  channel's `current` is the new release, `previous` the rolled-back one.
  `selfbuild.rollback` returns at once with the run still `promoted`; the run turns
  `rolled_back` when the new release is published. If that release fails, the run stays
  `promoted` with `error` set.
- **Stable gateway rollback** likewise returns at once; the channels swap when the live
  deploy of the previous commit has ended.
- **Errors.** `-32004` unknown run id; `5081` a request the server refuses (wrong state,
  nothing to roll back, feature turned off), with a sentence for the owner in `message`;
  `5080` internal failure; `4000` invalid params (the existing contract check).
- **Feature switch.** With `selfbuild.enabled` false (the default) a tagged message is an
  ordinary message, `selfbuild.start` answers `5081`, and the read methods still work;
  `selfbuild.list` and the REST list carry `enabled: false`.
- **Answering in chat.** While a run from a session is in `needs_input`, a tagged reply
  in that session answers it: `@Hermes app` / `@Hermes gateway` for the target question,
  any tagged text for "What should I fix or build?".
- **Messaging chats while busy.** On a messaging platform a tagged message sent during a
  running turn is handled when the session's queue reaches it (still without a turn and
  without interrupting). In the app, dashboard and TUI the run is filed at once.
