# Tasks

## 1. Config and host-side signer

- [ ] 1.1 Add the `apk_signing` config section (optional `apksigner` path, `apps` map of package → `key_properties`) with defaults and validation in `hermes_cli/config.py`; locate `apksigner` and `aapt2` in the newest SDK build-tools when unset
- [ ] 1.2 Add `agent/apk_signer.py`: read package and version with `aapt2`, parse `key.properties` (relative `storeFile` against its own folder), sign a copy in a gateway-owned temp folder with passwords passed by file descriptor, verify signature and certificate digest, move to `<name>-signed.apk`
- [ ] 1.3 Map every failure to the fixed reasons in the spec; scrub keystore path, alias and passwords from anything logged; run `apksigner` with a minimal environment
- [ ] 1.4 Add the JSON-lines ledger under `HERMES_HOME/apk-signing/` with a file lock: last signed version code per package, pinned certificate digest per package, append on success only

## 2. Tool, approval and scope

- [ ] 2.1 Add `tools/apk_signing_tool.py` and register `sign_apk`, offered only when at least one app is configured
- [ ] 2.2 Check the input path with the session's scope (project roots or session scratch, links resolved) before reading the file
- [ ] 2.3 Run allow-list and version checks before approval; ask through `request_tool_approval` with a per-request rule key, once-only, card showing package, version, size, session and re-sign; fail closed when unattended
- [ ] 2.4 Return package, version, output path, APK SHA-256, certificate SHA-256 and the re-sign flag; nothing else

## 3. Tests

- [ ] 3.1 Unit tests with a throwaway keystore made by `keytool` in a temp folder: sign and verify, wrong password, changed key (pin mismatch), unknown package, downgrade, re-sign, denied approval leaves the ledger unchanged
- [ ] 3.2 Secrecy test: across every failure path, assert the tool result, raised errors and captured logs contain no keystore path, alias or password
- [ ] 3.3 Scope tests: paths outside the project, under `~/.hermes`, and through an escaping link are refused before any read; an unattended (cron) request is refused
- [ ] 3.4 End-to-end on macOS (skipped elsewhere): a confined project session builds nothing but signs a prepared unsigned APK through the tool, and cannot read `key.properties` from its terminal

## 4. Rollout

- [ ] 4.1 Add the `apk_signing` section for hermes-compose and hermes-material to `~/.hermes/config.yaml`; record the pinned signer digest (`e0d6ddb5…`)
- [ ] 4.2 Tell chats to use `sign_apk` for release builds (the Android release skill and hermes-compose's agent instructions)
- [ ] 4.3 Deploy with `~/Code/handoffs/epic-runner-live-deploy.sh` after Ryder's OK, then sign one real hermes-compose build from a project chat and compare its signer digest
