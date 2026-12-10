## 1. Scratch for every scoped session (hermes-agent-1hi)

- [x] 1.1 Lazily allocate session scratch for any scope on first file or terminal use
- [x] 1.2 Confined terminal commands get TMPDIR/TMP/TEMP/HERMES_SCRATCH_DIR = session scratch (and the shell snapshot no longer re-exports a stale TMPDIR over it)
- [x] 1.3 Refusals for Hermes-state paths name the session scratch

## 2. Tell the agent (hermes-agent-1hi)

- [x] 2.1 The system prompt's scratch line names the session scratch for scoped sessions
- [x] 2.2 Skills that name ~/.hermes/cache/scratch point at the session scratch directory: done for the owner's local skills (android-ime-development, hermes-android-fork-release, hermes-android-chat-rendering). Bundled and optional skills (about 40 files, upstream content) are left as they are: the prompt line and the refusal hint steer scoped sessions, and rewriting them is an upstream-wide change

## 4. Other refusals found in live chats (hermes-agent-1hi)

- [x] 4.1 Skills, ~/.hermes/tools and ~/.hermes/node readable (not writable) in confined shells and file reads
- [x] 4.2 JAVA_HOME set to a visible JDK when the inherited one is missing or hidden
- [x] 4.3 ANDROID_USER_HOME in the project's sandbox cache; ~/.android stays denied
- [x] 4.4 A hidden recorded working directory falls back to the project folder

## 3. Verify (hermes-agent-1hi)

- [x] 3.1 Unit tests for allocation, refusal text, prompt line and terminal env
- [ ] 3.2 End-to-end: a project-mode session's real write_file, search and terminal tool calls (mktemp, Gradle-style temp use) succeed in scratch under the real Seatbelt sandbox, and a write under ~/.hermes is refused with the hint; plus skills, rg, the hidden-cwd case and a real Gradle assembleDebug of hermes-compose in the sandbox
- [ ] 3.3 After deploy, a live project chat writes a temporary file without a refusal
