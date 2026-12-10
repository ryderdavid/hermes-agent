# Spec Delta

## Purpose

A Google AI Ultra subscriber can sign in on this fork's gateway and chat with the plan's Gemini
models, without changing the fork's other Gemini routes, and only after the owner turns the route on.

## ADDED Requirements

### Requirement: The route is off until the owner turns it on
`google_ai_ultra.enabled` SHALL default to `false`. While it is not the literal `true`, the gateway SHALL NOT contact the Nous Portal or Google for this route, SHALL hide the provider from pickers, and SHALL report `installed: true` and `unavailable_reason: "off"`.

#### Scenario: Fresh install
- **WHEN** `gemini.routes.get` is called on an install with no `google_ai_ultra` setting
- **THEN** `google_ai_ultra.unavailable_reason` is `"off"`, `installed` is true, `signed_in` is false, and no request left the host

#### Scenario: Sign-in while off
- **WHEN** `gemini.ultra.signin.start` is called while the route is off
- **THEN** it fails with `data.reason: "off"` and no request left the host

### Requirement: The Google client is fetched, never embedded
The Google OAuth client id and secret SHALL come from the plugin's own configuration fetch or the owner's environment override at run time. They SHALL NOT be stored in this repository, written to disk by the fork, or logged.

#### Scenario: Client id after a sign-in
- **WHEN** a sign-in completes
- **THEN** no log line and no file the fork wrote outside the credential store contains the client id or secret

### Requirement: The fork's other Gemini routes are unchanged
Registering `google-ai-ultra` SHALL NOT replace or alter the `gemini`, `antigravity` or `solstice` providers, their aliases, or their credentials.

#### Scenario: Provider registry
- **WHEN** providers are discovered
- **THEN** `gemini` is the fork's own profile, `solstice-oauth` resolves to the fork's `solstice`, and the vendored plugin registered only `google-ai-ultra`

#### Scenario: Sign-out
- **WHEN** the plan sign-in is removed, with or without revoke
- **THEN** a `solstice` credential is still present

### Requirement: Routes payload
`gemini.routes.get` SHALL include `google_ai_ultra` with exactly: `labels`, `installed`, `signed_in`, `email`, `expires_at`, `default_model`, `models` (each `id`, `label`, `thinking_levels`, `default_level`), `paused_until`, `pause_reason`, `pilot_ends`, `unavailable_reason`.

#### Scenario: Each state
- **WHEN** the route is off, on and signed out, signed in, or paused
- **THEN** the block has exactly those fields, with `signed_in`, `email`, `paused_until` and `unavailable_reason` matching the state

### Requirement: Sign-in over the gateway
`gemini.ultra.signin.start` SHALL begin a PKCE loopback sign-in on the gateway host without opening a browser and return `{auth_url, port, state}`. `gemini.ultra.signin.complete {callback_url}` SHALL finish it through the plugin's manual-callback path and return the routes payload. A callback whose `state` differs SHALL be refused before any token exchange. A session SHALL lapse server-side, and a second `start` SHALL cancel the first.

#### Scenario: Start then complete
- **WHEN** `start` is called and the browser's redirect URL is passed to `complete`
- **THEN** the routes payload says `signed_in: true` with the account email

#### Scenario: Wrong state
- **WHEN** `complete` receives a URL whose `state` is not the one `start` returned
- **THEN** it fails with `data.reason: "state_mismatch"` and no token request was made

#### Scenario: Timeout and replacement
- **WHEN** a session is older than its limit, or a second `start` was called
- **THEN** completing the old session fails (`expired`, or `state_mismatch` against the new one)

### Requirement: Nothing secret leaves
No result, error message or log line of this route SHALL contain an access token, refresh token, authorization code, PKCE verifier, DPoP key or proof, or the client secret.

#### Scenario: Full sign-in with debug logging
- **WHEN** a sign-in and sign-out run with debug logging on
- **THEN** none of those values appear in any payload or log record

### Requirement: Sign-out
`gemini.ultra.signout {revoke: false}` SHALL remove the local sign-in and return the routes payload. With `revoke: true` it SHALL also revoke the grant at Google. A local sign-out SHALL work while the route is off; revoke SHALL NOT.

#### Scenario: With and without revoke
- **WHEN** sign-out runs with `revoke: false`, then (after a new sign-in) with `revoke: true`
- **THEN** the first sends nothing to Google and the second sends one revoke request

### Requirement: Models and thinking levels
The route SHALL offer `gemini-4-hydrogen`, `gemini-4-neon`, `gemini-4-carbon`, `gemini-3.5-flash-lite` and `gemini-flash-lite-latest` in `model/options` when on, selectable per session. Hydrogen and Neon take low, medium, high, xhigh; Carbon low, medium, high; Flash-Lite minimal, low, medium, high. A level outside a model's set SHALL be clamped to the nearest one it takes.

#### Scenario: Clamp
- **WHEN** `xhigh` is requested for Carbon, or `minimal` for Hydrogen
- **THEN** `high` and `low` are sent

### Requirement: Background work uses Flash-Lite only on this route
Lightweight background tasks SHALL use Flash-Lite when the chosen provider is `google-ai-ultra`. The fork's other auxiliary defaults SHALL NOT change.

#### Scenario: Auxiliary model
- **WHEN** the auxiliary model is looked up for `google-ai-ultra` and for `gemini`
- **THEN** the first is `gemini-flash-lite-latest` and the second is what it was before

### Requirement: Limits never move the chat to another provider
A monthly-allowance 429 SHALL end the turn with Google's message, pause the route (`paused_until`, `pause_reason` when Google gives timing) and SHALL NOT switch provider. An RPM 429 SHALL back off and retry on the same provider. A 402 or 403 plan-eligibility refusal SHALL give a clear message and SHALL NOT switch provider. A route with no usable sign-in SHALL be refused, not resolved to another provider.

#### Scenario: Monthly allowance
- **WHEN** Google answers 429 with the monthly-allowance message and a retry time
- **THEN** the request is not retried, the verdict declines fallback, and the routes payload shows the pause

#### Scenario: RPM
- **WHEN** Google answers 429 "busy" twice and then succeeds
- **THEN** the client waited the times Google gave and returned the answer, with no pause recorded

#### Scenario: Not signed in
- **WHEN** a session selects `google-ai-ultra` with no sign-in
- **THEN** the switch fails with a message saying how to sign in
