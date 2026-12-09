# Proposal

## Why

Project chats run in a sandbox that may read only their own project (hermes-agent-1hi, `session-project-scope`). An Android release build needs the release keystore and its passwords, which must never reach an agent shell. So a project chat can build only an unsigned APK, and Ryder has to sign it by hand in Terminal. On 2026-12-09 a hermes-compose chat built `3.0.0-compose.9` and stopped at `app-release-unsigned.apk` because the `key.properties` link pointed outside the sandbox. That block is correct. What is missing is a way to get an APK signed without the chat ever touching the key.

The key's current home is also weak. The passwords sit as plain text in `key.properties` inside the hermes-material folder, which every coding agent working in that repository can read.

## What Changes

- New tool `sign_apk` for project chats. The chat passes the path of an unsigned APK inside its project or scratch folder.
- Hermes, outside the sandbox, checks the APK before signing. Its package name must be on a configured allow-list. Its version code must not be lower than the last one Hermes signed for that package.
- Every request from a chat needs the user's approval on a card showing package, version, size and session. The tool refuses outright while approvals are off, in `/yolo`, or in an unattended run (cron).
- New Terminal command `hermes apk sign <apk>`: the same checks and signer for builds Ryder runs by hand, with no card, because he is the one running it.
- **The key moves out of every repository.** The keystore file lives in a private folder outside any repo and outside `~/.hermes` (whose hourly auto-backup pushes to GitHub), for example `~/Library/Application Support/HermesSigning/`. Its passwords live in the macOS Keychain. Hermes refuses a keystore under `~/.hermes` or readable by other users.
- Hermes signs with the configured key (`apksigner`, after `zipalign`) and verifies the result: the signature, and a certificate digest equal to the one configured for that key.
- The signed APK is written next to the input (`<name>-signed.apk`). The result carries only package, version, output path, APK SHA-256 and certificate SHA-256.
- Key material never reaches a chat: keystore path, alias and passwords stay out of tool results, error text, the chat's terminal and files, and logs. Failures are reported as a fixed set of reasons.
- New config section `apk_signing`: named keys (keystore path, alias, Keychain service, expected certificate digest) and the apps allowed to use each. With no section, the tool is not offered.
- Each signing is recorded in a ledger under `~/.hermes/apk-signing/` (digests only). It enforces the version rule and is an audit trail.
- A one-time migration script, run by Ryder in Terminal, copies the keystore into the private folder and puts the passwords into Keychain, so no agent sees them.

## Capabilities

### New Capabilities
- `apk-signing`: signing Android release APKs without exposing the key. Covers the request, allow-list and version checks, approval, signing and verification, output, where keys may be stored, the secrecy of key material, the Terminal command, and the ledger.

### Modified Capabilities
<!-- None: project chats keep their current sandbox; the keystore stays unreadable to them. -->

## Impact

- New: `agent/apk_signer.py` (checks, Keychain, signing, verification, ledger), `tools/apk_signing_tool.py` (tool), `hermes_cli/subcommands/apk.py` (Terminal command), tests.
- Uses: `tools/approval.py` (`request_tool_approval`), `tools/scope_broker.py` (`enforce_path_access`).
- Config: `~/.hermes/config.yaml` gains the `apk_signing` section for `com.ryderdavid.hermes_you.compose` and `com.ryderdavid.hermes_you`; no secrets in it.
- macOS only (Keychain). Elsewhere the tool is not offered.
- Depends on Android SDK build-tools (`aapt2`, `zipalign`, `apksigner`) and a Java runtime (Android Studio's bundled JDK on the Mac).
- After migration, the Android repos' `key.properties` files can be deleted by Ryder; Gradle then builds unsigned release APKs, which `hermes apk sign` signs.
- Out of scope: installing on a device, publishing releases, Play signing, debug builds, AAB signing, Linux secret stores.
