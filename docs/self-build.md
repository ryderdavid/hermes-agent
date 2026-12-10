# Self-build: ask Hermes to fix or extend itself

Tag Hermes in any chat. It files the issue, makes the change, and puts a build on the **dev
channel** for you to try. Nothing reaches the **main channel** until you promote it.

The wire contract is in [self-build-protocol.md](self-build-protocol.md). The reasons for the
design are in `openspec/changes/self-build/design.md` of each repository.

## Turn it on (once)

1. In `~/.hermes/config.yaml` set:

   ```yaml
   selfbuild:
     enabled: true
   ```

   Then restart the gateway. With the switch off, `@Hermes` is ordinary text and nothing runs.

2. For gateway fixes, install the dev gateway. It is a second instance with its own checkout,
   profile, ports (API 8652, dashboard 9121) and launchd jobs (`ai.hermes.dev.*`):

   ```bash
   hermes selfbuild dev-gateway install
   ```

   App fixes do not need it.

3. In the app, allow "Install unknown apps" for Hermes the first time it asks.

## Report something

Start a message with `@Hermes`:

- `@Hermes, can you fix this issue I found?`
- `@Hermes, we need a feature to cover what we couldn't do here.`
- `@Hermes app: the send button overlaps the keyboard on the cover screen.`
- `@Hermes gateway: retries should back off.`

Rules:

- The tag must be the first thing in the message. `@Hermes` later in a sentence is plain text.
- A word right after the tag picks the repository: `app`, `android` or `compose` for the app;
  `gateway`, `server`, `agent` or `dashboard` for the gateway. Without it Hermes decides from the
  request and the chat, and asks you when it cannot tell.
- A tagged message never starts a model turn and never interrupts one that is running.
- Long-press any message and choose "Report to Hermes…" to start a tagged draft that quotes it.
- The Improvements page has a "New improvement" button for when you are not in a chat.

## What happens next

| Step | You see | Hermes does |
|---|---|---|
| Filing | A chip under your message | Copies the recent turns of the chat into a bead in the right repository (label `self-build`) |
| Needs you | A question on the chip | Waits. Answer on the chip, or with another tagged message |
| Working | "The agent is working" | Changes the code in its own worktree and branch, `selfbuild/<bead>` |
| Checking | "Running checks" | Runs the repository's own checks. One repair round if they fail |
| Building | "Building dev build N" | App: a dev APK. Gateway: deploys to the dev instance and health-checks it |
| Ready | A notification and a filled button | Tags the build `dev/<bead>-<attempt>` and makes it current on dev |

The chip, the Improvements page (More → Improvements) and the notification all show the same
run. The notification says what changed and which bead it was.

## Review, install, promote

- **App build.** Tap **Install** on the notification or the chip. The dev app installs as its own
  app, "Hermes Dev", beside the main one, so the main app keeps working whatever the build does.
  Its About line shows the dev build number and bead.
- **Gateway build.** Tap **Open dev gateway**. The app switches to the dev instance; the live
  gateway is untouched.
- **Promote** moves the build to main. Only you can do this; Hermes has no way to call it.
  - App: merges the branch into `main` with a merge commit, bumps the version, builds and signs
    the release, tags `v…-compose.N`. You approve the signing as usual.
  - Gateway: merges into `local/epic-runner` and runs the live-deploy script for that commit.
- **Abandon** drops a build you do not want. It stays in History.

## More than one fix at a time

Two requests for the same repository are worked one after the other; the second shows
"Waiting for another run on this repository". Each still gets its own bead, branch and dev build.

- **The newest dev build carries every fix that is waiting on dev**, not only its own. Installing
  it never takes an earlier, still unpromoted fix away. Its notes end with "Also in this dev
  build: …".
- **Each fix is still promoted alone.** Promote moves that one fix to main; the others it shared
  a dev build with stay on dev until you promote them.
- **A fix that does not merge with the new one is left out** of that dev build and named in its
  notes ("Not in this dev build"). The same happens when the fixes merge but do not build together.
- **Abandoning a fix takes it out of dev.** If the current dev build carried it, Hermes rebuilds
  dev without it and notifies you again. If it was the only fix on dev, the dev build stays as it
  is until the next one.

