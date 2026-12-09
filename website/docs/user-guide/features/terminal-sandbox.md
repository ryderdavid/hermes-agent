---
sidebar_position: 9
title: "Terminal Sandbox"
description: "What a project chat's shell can read and write: the project, declared toolchains and a per-project tool cache"
---

# Terminal Sandbox

In a chat bound to a project, the agent's shell runs inside an operating-system sandbox (Seatbelt on macOS, bubblewrap on Linux). It can read and write the project's folders and the chat's private scratch folder. Everything else in your home folder, Hermes's own state and other projects stay closed unless you approve an access request.

Build tools still need a few things outside the project. Two settings cover them.

## Toolchain folders (read-only)

```yaml
terminal:
  sandbox:
    toolchain_roots: [...]        # shipped defaults
    extra_toolchain_roots:        # your additions, kept across upgrades
      - ~/tools/flutter
```

The defaults cover `~/.local/bin`, `~/.local/share/uv`, `~/.cargo/bin`, `~/.pyenv`, `~/.nvm`, `~/.venvs`, your git and Dolt identity (`~/.gitconfig`, `~/.config/git`, `~/.dolt`), the Android SDK (`~/Library/Android/sdk`, `~/Android/Sdk`, `$ANDROID_HOME`, `$ANDROID_SDK_ROOT`) and JDKs (`~/Library/Java/JavaVirtualMachines`, `~/.sdkman/candidates`). Only folders that exist are granted. Links are followed to their real location. Toolchains outside your home folder (`/opt/homebrew`, `/Applications`, `/usr/local`) are readable already.

Every folder you list is readable by every confined chat in the profile, so do not list folders that hold tokens.

## Tool cache (read-write, per project)

Confined shells get their own cache folder for each project, at `~/Library/Caches/hermes-sandbox/<profile>/<project>/` (macOS) or `$XDG_CACHE_HOME/hermes-sandbox/...` (Linux). `GRADLE_USER_HOME`, `npm_config_cache`, `PIP_CACHE_DIR`, `UV_CACHE_DIR`, `CARGO_HOME`, `GOMODCACHE`, `GOCACHE` and `XDG_CACHE_HOME` point into it. Chats without a project use their scratch folder instead.

- The first build in each project downloads its dependencies again. Gradle caches can reach several gigabytes. `hermes doctor` shows each project's cache size, and deleting a cache folder is safe.
- Each project runs its own Gradle daemon, which stops after Gradle's idle timeout.
- One project's cache cannot be read from another project's chat.

## Never granted

Whatever the config says, confined shells never get Hermes's own state, other projects or discovery roots, `~/.ssh`, `~/.gnupg`, `~/.aws`, `~/.config/gcloud`, `~/.azure`, `~/.config/gh`, `~/.docker`, `~/.kube`, `~/Library/Keychains`, `~/.android`, `~/.netrc`, `~/.npmrc` or `~/.pypirc`. A toolchain entry that equals, sits inside or contains one of these (for example `~` or `~/Library`) is refused, and `hermes doctor` lists it.

## Signed builds

Android signing keys live in `~/.android` or next to it and are never readable from a confined shell. The agent can build, test and push. Sign release builds in your own release flow, outside the sandbox.

## Troubleshooting

- **`Operation not permitted` on a folder outside the project:** if it is a toolchain, add it to `extra_toolchain_roots`. If it is another project, approve the access request in the chat, or start the chat in that project.
- **Android build cannot install a missing SDK package:** the SDK is read-only to the agent. Install the package from Android Studio.
- **`hermes doctor`** prints the resolved toolchain folders, refused entries and cache sizes under *External Tools*.
