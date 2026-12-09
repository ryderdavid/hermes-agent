# Spec Delta

## Purpose

Lets a confined session, or the owner in Terminal, get an Android release APK signed with the owner's release key, without the key, its location or its passwords ever reaching a session.

## ADDED Requirements

### Requirement: Signing is requested for an APK the session can reach
A session SHALL request signing by naming one APK file. The file SHALL lie inside a folder the session may already write (its project roots or its session scratch) and SHALL resolve there after links are followed. The gateway SHALL refuse any other path without reading the file. The tool SHALL be offered only on macOS and only when at least one app is configured for signing.

#### Scenario: A project chat names the APK it just built
- **WHEN** a hermes-compose project chat requests signing of `app/build/outputs/apk/release/app-release-unsigned.apk` inside its project
- **THEN** the request proceeds to the app checks

#### Scenario: The path points outside the session's folders
- **WHEN** a session names an APK under another project, under `~/.hermes`, or through a link that leaves its folders
- **THEN** the request is refused and nothing is read or signed

#### Scenario: No app is configured
- **WHEN** the Hermes config has no apps configured for signing
- **THEN** no session is offered the signing tool

### Requirement: Only allow-listed apps at a current version are signed
Before asking for approval the gateway SHALL read the APK's package name and version code. It SHALL refuse a package that is not configured for signing. It SHALL refuse a version code lower than the highest one it has signed for that package. An equal version code SHALL be allowed (a rebuild of the same version) and SHALL be marked as a re-sign on the approval card and in the result.

#### Scenario: An unknown package
- **WHEN** the APK's package is not in the signing config
- **THEN** the request is refused with "package not configured for signing" and no approval is asked

#### Scenario: A downgrade
- **WHEN** the APK's version code is lower than the last version code Hermes signed for that package
- **THEN** the request is refused with "version is older than the last signed version", naming both version codes

#### Scenario: A rebuild of the same version
- **WHEN** the version code equals the last signed version code
- **THEN** the approval card and the result say it is a re-sign of an already signed version

### Requirement: Every signing from a session needs the owner's approval
Each signing request from a session SHALL go through the owner approval gate, showing the package, version name and code, file size, and whether it is a re-sign. An approval SHALL cover only that APK file (by its SHA-256). The tool SHALL refuse, without signing, while approvals are switched off or bypassed for the session, and in any unattended run.

#### Scenario: The owner approves
- **WHEN** the owner approves the card
- **THEN** the APK is signed and verified

#### Scenario: The owner denies or does not answer
- **WHEN** the owner denies, or the approval times out
- **THEN** nothing is signed and the session is told the request was denied

#### Scenario: Approvals are off
- **WHEN** a session in `/yolo`, with approvals switched off, or in a cron job requests signing
- **THEN** the request is refused with "signing needs your approval, which is off for this session" and nothing is signed

### Requirement: The owner can sign from Terminal
The owner SHALL be able to sign an APK with a Terminal command that applies the same allow-list, version, signing, verification and ledger rules, without an approval card.

#### Scenario: A hand-built release
- **WHEN** Ryder runs `hermes apk sign app-release-unsigned.apk` for an allowed package at a new version
- **THEN** `app-release-unsigned-signed.apk` is written next to it and the command prints its package, version and digests

### Requirement: Signing keys are held outside repositories and Hermes home
A configured keystore SHALL be refused if it lies under the Hermes home or is readable or writable by other users. Keystore and key passwords SHALL be read from the macOS Keychain at signing time and SHALL NOT be stored in Hermes config, the ledger or any file Hermes writes.

#### Scenario: Keystore placed under the Hermes home
- **WHEN** a key's keystore path is under `~/.hermes`
- **THEN** signing with that key is refused with "signing key unavailable; check the Hermes signing config", and the gateway log names the reason

#### Scenario: Passwords missing from Keychain
- **WHEN** the Keychain has no entry for the key's service
- **THEN** signing is refused with the same fixed reason and nothing is signed

### Requirement: The signed APK is verified and returned
After signing, the gateway SHALL verify the signature and check the certificate's SHA-256 digest against the key's configured digest, or the digest pinned at its first signing. On success it SHALL write `<name>-signed.apk` next to the input and return package, version, output path, APK SHA-256 and certificate SHA-256. On failure it SHALL leave no signed file behind.

#### Scenario: Successful signing
- **WHEN** signing and verification succeed
- **THEN** `<name>-signed.apk` exists next to the input, and the result carries its SHA-256 and a certificate SHA-256 matching the configured key

#### Scenario: Verification fails
- **WHEN** the signed file does not verify, or its certificate differs from the expected one
- **THEN** no signed file remains and the result is "signature verification failed"

### Requirement: Key material never reaches a session
The keystore file, its path, the key alias and the passwords SHALL NOT appear in anything a session can see: tool results, error text, its terminal, its files, or session logs and transcripts. Failures SHALL be reported to the session as one of a fixed set of reasons. The keystore SHALL stay unreadable to confined sessions.

#### Scenario: The keystore password is wrong
- **WHEN** signing fails because the Keychain password does not open the keystore
- **THEN** the session receives "signing key unavailable; check the Hermes signing config", with no path, alias or password, and the gateway's own log records the cause without secret values

### Requirement: Each signing is recorded
The gateway SHALL record every completed signing in a ledger under the Hermes home: package, version name and code, input and output SHA-256, certificate SHA-256, key name, origin (session or Terminal), and time. The ledger SHALL be the source of the last signed version code. It SHALL hold no key material. Refused and denied requests SHALL NOT change it.

#### Scenario: Two signings of the same app
- **WHEN** version code 9 and then version code 10 of an app are signed
- **THEN** the ledger holds both entries and the last signed version code for that app is 10

#### Scenario: A denied request
- **WHEN** the owner denies a request for version code 11
- **THEN** the last signed version code stays 10
