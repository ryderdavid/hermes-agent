## ADDED Requirements

### Requirement: Declared toolchain resources for confined execution
Confined general-purpose execution SHALL be able to read a declared set of toolchain resources outside the project: build tools, SDKs, language runtimes, and the user's git and Dolt identity configuration. The set SHALL come from the owning profile's configuration with documented defaults, and only resources that exist SHALL be granted. Toolchain resources SHALL be read-only to confined execution.

#### Scenario: An Android build in a project chat
- **WHEN** a chat scoped to a project runs that project's Gradle build on a host whose Android SDK is in a default toolchain location
- **THEN** the build can read the SDK and the user's git identity, and any attempt to write into the SDK or the identity files is denied

#### Scenario: The SDK is reached through a link in the home folder
- **WHEN** the configured SDK location is a symbolic link inside the home folder that points to another disk, and a build opens and canonicalizes files through that link
- **THEN** the build reads the SDK through the link, while the folder that holds the link stays unreadable

#### Scenario: The owner adds a toolchain location
- **WHEN** the owner adds an existing folder to the profile's toolchain list and starts a new confined command
- **THEN** that command can read the folder, without a code change or gateway release

### Requirement: Per-project writable tool cache
Confined execution SHALL have one writable tool cache outside the project, owned by Hermes and separate for each project. Standard tool cache settings SHALL point confined processes at it, so builds do not need write access to the user's own caches. Projectless chats SHALL use their session scratch for this purpose. One project's tool cache SHALL NOT be readable or writable from another project's confined execution.

#### Scenario: Gradle needs a writable home
- **WHEN** a confined build starts Gradle with no write access to the user's own Gradle folder
- **THEN** Gradle uses the project's tool cache, completes, and reuses that cache on the next build in the same project

#### Scenario: Two projects build in turn
- **WHEN** a chat in project A writes into its tool cache and a chat in project B then runs a confined command
- **THEN** project B cannot read or modify project A's tool cache

### Requirement: Credential and foreign locations are never granted
Confined execution SHALL NOT be granted Hermes profile state, other projects or discovery roots, SSH and GPG keys, cloud and code-host credentials, keychains, or Android signing and adb keys, whatever the configuration says. A configured toolchain entry that falls inside one of these locations SHALL be refused, and the refusal SHALL be reported to the owner without granting the location.

#### Scenario: A toolchain entry points at SSH keys
- **WHEN** the profile's toolchain list contains the SSH key folder or a folder inside it
- **THEN** confined commands still cannot read it, and the gateway reports the refused entry

#### Scenario: A build looks for a signing key
- **WHEN** a confined release build tries to read the Android signing keystore under the user's Android folder
- **THEN** the read is denied, and signed builds remain possible only outside confined execution
