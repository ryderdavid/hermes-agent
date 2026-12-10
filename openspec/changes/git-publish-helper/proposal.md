# Proposal

## Why

Project chats run their shell in a sandbox that hides the home folder and, last of all, re-denies the credential folders (`agent/session_scope_confinement.py`, `HOME_CREDENTIAL_DIRS`). Git's login lives in the macOS Keychain (`credential.helper = osxkeychain`) and `gh`'s in `~/.config/gh`, so a project chat can commit but never publish. On 2026-12-10 the hermes-compose chat `20261209_230639_6cbe1b` was asked to "Make a release and push". `git push` failed with "could not read Username for 'https://github.com': Device not configured", and `gh` failed with "open ~/.config/gh/config.yml: operation not permitted". Ryder had to push by hand. The block is correct; what is missing is a way to publish without the chat ever holding a login.

## What Changes

- New tool `git_push` for project chats. The chat names a git repository inside its project and the branches and tags to push. Hermes pushes them from outside the sandbox with the owner's existing login.
- New tool `github_release` for project chats. The chat names a repository, a tag already on GitHub, a title, a notes file and asset files inside its project or scratch. Hermes creates the release with `gh` from outside the sandbox.
- **Only the owner's repositories.** The remote must be on GitHub under an allow-listed owner (Ryder's: `ryderdavid`). Upstream and third-party remotes are refused.
- **Nothing destructive.** No force-push, no deleting or moving branches, tags or releases, and no editing an existing release. A push that is not a fast-forward is rejected, as plain `git push` would reject it.
- **The project's git settings are not trusted.** The sandboxed chat can write the repository's `.git/config` and hooks. Hermes therefore never runs git with the project's settings outside the sandbox. It copies the commits into a mirror repository Hermes owns, and pushes from there to the checked GitHub address.
- Every request needs the owner's approval on a card. For a push, the card shows the repository, remote, each ref with its old and new commit, and the number of new commits. For a release, it shows the tag, title and each asset's name, size and SHA-256. The tools refuse outright while approvals are off, in `/yolo`, or in an unattended run (cron), as `sign_apk` does.
- Logins never reach a chat. Tokens, credential-helper output and authenticated URLs stay out of tool results, error text, the chat's terminal and files, and logs. Failures are reported as a fixed set of reasons.
- New config section `git_publish`: allowed hosts and owners, and an optional list of repositories. With no section, neither tool is offered.
- Each publish is recorded in a ledger under `~/.hermes/git-publish/` (repository, refs, commits, release tag, asset digests; no secrets).

## Capabilities

### New Capabilities
- `git-publishing`: publishing a project chat's git work to the owner's GitHub without exposing a login. Covers push and release requests, the repository and remote allow-list, the no-destructive-operations rule, the untrusted-repository rule, approval, results and fixed failure reasons, the secrecy of logins, and the ledger.

### Modified Capabilities
<!-- None: project chats keep their current sandbox; the credential folders stay unreadable to them. -->

## Impact

- New: `agent/git_publisher.py` (checks, mirror, push, release, ledger), `tools/git_publish_tool.py` (both tools), tests.
- Uses: `tools/approval.py` (`request_tool_approval`), `tools/scope_broker.py` (`enforce_path_access`), the bypass check in `tools/apk_signing_tool.py` (shared rather than copied).
- Config: `~/.hermes/config.yaml` gains `git_publish` with owner `ryderdavid` on `github.com`; no secrets in it.
- Relies on the gateway reaching the owner's logins: git through the Keychain credential helper, `gh` through its own stored login. The gateway runs as the owner (launchd agent), as the APK signer already relies on.
- Out of scope: merging branches, opening pull requests, editing or deleting releases, uploading to existing releases, non-GitHub hosts, SSH remotes, a Terminal command (Ryder can push from Terminal directly).
