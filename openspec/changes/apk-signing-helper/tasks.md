# Tasks

## 1. Signer

- [ ] 1.1 `agent/apk_signer.py`: load and validate the `apk_signing` config (keys, apps, optional build-tools and Java paths); locate `aapt2`, `zipalign`, `apksigner` and Java
- [ ] 1.2 Read package name, version code and version name with `aapt2 dump badging` from a gateway-owned copy of the input
- [ ] 1.3 Key checks: keystore exists, not under the Hermes home, no group or other permission bits; passwords from Keychain via `security find-generic-password`
- [ ] 1.4 Align with `zipalign`, sign with `apksigner` (passwords on stdin, minimal environment), verify and compare the certificate digest with the configured or pinned one, move to `<name>-signed.apk`; leave nothing behind on failure
- [ ] 1.5 Map every failure to the fixed reasons; scrub keystore path and alias from logged tool output
- [ ] 1.6 JSON-lines ledger under `HERMES_HOME/apk-signing/` with a file lock: last signed version code and pinned digest per package, appended on success only

## 2. Tool and Terminal command

- [ ] 2.1 `tools/apk_signing_tool.py`: register `sign_apk`, offered only on macOS with at least one app configured
- [ ] 2.2 Check the input and output paths against the session scope before reading anything
- [ ] 2.3 Refuse when approvals are off, bypassed (`/yolo`) or unattended; otherwise ask through `request_tool_approval` with a rule key bound to the APK's SHA-256
- [ ] 2.4 `hermes apk sign <apk> [--json]` in `hermes_cli/subcommands/apk.py`, same signer, origin `terminal`

## 3. Tests

- [ ] 3.1 Signer tests with a throwaway keystore made by `keytool` and a stub Keychain: sign and verify, wrong password, digest mismatch, unknown package, downgrade, re-sign, keystore under the Hermes home, loose permissions
- [ ] 3.2 Secrecy test: across every failure path, the result and captured logs contain no keystore path, alias or password
- [ ] 3.3 Tool tests: path outside scope refused before any read; approvals off or yolo refused; denied approval leaves the ledger unchanged
- [ ] 3.4 Run the gateway's existing test suites that cover tools, toolsets and the CLI parser

## 4. Rollout

- [ ] 4.1 Write `~/.hermes/scripts/apk-signing-migrate.sh` (keystore into the private folder, passwords into Keychain via stdin) and add `apk-signing/tmp/` to `~/.hermes/.gitignore`
- [ ] 4.2 Add the `apk_signing` section for hermes-compose and hermes-material to `~/.hermes/config.yaml`
- [ ] 4.3 Ryder runs the migration script in Terminal; then `hermes apk sign` on one real hermes-compose build, compare the signer digest
- [ ] 4.4 Deploy with `~/Code/handoffs/epic-runner-live-deploy.sh` after Ryder's OK, then sign one build from a project chat
- [ ] 4.5 Tell chats to use `sign_apk` for release builds (hermes-compose's agent instructions and the Android release skill); Ryder may then delete the old `key.properties` files
