# Every scoped chat gets a scratch directory it may use (hermes-agent-1hi)

## Why

Project chats had nowhere permitted to put temporary files. Only unscoped and Quick Chat
sessions got a private session scratch; a project session's `scratch_dir` stayed empty. Meanwhile
the system prompt told every agent "Scratch directory: ~/.hermes/cache/scratch … write temporary
files there", and skills and tool examples repeat it. That folder is Hermes state, which the scope
broker hard-denies. Seen 2026-12-09: a hermes-compose project chat's `write_file` to
`~/.hermes/cache/scratch/mockboard/gen.py` was refused (`hermes_internal`), and the agent fell back
to writing into the repository. The existing requirement already promises confinement to "the
approved project resources and session-private scratch"; project sessions never received the
scratch half.

## What changes

- Every session with a `SessionScope` (project mode included) gets its private scratch lazily, on
  its first file or terminal use, not only unscoped and Quick Chat sessions.
- The system prompt's "Scratch directory" line names that session scratch for scoped sessions
  (the path is fixed per session id) instead of `~/.hermes/cache/scratch`.
- Confined terminal commands get `TMPDIR`, `TMP`, `TEMP` and `HERMES_SCRATCH_DIR` pointing at the
  session scratch.
- A refusal for a path inside Hermes state names the session scratch to write to instead.
- Skills that told agents to use `~/.hermes/cache/scratch` point at the session's scratch directory.

Found by replaying every refused tool call from live project chats on 2026-12-09 and re-running
typical agent commands (git, rg, skills, Gradle) in a project session under the real sandbox:

- Installed skills (`~/.hermes/skills`) and the tool binaries Hermes puts on `PATH`
  (`~/.hermes/tools`, `~/.hermes/node`) are readable, never writable, in confined shells and for
  `read_file`/`search_files`. Skills tell the agent to open their `references/` and run their
  `scripts/`; `rg` was "command not found" because its only copy is in `~/.hermes/tools`.
- Confined shells get a `JAVA_HOME` they can read (the Android Studio runtime or a Homebrew JDK)
  when the inherited one is missing or hidden: macOS has only a `/usr/bin/java` stub, so every
  sandboxed Gradle build failed with "Unable to locate a Java Runtime".
- Confined shells get `ANDROID_USER_HOME` in the project's sandbox cache. The real `~/.android`
  stays denied (it holds the owner's debug signing key), so sandboxed debug builds are signed with
  a separate debug key and cannot be installed over a debug build signed with the owner's key.
- When the session's recorded working directory is hidden by the sandbox (after a `cd ~/.hermes/...`),
  the next command starts in the project folder instead of printing `getcwd` errors before every
  command.

## Impact

- `agent/session_scope.py`, `tools/scope_broker.py`, `agent/session_scope_confinement.py`,
  `agent/prompt_builder.py`, `agent/system_prompt.py`, `agent/session_scope_toolchains.py`,
  `tools/environments/local.py`, `tools/environments/base_session_env.py`; tests.
- No change for unscoped CLI runs without a `SessionScope`: they keep `~/.hermes/cache/scratch`.
