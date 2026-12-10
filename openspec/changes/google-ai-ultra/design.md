# Design

## Context (2026-12-10)

- Fork: `ryderdavid/hermes-agent`, branch `local/epic-runner`, reports v0.23.0. Merge-base with
  upstream `acdc8f1ba6`; upstream fetched as `nous/main` at `b071c23b08` (2026-12-09).
- Official plugin: `https://github.com/NousResearch/hermes-official-plugins`, directory `google`,
  commit `006253fa6fd766b05461b44b28aa613111be701b`, v1.0.2, `requires_hermes: ">=0.23.6"`. It
  registers two profiles: `gemini` (API key) and `google-ai-ultra` (Google account).
- The fork has its own `gemini` plugin (route B: metered, key by 1Password reference, budget) and a
  pre-release `solstice` plugin (alias `solstice-oauth`). Both stay.
- Core must not import a specific plugin (`scripts/boundary_lint.py`).

## Decisions

1. **Vendor as a bundled provider plugin**, `plugins/model-providers/google-ai-ultra/`. Bundled
   provider plugins load by directory and are not version-gated, so `requires_hermes` is handled
   by a written compatibility statement (`NOTICE` in that directory, and the table below), not by
   changing the core version. The fork manifest is `1.0.2+fork.1` with no `requires_hermes`.
2. **Register only `google-ai-ultra`** (alias `google-account`). Upstream's `__init__.py`,
   `api_key.py`, `client.py` are not vendored, so the fork's `gemini` is untouched. The alias
   `solstice` is not taken; it belongs to the fork's own plugin.
3. **Two marked deviations in `account_auth.py`** ("FORK DEVIATION"):
   - `DEFAULT_GOOGLE_DESKTOP_CLIENT_ID = ""`. Upstream hardcodes Nous Research's client id there.
     The fork does not embed it. `fork.py::prime_client_default()` fills the name in memory from
     upstream's own unchanged `fetch_desktop_oauth_config()`, only while the route is on, because
     upstream pairs the Portal's client secret with a stored grant only when the grant's client id
     equals that constant (needed for token refresh). Restoring upstream's three lines reverts it.
   - `_remove_pool_entries()` no longer also empties the `solstice` pool, so signing out of the
     plan cannot delete the fork's separate solstice sign-in.
   `native_adapter.py` gains three lint-waiver comments (no code change). All other vendored
   modules are byte-identical to the pinned commit.
4. **The switch**: `google_ai_ultra.enabled`, default `false`, only the literal `true` counts. The
   profile is always registered (so the route can report `installed: true`), `listed()` hides it
   from pickers while off, and every hook that can reach the network (`add`, refresh, revoke, PKCE
   start, client creation) raises `AuthError(code="google_ai_ultra_off")` first. Status and a local
   sign-out work while off. The off payload reads no credential. The flag is not settable through
   the gateway; the owner sets it with `hermes config set` on the host.
