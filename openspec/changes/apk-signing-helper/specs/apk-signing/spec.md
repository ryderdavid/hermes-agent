# Spec Delta

## Purpose

Lets a confined session get an Android release APK signed with the owner's release key, after the owner approves, without the key, its location or its passwords ever reaching the session.

## ADDED Requirements

### Requirement: Signing is requested for an APK the session can reach
A session SHALL request signing by naming one APK file. The file SHALL lie inside a folder the session may already write (its project roots or its session scratch) and SHALL resolve there after links are followed. The gateway SHALL refuse any other path without reading the file. The tool SHALL be offered only when at least one app is configured for signing.

#### Scenario: A project chat names the APK it just built
- **WHEN** a hermes-compose project chat requests signing of `app/build/outputs/apk/release/app-release-unsigned.apk` inside its project
- **THEN** the request proceeds to the app checks

#### Scenario: The path points outside the session's folders
- **WHEN** a session names an APK under another project, under `~/.hermes`, or through a link that leaves its folders
- **THEN** the request is refused with "path outside this session's folders" and nothing is read or signed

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

### Requirement: Every signing needs the owner's approval
Each signing request SHALL go through the owner approval gate used for other risky actions, showing the package, version name and code, file size, the session, and whether it is a re-sign. Approval SHALL apply to that one request only; no "always allow" SHALL be offered. When no owner can answer (an unattended run, or no connected client), the request SHALL fail closed.

#### Scenario: The owner approves
- **WHEN** the owner approves the card
- **THEN** the APK is signed and verified

#### Scenario: The owner denies or does not answer
- **WHEN** the owner denies, or the approval times out
- **THEN** nothing is signed and the session is told the request was denied

#### Scenario: A scheduled job asks for signing
- **WHEN** a cron job or other unattended run requests signing
- **THEN** the request is refused without signing

### Requirement: The signed APK is verified and returned to the session
After signing, the gateway SHALL verify the signature and SHALL check that the signing certificate's SHA-256 digest equals the configured key's certificate digest. On success it SHALL write the signed APK next to the input as `<name>-signed.apk` (replacing a previous file of that name) and SHALL return the package, version name and code, output path, the APK's SHA-256 and the certificate's SHA-256. On any failure it SHALL leave no signed file behind.

#### Scenario: Successful signing
- **WHEN** signing and verification succeed
- **THEN** `<name>-signed.apk` exists next to the input, and the result carries its SHA-256 and a certificate SHA-256 matching the configured key

#### Scenario: Verification fails
- **WHEN** the signed file does not verify, or its certificate differs from the configured one
- **THEN** no signed file remains and the session receives "signature verification failed"

### Requirement: Key material never reaches the session
The keystore file, its path, the key alias and the passwords SHALL NOT appear in anything the session can see: tool results, error text, its terminal, its files, or session logs and transcripts. Failures SHALL be reported to the session as one of a fixed set of reasons. The keystore SHALL stay unreadable to confined sessions, as it is today.

#### Scenario: The keystore password is wrong
- **WHEN** signing fails because the configured password does not open the keystore
- **THEN** the session receives "signing key unavailable; check the Hermes signing config", with no path, alias or password, and the detailed cause goes only to the gateway's own log without secret values

#### Scenario: A chat tries to read the key directly
- **WHEN** a confined session reads the configured `key.properties` or keystore with its file tools or terminal
- **THEN** the read is refused as before this change

### Requirement: Each signing is recorded
The gateway SHALL record every completed signing in a ledger under the Hermes home: package, version name and code, input and output SHA-256, certificate SHA-256, session, and time. The ledger SHALL be the source of the last signed version code. It SHALL hold no key material. Refused and denied requests SHALL NOT change the last signed version.

#### Scenario: Two signings of the same app
- **WHEN** version code 9 and then version code 10 of an app are signed
- **THEN** the ledger holds both entries and the last signed version code for that app is 10

#### Scenario: A denied request
- **WHEN** the owner denies a request for version code 11
- **THEN** the last signed version code stays 10
