# Design

## Context

`build_macos_seatbelt_profile` (`agent/session_scope_confinement.py`) denies the user's home folder, `HERMES_HOME` and discovery roots, then allows the project roots and session scratch read-write and a hard-coded tuple of home-relative folders read-only (`.local/share/uv`, `.local/bin`, `.cargo/bin`, `.pyenv`, `.nvm`, `.venvs`, and since `2986f1d5` `.gitconfig`, `.config/git`, `.dolt`). The bubblewrap path on Linux binds only `/usr`, `/bin`, `/lib`, the project roots and scratch, with none of those toolchain folders. Confined shells inherit the gateway's environment with `HOME` unchanged, so tools look for their caches under the real home and are denied. The sandbox exists to keep one project's chat out of other projects, Hermes state and the owner's secrets (`project-access-control`). Its original design already allows "required runtime resources". This change makes that set declarable.

## Goals / Non-Goals

**Goals:**
- One place, the profile config, to grant read-only toolchains, with defaults that make common builds work on first try.
- Writable tool state that never needs a grant into the user's own home caches and never crosses projects.
- A hard floor that configuration cannot lower.
- The same behavior on macOS Seatbelt and Linux bubblewrap.

**Non-Goals:**
- Signed release builds inside confined execution. Signing stays in the owner's release flow outside the sandbox.
- Docker and remote backends (they keep their mount allowlist), and network policy.
- Sharing or pre-seeding caches from the user's own `~/.gradle`, `~/.npm` or similar.

## Decisions

### D1. Keep deny-by-default and add a declared allowlist
Alternatives:
- **Read almost anything, deny a list.** This is how general coding-agent sandboxes usually work. It was rejected because a deny list fails open for any credential nobody listed (for example `~/.npmrc` tokens, `~/.m2/settings.xml`, browser profiles), and because the fence between projects is this sandbox's purpose.
- **A container per build.** Rejected for now. On macOS it means a VM with slow bind-mount I/O, an image to maintain, and awkward USB/adb and Apple tooling. The container backend remains available for remote use.

### D2. Config shape: defaults plus additions
```yaml
terminal:
  sandbox:
    toolchain_roots: [<defaults>]   # read-only; shipped defaults, replaceable
    extra_toolchain_roots: []       # owner additions, kept across upgrades
```
Entries accept `~` and absolute paths. Each entry is canonicalized with `realpath`, which Seatbelt requires, and granted only if it exists. Defaults: today's tuple; `~/Library/Android/sdk` (macOS) or `~/Android/Sdk` (Linux); `$ANDROID_HOME` / `$ANDROID_SDK_ROOT` when set; `~/Library/Java/JavaVirtualMachines` and `~/.sdkman/candidates`. Toolchains outside the home folder (`/opt/homebrew`, `/Applications`, `/usr/local`) are already readable because only home and Hermes paths are denied. A separate `extra_` key lets new defaults ship without erasing the owner's additions.

### D3. Per-project tool cache outside both project and Hermes home
Location: `~/Library/Caches/hermes-sandbox/<profile>/<project_id>/` on macOS, `${XDG_CACHE_HOME:-~/.cache}/hermes-sandbox/<profile>/<project_id>/` on Linux. It is created mode 0700 on first confined command. Projectless sessions use `<session scratch>/.tool-cache/`. Alternatives:
- **Inside the project** (`.hermes-cache/`): rejected because it pollutes the repository, `git status` and project size.
- **Under `HERMES_HOME`**: rejected because that tree is denied and treated as `hermes_internal` everywhere.
- **One cache shared by all projects**: rejected because a shared writable folder is a channel between projects (write in A, read in B), which `project-access-control` forbids. The cost is a dependency download per project.

### D4. Cache environment for confined shells
Confined shells always get `GRADLE_USER_HOME`, `npm_config_cache`, `PIP_CACHE_DIR`, `UV_CACHE_DIR`, `CARGO_HOME`, `GOMODCACHE`, `GOCACHE` and `XDG_CACHE_HOME`, each pointing at a subfolder of the D3 cache. These override inherited values, because an inherited value points where the confined shell cannot write. Unconfined shells are unchanged. Moving `GRADLE_USER_HOME` and `CARGO_HOME` also hides the owner's `gradle.properties` and Cargo credentials from agents, which is intended.

### D5. Never-grant floor checked at resolution
The floor covers: `HERMES_HOME`; every project root other than the session's own; discovery roots; `~/.ssh`; `~/.gnupg`; `~/.aws`; `~/.config/gcloud`; `~/.azure`; `~/.config/gh`; `~/.docker`; `~/.kube`; `~/Library/Keychains`; `~/.android`; `~/.netrc`; `~/.npmrc`; `~/.pypirc`. A configured entry is refused if it equals, lies inside or contains any floor path. So `~` and `~/Library` are refused outright. Each refusal is logged once per profile and listed by `hermes doctor`. The Seatbelt profile also emits explicit `deny` rules for the floor after the allows, so a later allow can never re-open it (Seatbelt applies the last matching rule).

### D6. Linux parity
bubblewrap gets `--ro-bind` for each resolved toolchain root, `--bind` for the cache folder, and `--setenv` for the D4 variables, so a build behaves the same on both hosts.

### D7. Profile scope
The toolchain list and cache path are resolved from the session's owning profile (`gateway/AGENTS.md` § Profile scope). They are never read from launch-profile globals.

### D8. Toolchains reached through symlinks
Found while building hermes-material in the sandbox: `~/Library/Android/sdk` is a link to an external drive. Granting only the canonical target is not enough. Gradle opens files through the link path, and Java's `toRealPath` stats every component of that path. So for each symlink met while resolving a granted entry, the Seatbelt profile allows `file-read-metadata` on the link and on each directory above it. That covers stat only, never directory listings or contents. bubblewrap recreates the link with `--symlink` beside the bound target.

## Risks / Trade-offs

- [First build in each project re-downloads dependencies, and per-project Gradle caches can reach gigabytes] → Document it. `hermes doctor` reports the cache size per project. Deleting a project's cache folder is safe.
- [Each project starts its own Gradle daemon because `GRADLE_USER_HOME` differs] → Daemons stop on Gradle's idle timeout. Documented.
- [Android Gradle plugin may try to write into the read-only SDK (licenses, missing packages)] → The build fails with Gradle's own message. The owner installs packages through Android Studio. Documented.
- [An owner may add a folder that holds tokens (`~/.m2`, a custom config dir)] → The floor covers the common credential files. The docs warn that toolchain entries are readable by every confined chat in the profile.
- [Seatbelt last-match semantics] → Floor denies are emitted last. A real-execution test proves that a floor path inside an allowed entry stays denied.

## Migration Plan

Ship with defaults that are a superset of today's hard-coded tuple, so no confined command loses access. Deploy with `epic-runner-live-deploy.sh`. Roll back with the script's recorded rollback point. Existing confined chats pick up the new profile on their next command. No data migration.
