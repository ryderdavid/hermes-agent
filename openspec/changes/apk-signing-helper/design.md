# Design

## Context

See proposal.md (Why). Relevant facts:

- Confined sessions reach files through two doors: the file tools, checked by `tools/scope_broker.enforce_path_access`, and the terminal, wrapped in a Seatbelt (macOS) or bwrap (Linux) profile that denies HOME and HERMES_HOME except the project roots, session scratch and toolchain folders. A keystore in `~/Library/Application Support/HermesSigning/` is outside all of them.
- Tool code runs in the gateway process, outside the sandbox. A tool can therefore read the key while the session that called it cannot. That is the property this design uses, and the one to be careful with.
- `tools/approval.request_tool_approval` asks the owner through CLI, gateway cards or a pending queue, and fails closed when nobody can answer. It returns "approved" without asking when the session is in `/yolo`, approvals are `off`, or the turn is unattended.
- `~/.hermes` is a git repository that an hourly job commits and pushes to GitHub. Its secret scan covers text keys, not binary keystores.
- Android SDK build-tools 37.0.0 on the Mac has `aapt2`, `zipalign` and `apksigner`. There is no system Java; Android Studio bundles one at `/Applications/Android Studio.app/Contents/jbr/Contents/Home`.

## Goals / Non-Goals

**Goals:**
- One narrow, auditable path from an unsigned APK to a signed one, for chats and for Terminal.
- Passwords live only in Keychain and, briefly, in gateway memory.

**Non-Goals:**
- Making `./gradlew assembleRelease` sign inside the sandbox.
- A general "run this privileged command" broker.
- Key creation or rotation.

## Decisions

1. **A dedicated tool, not a sandbox exception.** Adding the keystore to the sandbox, or preloading passwords into a chat's shell, puts key material within reach of any confused or prompt-injected model. A tool that takes a path and returns digests keeps the boundary where it is.

2. **Order: checks, then approval, then secrets.** Path check → copy the input into a gateway-owned temp folder → read package and version from the copy with `aapt2` → allow-list and ledger version check → approval → read Keychain → align, sign, verify → move into place. The owner is never asked about a request that would be refused anyway; secrets are read only after a yes. Working on a copy stops the session swapping the file between the checks and the signing.

3. **Refuse rather than auto-approve.** When `request_tool_approval` would bypass the human (`/yolo`, approvals `off`, unattended turn), `sign_apk` refuses before calling it. Signing is the one action where "approvals off" must not mean "sign silently".

4. **Keychain through `security`.** Each key names a Keychain service (for example `hermes-apk-signing.release`). Account `store` holds the keystore password; account `key` holds the key password and may be missing, in which case the store password is used, as Gradle and `apksigner` do. Account `alias` holds the key alias when the config omits it, so the config names nothing about the key. The migration script adds the entries with `-T /usr/bin/security`, so the gateway reads them without a macOS prompt (checked on the Mac with a test service). The gateway runs `security find-generic-password -s <service> -a <account> -w` and keeps the output in memory. 

5. **Passwords reach `apksigner` on stdin.** `apksigner sign --ks-pass stdin --key-pass stdin` reads one line each from standard input. The passwords never appear in argv, the environment or a file. The child runs with a minimal environment (PATH, JAVA_HOME, HOME). Its output is logged at gateway level after the keystore path and alias are scrubbed; a chat sees only a fixed reason.

6. **Where keys may live.** The keystore path must exist, must not be under the Hermes home, and must have no group or other permission bits. Anything else is refused as "signing key unavailable". This keeps the hourly backup from ever committing it and catches a key copied somewhere shared.

7. **Certificate digest.** Each key may set `cert_sha256`. After signing, `apksigner verify --print-certs` must report that digest. With no configured digest, the first signing pins it in the ledger and later signings must match. For Ryder's key it is configured: `e0d6ddb5d4098972dcf88dfd23df5e01552874614762413ee00bb98fa405bb24`.

8. **Alignment.** Gradle's unsigned release output is aligned, but the signer runs `zipalign -P 16 -f 4` on the copy anyway (16 KB page alignment for native libraries), because `apksigner` must sign an aligned file and a hand-made APK may not be.

9. **Config shape.**
   ```yaml
   apk_signing:
     build_tools: ~/Library/Android/sdk/build-tools/37.0.0   # optional; else newest under the SDK
     java_home: /Applications/Android Studio.app/Contents/jbr/Contents/Home   # optional
     keys:
       release:
         keystore: ~/Library/Application Support/HermesSigning/release.keystore
         keychain_service: hermes-apk-signing.release
         cert_sha256: e0d6ddb5…
     apps:
       com.ryderdavid.hermes_you.compose: {key: release}
       com.ryderdavid.hermes_you: {key: release}
   ```
   The config holds no passwords. Sessions never see it.

10. **Ledger** at `HERMES_HOME/apk-signing/ledger.jsonl`, appended under a file lock. Digests only, so the hourly backup may commit it. The temp folder `HERMES_HOME/apk-signing/tmp/` is added to `~/.hermes/.gitignore` so a backup run during a signing never commits an APK.

11. **Terminal command.** `hermes apk sign <apk> [--json]` calls the same signer with origin `terminal` and no approval step, since the owner is running it. It prints package, version, output path and digests.

12. **Migration is a script Ryder runs.** `~/.hermes/scripts/apk-signing-migrate.sh` reads `key.properties`, copies the keystore into the private folder (mode 700 folder, 600 file), and writes the passwords into Keychain through `security -i` on stdin (not argv). It prints nothing secret. Agents write the script but never run it.

## Risks / Trade-offs

- **The gateway process holds passwords briefly.** They live in memory from the Keychain read to the end of `apksigner`. A gateway compromise was already a key compromise, since the gateway runs as the owner.
- **A harmful APK under an allowed package name.** A chat could build one, and signing it makes it installable over the real app. The approval card and the ledger are the controls; approve only builds you asked for. This is the same trust as running the build in Terminal today.
- **Keychain entries made another way.** An entry added without `-T /usr/bin/security` can make macOS prompt; with nobody at the Mac the read times out and signing fails as "signing key unavailable". Re-run the migration script.
- **Version rule vs. intentional rollbacks.** An older version code is refused; for a deliberate rollback, edit the ledger or sign by hand.
