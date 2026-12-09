## ADDED Requirements

### Requirement: Every scoped session has a named private scratch
Every session with a scope, project sessions included, SHALL have a private session scratch that its file tools and confined terminal may write, allocated lazily on first use. The agent SHALL be told that path as its scratch directory, confined terminal commands SHALL see it as their temporary directory, and a refusal for a path inside Hermes state SHALL name it as the place to write instead.

#### Scenario: Project chat writes a temporary file
- **WHEN** an agent in a project session writes a file into the scratch directory its prompt names
- **THEN** the write succeeds without a consent card, outside the project's folders

#### Scenario: Temporary directory in the terminal
- **WHEN** a confined terminal command in a project session creates a temporary file through `TMPDIR` (for example `mktemp "$TMPDIR/x.XXXX"` or Python's `tempfile`)
- **THEN** the file is created in the session scratch

#### Scenario: Write aimed at Hermes state
- **WHEN** an agent in a scoped session writes under `~/.hermes` (for example `~/.hermes/cache/scratch`)
- **THEN** the write is refused and the refusal names the session scratch directory to use instead

### Requirement: Confined sessions can read Hermes' skills and tools
A confined session SHALL be able to read, but not write, Hermes' installed skills and the tool binaries Hermes puts on `PATH`, through its file tools and its confined terminal. The rest of Hermes state SHALL stay denied.

#### Scenario: A skill's script and reference files
- **WHEN** an agent in a project session reads an installed skill's files or runs its script
- **THEN** the read and the run succeed, and a write to the skill is refused

### Requirement: Confined shells can build Android projects
A confined terminal SHALL have a readable `JAVA_HOME` when a JDK is installed outside the user's home, and an `ANDROID_USER_HOME` in the project's sandbox cache. The real `~/.android` SHALL stay denied.

#### Scenario: Sandboxed Android build
- **WHEN** an agent in a project session runs a Gradle build of an Android project
- **THEN** Gradle finds a Java runtime and the Android SDK, and Android tool settings go to the project's sandbox cache, not `~/.android`

### Requirement: A hidden working directory falls back to the project
A terminal whose recorded working directory is hidden by the session's sandbox SHALL start its next command in the project folder.

#### Scenario: Working directory left in hidden Hermes state
- **WHEN** an agent's command changes directory into hidden Hermes state
- **THEN** its next command starts in the project folder without `getcwd` errors