5. **Sign-in over the gateway** (`hermes_cli/google_ai_ultra.py`): `start` calls the profile's
   `start_pkce_login()` (upstream's `PKCELoopbackSession`), which binds `127.0.0.1:<port>` on the
   gateway host and opens no browser, and returns `{auth_url, port, state}`. A background thread
   serves the listener, so a browser on the gateway host finishes by itself. `complete` passes the
   pasted URL to `session.submit_code()`, the same code path as upstream's manual callback paste;
   it checks `state` before any exchange. One sign-in per `HERMES_HOME`; a second `start` cancels
   the first; a session lapses after 600 s. Errors carry a `reason` code and scrubbed text.
6. **Pause**: the plugin's `QuotaCooldownTracker` already blocks all five models after a monthly
   429. The fork additionally writes `{paused_until, reason}` to
   `$HERMES_HOME/google_ai_ultra_pause.json` (no secrets) when Google gives timing, so the gateway
   and dashboard processes and a restart can show it. Without timing nothing is stored.
7. **No provider switch**: backported `hook_declines_fallback` gating. The plugin's verdict for a
   monthly allowance, plan eligibility (402/403) and scope errors is non-retryable with
   `should_fallback=False`: terminal, with the plugin's message. An RPM 429 is retried inside the
   plugin client (twice, honouring `Retry-After`), then by the core loop, still without fallback.
8. **No silent default** (fork-local): `resolve_runtime_provider` refuses a named subscription
   route that has no usable sign-in (`subscription_not_ready()` on the profile) instead of falling
   through to OpenRouter. Upstream falls through; this is stricter on purpose.
9. **Background tasks**: unchanged core. The profile's `default_aux_model` is
   `gemini-flash-lite-latest`, which the auxiliary client uses only when the main provider is
   `google-ai-ultra`. No auxiliary default of the fork changes.
10. **Core reaches the plugin only by duck-typed profile methods** (`subscription_route_state`,
    `subscription_not_ready`, `account_status`, `start_pkce_login`, `disconnect_account`).

## Backports (file <- upstream commit)

| File | From `nous/main` | What |
| --- | --- | --- |
| `agent/gemini_model_family.py` (new) | `231617ea5a` 2026-11-25 | whole file |
| `agent/gemini_urls.py` (new) | `231617ea5a` | whole file |
| `agent/output_budget_timeout.py` (new) | `231617ea5a` | whole file |
| `tools/schema_sanitizer.py` | `231617ea5a` | public name `normalize_type_array` |
| `agent/reasoning_effort.py` | `0eeb0f4adf` 2026-11-20, `16fd059ad8` 2026-11-24 | `GEMINI4_XHIGH_MODELS`, `gemini_top_thinking_level`, `bare_gemini_model_id`, `gemini_thinking_config` |
| `hermes_cli/auth_oauth_pkce_plugin.py` | file as of `e9ded4a591` 2026-12-10 (history: `d5f7a90dee`, `4ee901f99f`, `a5c0bee30a`, `4d9543af08`, `64ec760346`) | whole file: `PKCELoopbackSession`, manual paste, nonce |
| `hermes_cli/oauth_callback_page.py` (new) | `689d8e2624`, `e9ded4a591` 2026-12-10 | whole file; brand images not copied (the code tolerates that) |
| `providers/base.py` | `d5f7a90dee`, `4ee901f99f`, `a5c0bee30a` 2026-12-01 | `PKCESession`, `PKCEStartResult`, `start_pkce_login`, `disconnect_account`, `proactive_refresh_margin_seconds`, `secret_env_vars`, `single_use_refresh_token`, `account_card` type |
| `agent/credential_pool_plugin.py` | `d5f7a90dee` | `_expiry_skew_ms` |
| `agent/turn_api_error.py`, `agent/turn_recovery.py` | `d5f7a90dee` | `hook_declines_fallback` gating |
| `hermes_cli/auth_plugin_providers.py` | `d5f7a90dee`, `9569ced877` | `disconnect` action, `disconnect_refusal` |
| `hermes_cli/auth_commands.py`, `hermes_cli/subcommands/auth.py` | `d5f7a90dee` | `hermes auth disconnect`, `--force-consent`, `logout --sub` |

Declared but not wired on this fork: `secret_env_vars` (upstream strips three token variables from
spawned subprocesses; the plugin never sets them) and `single_use_refresh_token` (profile cloning).

Fork-local core changes (not upstream): `hermes_cli/google_ai_ultra.py`, the `google_ai_ultra`
config default, `hermes_cli/gemini_routes.py`, `hermes_cli/inventory.py`, `hermes_cli/runtime_provider.py`
(decision 8), `hermes_cli/web_routers/gemini.py`, `tui_gateway/methods_gemini.py`,
`tui_gateway/contracts/gemini.py`, `tui_gateway/contracts/config_free_tier_control.py`
(`supported_efforts`, `default_effort`), generated contract files.

## Wire shapes

`gemini.routes.get` -> adds
`google_ai_ultra: {labels:["subscription"], installed, signed_in, email, expires_at, default_model,
models:[{id,label,thinking_levels,default_level}], paused_until, pause_reason, pilot_ends, unavailable_reason}`.

- `expires_at`: when the sign-in grant ends (the refresh token's expiry, else the access token's),
  ISO 8601 UTC. `paused_until`: ISO 8601 UTC.
- `unavailable_reason`: `"off"`, `"not_installed"` or `null`.
- `models` has five entries: the four models plus the alias `gemini-flash-lite-latest`.

`gemini.ultra.signin.start {}` -> `{auth_url, port, state}`.
`gemini.ultra.signin.complete {callback_url}` -> the routes payload.
`gemini.ultra.signout {revoke?: bool = false}` -> the routes payload.

Errors: JSON-RPC code 4002 for `invalid_callback_url`, `state_mismatch`, `no_session`, `expired`;
5410 otherwise (`off`, `not_installed`, `cancelled`, `signin_failed`, `region_unavailable`,
`missing_client_secret`, `desktop_config_unavailable`, `inherited_from_default`); `data.reason`
holds the code. REST: `POST /api/gemini/ultra/signin/start`, `/signin/complete`, `/signout`; status
400, 409 (`no_session`, `expired`), 403 (`off`), 404 (`not_installed`), 502; body
`{detail: {reason, message}}`.

`model/options`: a row `slug: "google-ai-ultra"` with `route_labels`, `model_names`,
`capabilities[id].supported_efforts/default_effort`, `limit` while paused, `pilot_ends`. No row
while off.

## Not verifiable offline

Real Google sign-in, the Portal config route, DPoP-bound refresh, real 429/403 bodies, the real
model ids, and keychain storage on macOS. Steps are in `tasks.md`, section 4.

## Removal

After a rebase onto upstream >= 0.23.6: delete the vendored directory and `fork.py`, install the
official plugin, drop the backports (they arrive with the merge), keep or port the gateway surface.
