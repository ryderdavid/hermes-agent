# Proposal

## Why

The macOS Seatbelt profile that confines a scoped chat's shell denies all of the user's home folder except a hard-coded list of toolchain folders. Every developer tool that keeps files in the home folder (Android SDK, Gradle, Dolt, git, npm, pip, Cargo) therefore fails until someone edits that list in code. On 2026-12-09 this broke Beads and git in agent shells (fixed piecemeal in `2986f1d5`) and then Android builds of hermes-material (SDK and `~/.gradle` unreadable). The sandbox needs one declared way to grant build tools what they need without weakening the cross-project fence.

## What Changes

- Confined shells get **declared read-only toolchain roots**: a profile config list with defaults that cover today's hard-coded folders, the git and Dolt identity files, the Android SDK and common JDK locations. Only entries that exist are granted.
- Confined shells get **one writable tool cache per project**, owned by Hermes and outside the project. Standard tool cache variables (`GRADLE_USER_HOME`, npm, pip, uv, Cargo, Go caches) point into it, so builds never need write access to the user's own caches.
- A **never-grant list** that config cannot override: Hermes home, other projects and discovery roots, `~/.ssh`, `~/.gnupg`, cloud and GitHub credentials, keychains, and `~/.android` (signing and adb keys). Config entries that fall inside it are refused and reported.
- The Linux bubblewrap backend gets the same toolchain and cache grants. Today it binds neither.
- Signed release builds stay outside the sandbox. Nothing here exposes signing keys.

## Capabilities

### New Capabilities

### Modified Capabilities
- `project-access-control`: confined execution may use declared read-only toolchain resources and a per-project writable tool cache; credential and foreign-project locations stay denied regardless of configuration.

## Impact

- `agent/session_scope_confinement.py`: Seatbelt profile and bubblewrap argv built from the resolved toolchain set instead of the hard-coded tuple.
- `tools/scope_broker.py` / `tools/environments/local.py`: confined shells receive the cache environment variables.
- `hermes_cli/config.py`: new `terminal.sandbox` settings with defaults; read per owning profile.
- Tests: `tests/tools/test_session_scope_confinement.py` (real-execution Seatbelt cases).
- Docs: the user guide section on project scope and terminal confinement.
- No API or client change. Disk: first build in each project re-downloads its Gradle and package dependencies into the new cache.
