# Tasks

Bead: `hermes-agent-jwq`.

## 1. Core backport and vendoring

- [x] 1.1 Backport the upstream core listed in `design.md` ("Backports").
- [x] 1.2 Vendor the plugin at `006253fa6f` with LICENSE and NOTICE; register only `google-ai-ultra`.
- [x] 1.3 Switch `google_ai_ultra.enabled` (default false); client id not embedded.

## 2. Gateway surface

- [x] 2.1 `google_ai_ultra` block in `gemini.routes.get`.
- [x] 2.2 `gemini.ultra.signin.start`, `gemini.ultra.signin.complete`, `gemini.ultra.signout`, with contracts and generated files.
- [x] 2.3 Dashboard mirror under `/api/gemini/ultra/...`.
- [x] 2.4 `model/options` row; per-session selection; no fall-through to OpenRouter.

## 3. Tests (offline, fakes, isolated HERMES_HOME)

- [x] 3.1 Ported plugin tests: `tests/plugins/model_providers/test_google_ai_ultra_plugin.py`.
- [x] 3.2 Fork tests: `tests/plugins/model_providers/test_google_ai_ultra_fork.py`, `tests/hermes_cli/test_google_ai_ultra.py`, `tests/tui_gateway/test_gemini_ultra_methods.py`.
- [x] 3.3 Route B, Antigravity, solstice, PKCE, inventory and contract tests still pass.

## 4. Owner (not done by the agent)

- [ ] 4.1 Decide: proposal, "Owner decision needed" (a, b or c).
- [ ] 4.2 If (a): merge `feat/google-ai-ultra` into `local/epic-runner` (merge commit), deploy with `~/Code/handoffs/epic-runner-live-deploy.sh <sha>`, then on the gateway host `hermes config set google_ai_ultra.enabled true` and restart the gateway.
- [ ] 4.3 Sign in: in the app's Gemini settings, or `hermes auth add google-ai-ultra --no-browser` on the host. Check `hermes auth status google-ai-ultra` and that `gemini.routes.get` shows the email.
- [ ] 4.4 Device check (`needs-device-check`): send one message on each of the four models; set each thinking level once; confirm the title/summary task used Flash-Lite; sign out without revoke, sign in, sign out with revoke and confirm the grant is gone at https://myaccount.google.com/connections.
- [ ] 4.5 Confirm the sign-in survives a gateway restart and an access-token refresh (wait an hour, send a message).