## Roll back

One step, from the notification, the chip or the Channels rows on the Improvements page.

- **Dev.** Returns to the previous dev build. Every dev APK has the same version code, so the
  older one installs straight over the newer one.
- **Main.** Rolls forward: Hermes reverts the merge, and releases that as a new version. History
  is never rewritten, and the tag of the last working release stays where it was.

## What keeps it from breaking itself

- A build becomes current on a channel only after the checks pass and the build is verified
  (APK package, version and hash; or the dev gateway's health check). A failed build never
  replaces a working one.
- Every build that reaches a channel is tagged, so there is always a last working release.
- The dev app and the dev gateway run beside the main ones, never in place of them.
- Hermes cannot promote, and the dev gateway cannot start self-build runs of its own.
- Failed, interrupted and abandoned attempts stay listed, with the error and the log, and each
  failure is noted on the bead. **Retry** starts another attempt on the same run.

## When something goes wrong

| You see | Meaning | Do |
|---|---|---|
| "Hermes did not pick this up" | The gateway did not answer in 10 s, or the feature is off | **Send again**; check `selfbuild.enabled` |
| Failed in working | The agent could not start or stopped | Open the run for the log, then **Retry** |
| Failed in checking | Checks still fail after the repair round | Read the log; **Retry**, or fix by hand on `selfbuild/<bead>` |
| "Interrupted by a restart" | The gateway restarted mid-run | **Retry** |
| "Promotion failed" | Merge, release build, signing or deploy failed. Main is unchanged | **Try promoting again** |

From a terminal: `hermes selfbuild list` shows the runs and channels;
`hermes selfbuild dev-gateway status` shows the dev instance.

## Notifications

With the app closed, Hermes checks for news about every 15 minutes. Android decides the
exact moment, so it can be later. To hear at once, pick a way in the app under
**Settings, Notifications, Deliver updates**:

| Choice | How it works | Cost |
|---|---|---|
| **Off** | Only the 15-minute check | News can be late |
| **Stay connected** | The app keeps its connection to the gateway open while closed. The gateway's own event arrives on it | A quiet ongoing notification, and a little battery. No Google code |
| **Firebase** | The gateway asks Google to wake the app. The app then reads the news from the gateway | Needs a Firebase project (below). Google learns that something changed, not what |

The 15-minute check keeps running in every mode, and nothing is told twice.

**Stay connected** is in every build. It comes back by itself after the phone restarts.
It follows the server the app used last. A server reached only through the API server
(no desktop gateway connection) has nothing to keep open; the row says so.

**Firebase** is an optional extension. It is shown only when the app was built with it and
the gateway is set up to send. To add it:

1. In the [Firebase console](https://console.firebase.google.com) create a project.
2. Add two Android apps to it, one per package name:
   `com.ryderdavid.hermes_you.compose` (main) and
   `com.ryderdavid.hermes_you.compose.dev` (dev).
3. Download `google-services.json` (it lists both apps) and put it at
   `app/google-services.json` in the app repository. It is gitignored; do not commit it.
   The next build includes the Firebase module. Without the file a build has no Firebase
   code at all.
4. In the console, under Project settings, Service accounts, generate a private key.
   Give the file to the gateway in `config.yaml`:

   ```yaml
   push:
     fcm:
       service_account: ~/.hermes/secrets/firebase-service-account.json
   ```

5. Restart the gateway, install the new build, and choose **Firebase** in the app.

The app's project and the gateway's must be the same one; the gateway refuses another.
Turning Firebase off removes the phone from the gateway and deletes its token.
The wire contract is `docs/push-protocol.md`.

## Settings

All under `selfbuild` in `config.yaml`; defaults are in `gateway/selfbuild/settings.py`.

- `worker.command`: the agent that makes the change. `{prompt_file}` and `{worktree}` are filled in.
- `repos.app` / `repos.gateway`: path, release branch, checks, build command, environment.
- `max_repair_rounds`: how many times the agent may fix failing checks (default 1).
- `context.turns`: how many recent turns of the chat go into the bead (default 12).
- `dev_gateway`: profile, ports and launchd label of the dev instance.
