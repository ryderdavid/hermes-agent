# Proposal

## Why

On 2026-12-09 Google and Nous Research announced a 30-day pilot (through 2027-01-09): a Google AI
Ultra subscriber can sign in to Hermes Agent with a Google account and use Gemini 4 Hydrogen, Neon
and Carbon and Gemini 3.5 Flash-Lite on the plan's allowance. Upstream ships this as the official
`google` plugin (v1.0.2, needs Hermes >= 0.23.6). This fork reports 0.23.0 and is about 22,000
upstream commits behind (merge-base `acdc8f1ba6`), so the plugin cannot be installed as it is, and
the Hermes app (`hermes-compose`) has a contract for this route that the gateway does not answer yet
(`docs/assist-protocol.md`, "Google AI Ultra plan").

## What Changes

- **The provider `google-ai-ultra` exists on this fork**, vendored from the official plugin at a
  pinned commit, beside the fork's own `gemini` (route B, metered API key), `antigravity` and
  `solstice` providers, none of which change.
- **A small backport of upstream core** that the vendored code imports or relies on. Every file and
  its upstream commit is listed in `design.md`. The core version number is not changed.
- **Gateway surface**: `gemini.routes.get` gains a `google_ai_ultra` block; new methods
  `gemini.ultra.signin.start`, `gemini.ultra.signin.complete`, `gemini.ultra.signout`; the same
  three on the dashboard under `/api/gemini/ultra/...`.
- **Model picker and chat**: the route appears in `model/options` with five model ids, labels and
  per-model thinking levels, and is selectable per session. A monthly-allowance 429 pauses the
  route and never switches provider; an RPM 429 backs off and retries.
- **Off by default**: `google_ai_ultra.enabled` is `false`. While it is false nothing contacts the
  Nous Portal or Google, and the route reports `installed: true`, `unavailable_reason: "off"`.

## Owner decision needed

Upstream's README ("License & Fork Notice") says:

> Open-source forks and redistributions of Hermes Agent need their own Google Cloud client
> registration and must not reuse Nous Research's Client ID. A fork's own client will not receive
> Google AI Ultra plan access unless Google approves it.

This install is a personal fork. The plugin gets its Google client (id and secret) at sign-in time
from the Nous Portal's public `desktop-config` route; that fetch is kept exactly as upstream wrote
it. Whether this fork may use that client is the owner's call, not the agent's. This change does not
decide it and does not work around it: the route ships off, the client id is not in this
repository, and nothing is fetched until the owner turns the route on.

Options:

- **(a) Enable on this fork as it is.** Run `hermes config set google_ai_ultra.enabled true` on the
  gateway host, deploy this branch, sign in from the app. Takes: one deploy and one sign-in. It uses
  Nous Research's client from a fork, which the notice says a fork must not do. Risks (guesses,
  not verified): Google or Nous may refuse or revoke the sign-in, or act against the account.
  A variant that respects the notice: register your own Google Cloud "Desktop" OAuth client and set
  `GOOGLE_OAUTH_CLIENT_ID` / `GOOGLE_OAUTH_CLIENT_SECRET` in the gateway's environment (the plugin
  then never asks the Portal). Per the notice, that client gets no Ultra plan access unless Google
  approves it, so expect sign-in to work and model calls to fail with a plan-eligibility 403.
- **(b) Run a stock upstream Hermes beside this one** as a second gateway, and add it as a server in
  the app. Takes: a second install in its own folder and `HERMES_HOME` (so it shares nothing with
  `~/.hermes`), on its own ports, its own launchd service, `hermes plugins install` of the official
  `google` plugin there, sign-in there, and a server entry in the app. The app must be able to hold
  more than one server (not checked in this change). The fork-only features (route B, Antigravity, epic runner) are
  not on that gateway; only its chats can use the plan. Nothing in this change is needed for (b),
  though the app's `google_ai_ultra` block would then come from upstream's own gateway surface,
  which is not this contract: the app would see `-32601` and hide the route unless upstream ships
  the same methods. That needs a check against upstream before choosing (b).
- **(c) Wait until the fork is rebased onto upstream >= 0.23.6.** Takes: the full upstream merge
  (about 22,000 commits, 19,000 files changed since the merge-base), which is its own project and
  likely outlasts the pilot (ends 2027-01-09). After it the vendored copy and the backports in this
  change are deleted and the official plugin is installed normally. A rebase does not make the fork
  an official install, so the notice still applies; (c) only removes the backport.

Until the owner picks, this change stays merged-but-off (or unmerged); either is safe.

## Impact

- New: `plugins/model-providers/google-ai-ultra/`, `hermes_cli/google_ai_ultra.py`, four files
  copied from upstream, tests.
- Changed core (backports): the plugin PKCE engine, `providers/base.py`, the plugin credential
  pool, turn error handling, `hermes auth` subcommands, reasoning-effort helpers, schema sanitizer.
- Behaviour change for every provider (from the backport): when a provider's own error hook says
  "do not fall back", the turn no longer switches provider. On this fork two hooks return that
  verdict: `google-ai-ultra`, and route B's pre-send refusals (route off, key refused, budget
  reached), which were already terminal.
- Behaviour change (fork-local): a named subscription route with no sign-in is refused instead of
  silently resolving to OpenRouter.
- Out of scope: the full upstream merge; upstream's `gemini` API-key profile; the Hermes app UI.
