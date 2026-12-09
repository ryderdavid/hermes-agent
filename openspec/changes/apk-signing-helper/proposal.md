# Proposal

## Why

Project chats run in a sandbox that may read only their own project (hermes-agent-1hi, `session-project-scope`). An Android release build needs the release keystore and its `key.properties`, which live outside the project and must never reach an agent shell. So a project chat can build only an unsigned APK, and Ryder has to sign it by hand in Terminal. On 2026-12-09 a hermes-compose chat built `3.0.0-compose.9` and stopped at `app-release-unsigned.apk` because the `key.properties` link pointed outside the sandbox. That block is correct. What is missing is a way to get an APK signed without the chat ever touching the key.

## What Changes

- New tool `sign_apk` for confined (project) sessions. The chat passes the path of an unsigned APK inside its project or scratch directory.
- Hermes, outside the sandbox, checks the APK before signing. Its package name must be on a configured allow-list. Its version code must not be lower than the last one Hermes signed for that package.
- Every request needs the user's approval through the existing approval gate. The card shows package, version and size; there is no "always allow". Unattended runs (cron, no user present) fail closed.
- Hermes signs with the key configured for that package (`apksigner`, v2/v3 schemes) and verifies the result: signature and certificate digest must match the configured key.
- The signed APK is written next to the input (`<name>-signed.apk`), inside the chat's own project or scratch. The tool result carries only package, version, output path, APK SHA-256 and certificate SHA-256.
- Key material never enters the chat. Keystore path, alias and passwords stay out of the chat's context, its terminal, tool results and logs, and out of error messages; `apksigner` errors are reduced to a fixed set of reasons.
- New config section `apk_signing` maps each allowed package to its `key.properties` file, plus an optional `apksigner` path. With no section, the tool is not offered.
- Each signing is recorded in a small ledger under `HERMES_HOME` (package, version, APK and certificate digests, session, time). The ledger enforces the version rule and gives Ryder an audit trail.

## Capabilities

### New Capabilities
- `apk-signing`: signing Android release APKs for confined sessions without exposing the key. Covers the request, allow-list and version checks, per-request approval, signing and verification, output placement, the secrecy of key material, and the signing ledger.

### Modified Capabilities
<!-- None: project chats keep their current sandbox; the keystore stays unreadable to them. -->

## Impact

- New: `tools/apk_signing_tool.py` (tool and registration), `agent/apk_signer.py` (host-side checks, signing, verification, ledger).
- Uses: `tools/approval.py` (`request_tool_approval`), `tools/scope_broker.py` (`enforce_path_access` for the input and output paths), `agent/session_scope.py` (project roots and session scratch).
- Config: `hermes_cli/config.py` defaults and validation for `apk_signing`; the user's `~/.hermes/config.yaml` gains the section for hermes-compose (`com.ryderdavid.hermes_you.compose`) and hermes-material.
- Depends on the Android SDK `build-tools` (`apksigner`) and a JDK on the host, both already present on the Mac.
- Skills: `hermes-android-chat-rendering` (or the repo's release notes) should tell chats to call `sign_apk` instead of asking for a Terminal command.
- Out of scope: installing the APK on a device, publishing releases, Play signing, debug builds, and signing anything other than APKs (AABs could come later).
