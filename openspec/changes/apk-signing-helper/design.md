# Design

## Context

See proposal.md (Why). Relevant facts:

- Confined sessions reach files through two doors: the file tools, checked by `tools/scope_broker.enforce_path_access`, and the terminal, wrapped in a Seatbelt (macOS) or bwrap (Linux) profile that denies HOME and HERMES_HOME except the project roots, session scratch and toolchain read-only folders. The keystore is outside all of them.
- Tool code itself runs in the gateway process, outside the sandbox. A tool can therefore read the keystore while the session that called it cannot. That is the property this design uses, and also the one to be careful with.
- `tools/approval.request_tool_approval` already asks the owner through CLI, gateway cards or a pending queue, and fails closed when nobody can answer.
- `key.properties` (the Gradle convention both Android apps use) holds `storeFile`, `storePassword`, `keyAlias` and `keyPassword`.
- `apksigner` (Android SDK build-tools, 36.1.0 and 37.0.0 on the Mac) signs and verifies APKs and prints certificate digests. `aapt2 dump badging` reads package name and version.

## Goals / Non-Goals

**Goals:**
- One narrow, auditable path from an unsigned APK in a project to a signed APK in the same project.
- Secrets handled only inside the gateway process, never written anywhere the session can read.

**Non-Goals:**
- Making `./gradlew assembleRelease` itself sign inside the sandbox.
- A general "run this privileged command" broker.
- Key creation, rotation or storage changes: the existing `key.properties` files stay where they are.

## Decisions

1. **A dedicated tool, not a sandbox exception.** Alternatives: (a) add the keystore to the sandbox's read-only folders for chosen projects; (b) give the chat a signing shell command with the key preloaded in its environment. Both put key material inside the session's reach, and any prompt-injected or confused model could copy it out. A tool that takes only a file path and returns only digests keeps the boundary where it is.

2. **Checks before approval, approval before secrets.** Order: path check → read package and version with `aapt2` (no secrets needed) → allow-list and ledger version check → approval card → load `key.properties` → sign → verify. The owner is never asked about a request that would be refused anyway, and secrets are loaded only after an explicit yes.

3. **Passwords pass to `apksigner` through file descriptors, not argv or env.** `apksigner sign --ks-pass fd:N --key-pass fd:M` reads passwords from pipes the gateway opens. They never appear in `ps`, the process environment, or a temp file. The child runs with a minimal environment (no session variables) and its stdout and stderr are captured, scrubbed of the keystore path and alias, and logged only at the gateway level; the session gets a fixed reason code.

4. **Sign a copy in a gateway-owned temp folder, then move.** The input is copied to a temp folder under HERMES_HOME that the session cannot see; signing and verification happen there; only a verified file is moved to `<name>-signed.apk` next to the input. A failure leaves nothing half-written in the project. The copy also stops the session swapping the file between the checks and the signing (time-of-check to time-of-use).

5. **The certificate digest is pinned per app.** On first use the gateway reads the configured key's certificate SHA-256 and stores it in the ledger alongside the package; later signings must match it. The tool result reports it, so Ryder can compare it with the known release signer (`e0d6ddb5…` for both apps). A changed `key.properties` pointing at a different key is refused until the owner clears the pin.

6. **Config shape.**
   ```yaml
   apk_signing:
     apksigner: ~/Library/Android/sdk/build-tools/37.0.0/apksigner   # optional; else newest build-tools
     apps:
       com.ryderdavid.hermes_you.compose:
         key_properties: ~/Code/hermes-material/key.properties
       com.ryderdavid.hermes_you:
         key_properties: ~/Code/hermes-material/key.properties
   ```
   Paths are read by the gateway only; config is never shown to sessions. A relative `storeFile` in `key.properties` resolves against that file's own folder, as Gradle does from the app module.

7. **Ledger as JSON lines** at `HERMES_HOME/apk-signing/ledger.jsonl`, appended under a file lock. It is simple to audit by eye and to back up (the overlay repo can track it; it holds digests only).

8. **Approval rule key per request.** `request_tool_approval` derives "always allow" keys from its `rule_key`; the tool passes a unique key per request (package, version code, input SHA-256) and marks the card as once-only, so a past approval never signs a different file.

## Risks / Trade-offs

- **The gateway process holds secrets briefly.** The passwords are in gateway memory between approval and the end of `apksigner`. Mitigation: load them only after approval, write them only into the pipes, drop references afterwards. A gateway compromise was already a key compromise, since the gateway runs as the owner.
- **A malicious APK with an allowed package name.** A chat could build a harmful app under the allowed name, and signing it would make it installable over the real one. The approval card (package, version, size, session) and the ledger are the controls; the owner should approve only builds they asked for. This is the same trust as running the build in Terminal today.
- **`aapt2` or `apksigner` missing or a different version.** The tool reports "Android build tools not found" with the config key to set; the Mac has both today.
- **Version rule vs. intentional rollbacks.** Signing an older version code is refused; the owner can sign by hand in Terminal for a deliberate rollback, or clear the ledger entry.
