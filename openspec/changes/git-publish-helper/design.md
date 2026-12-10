# Design

## Context

See proposal.md (Why). Relevant facts:

- A project chat's terminal is wrapped in a Seatbelt profile (`agent/session_scope_confinement.py`): deny HOME and HERMES_HOME, allow the project roots, scratch and toolchain folders, then deny the credential floor (`HOME_CREDENTIAL_DIRS`, which includes `.config/gh`). Git's login on the Mac is `credential.helper = osxkeychain` in the global config. `gh` keeps its login in `~/.config/gh` and the Keychain.
- Tool code runs in the gateway process, outside the sandbox, as the owner (launchd agent). `sign_apk` (`tools/apk_signing_tool.py`, `agent/apk_signer.py`) already uses this to sign with a Keychain-held key, and is the pattern here: path checks, copy into a gateway-owned folder, checks, approval, then the privileged step.
- The session can write everything inside its project, including the repository's `.git/config`, `.git/hooks/` and, for a linked worktree, the main repository's git directory. Git honours many programs named in repository config: hooks (and `core.hooksPath`), every `credential.helper` at every config level (each receives the credential), `url.<base>.insteadOf` / `pushInsteadOf` (which also rewrite explicit URLs), `core.sshCommand`, `core.fsmonitor`, and `core.alternateRefsCommand`. Running `git push` in the project's repository outside the sandbox would hand a prompt-injected or confused chat a way to run code unsandboxed and to read the owner's token.
- `tools/approval.request_tool_approval` asks the owner and fails closed when nobody can answer. It returns "approved" without asking under `/yolo`, approvals `off`, or an unattended turn; `sign_apk` detects those and refuses first. Its `rule_key` sets the grain of "always"/"session" grants.
- `~/.hermes` is a git repository that an hourly job commits and pushes. Anything Hermes stores there must be secret-free or ignored.

## Goals / Non-Goals

**Goals:**
- One narrow, auditable path from commits in a project to the owner's GitHub, for chats only.
- No program chosen by the project's repository ever runs outside the sandbox.

**Non-Goals:**
- Letting the sandboxed shell reach git or `gh` logins.
- A general "run git with my login" broker; fetch, pull, merge and pull requests are out.
- SSH remotes and non-GitHub hosts.

## Decisions

1. **Dedicated tools, not a sandbox exception.** Two tools, `git_push` and `github_release`, with structured arguments. Alternatives: opening `~/.config/gh` and the Keychain to the sandbox, or passing a token in the chat's environment. Both put the login within reach of whatever runs in the chat, and a token in the environment ends up in transcripts and logs. Rejected.

2. **Push from a mirror Hermes owns, never from the project's repository.** For each allowed remote, Hermes keeps a bare repository at `HERMES_HOME/git-publish/mirrors/<host>/<owner>/<name>.git`, whose config Hermes writes (hooks off, no helpers beyond the owner's global config, no rewrites). To publish:
   1. Resolve the requested local refs to object ids by reading the project's git directory (loose ref files and `packed-refs`, following the worktree's `commondir`) in Python, not by running git there.
   2. Point the mirror at the project's object store through a temporary `objects/info/alternates` entry, check that each object id is a commit (or tag object) the mirror can read, and copy the reachable objects in with `git repack -a -d`, then remove the alternate. Git reads object files directly through an alternate; no program from the project's config runs, and object ids are content hashes, so the commits pushed are exactly the ones resolved.
   3. Store them as `refs/publish/<request-id>/…` in the mirror and push from there to the normalized URL.
   Alternative considered: run `git push` in the project with `-c` overrides. `-c credential.helper=` can reset the helper list, but there is no way to neutralise every `insteadOf`, so a rewrite could still send the owner's credential to another host. Rejected.

3. **Remote check before anything else.** Read `remote.<name>.url` from the project's config file as data (a file parse, or `git config --file <gitdir>/config --no-includes`), never by running git in the repository. Normalize it to `https://<host>/<owner>/<name>.git`: lower-case host, strip `.git` and a trailing slash, reject userinfo, ports, SSH and `file:` forms. Check host and owner (or `owner/name`) against `git_publish`. `remote.<name>.pushurl` is ignored; Hermes pushes only to the normalized URL. The upstream of a fork fails the owner check.

4. **Destructive pushes are refused before approval, and impossible during it.** Before the card, `git ls-remote <url>` (from the mirror) gives the remote's refs. A branch that exists remotely is fetched into the mirror and must be an ancestor of the local commit (`merge-base --is-ancestor`). A tag that exists remotely must point at the same object. The push itself is `git push --atomic --no-verify <url> <oid>:refs/heads/<b> …` with no `+` and no deletions, so a race (the remote moving after the check) is rejected by GitHub as a non-fast-forward rather than overwritten. All refs land or none.

5. **Order: checks, copy, approval, network.** Path and scope check → resolve refs and remote → remote state check → (release) copy notes and assets into `HERMES_HOME/git-publish/tmp/<request-id>/` and hash them → approval → push or create → ledger. The owner is never asked about a request that would be refused, and nothing is sent before a yes.

6. **Approval per request, no standing grants.** The card text lists what the spec requires. `rule_key` includes a fresh request id, so an "always" or "session" answer can never match a later request. When approvals would be bypassed (`/yolo`, approvals `off`, cron or other unattended turns), the tools refuse before asking. The bypass check moves from `tools/apk_signing_tool.py` into a shared helper both tools use.

7. **Releases through `gh`, from a neutral folder.** `gh release view <tag> -R <owner>/<name>` must report no release. Then `gh release create <tag> -R <owner>/<name> --verify-tag --title … --notes-file <copy> [--draft] [--prerelease] <asset copies…>` runs with its working directory in the request's temp folder, so `gh` never reads the project's git remotes. `--verify-tag` makes `gh` refuse a tag not yet on GitHub, matching the spec; Hermes also checks the remote tag's commit equals the local one. Assets are uploaded from the copies hashed for the card.

8. **Child processes get a minimal, non-interactive environment.** PATH, HOME, USER, `GIT_TERMINAL_PROMPT=0`, `GCM_INTERACTIVE=never`, `GH_PROMPT_DISABLED=1`, `GH_NO_UPDATE_NOTIFIER=1`, and nothing from the session (no `GIT_*` or `GH_*` it set). Output is captured, scrubbed of anything token-shaped and of `https://user:…@` forms, and logged at gateway level only. The chat gets a fixed reason: "repository is outside this project", "remote is not an allowed repository", "push would rewrite or delete remote history", "tag already exists on the remote with different contents", "tag is not on the remote yet; push it first", "a release for this tag already exists", "file is outside this project", "publish was not approved", "publishing needs your approval, which is off for this session", "GitHub login unavailable on this Mac", "GitHub refused the push", "GitHub refused the release".

9. **Tracking refs in the project after a push.** So the chat can see that the push landed, Hermes updates `refs/remotes/<remote>/<branch>` in the project after a successful push, by writing the ref through `git --git-dir=<gitdir> -c core.hooksPath=/dev/null update-ref`, which runs no hook. It never touches the project's config (no `-u`); the chat can set upstreams itself inside the sandbox.

10. **Config shape.**
    ```yaml
    git_publish:
      hosts: [github.com]
      owners: [ryderdavid]
      repos: []            # optional extra owner/name entries
    ```
    No secrets. Sessions never see it.

11. **Ledger and storage.** `HERMES_HOME/git-publish/ledger.jsonl`, appended under a file lock, digests and refs only. `mirrors/`, `tmp/` and the lock file are added to `~/.hermes/.gitignore` so the hourly backup never commits a mirror or an asset.

12. **Tool descriptions steer the model.** Both tools say to use them instead of `git push` or `gh` in the terminal, which cannot reach a login by design. The schemas take `path` (working tree), `remote` (default `origin`), `branches`, `tags` for a push; and `path`, `tag`, `title`, `notes_file`, `assets`, `draft`, `prerelease` for a release.

## Risks / Trade-offs

- [A chat publishes unwanted or harmful commits to the owner's repository] → The approval card shows every ref and commit count; nothing is destructive, so a bad push is recoverable by the owner. Approve only what you asked for.
- [The owner's GitHub login is unreachable from the launchd gateway (Keychain locked, `gh` logged out)] → Fails as "GitHub login unavailable on this Mac". A task checks both logins from the running gateway before the tools are enabled.
- [Mirror repositories grow] → One bare repository per allowed remote, holding only published history; `git gc` on the mirror after each push keeps it compact. They can be deleted at any time; the next publish rebuilds them.
- [Large assets] → Copies live in the request's temp folder and are removed after the release; the size is on the card.
- [The alternate exposes the project's object store to the mirror briefly] → Objects are read-only content; the alternate is removed after `repack`, and a failure path removes it too.

## Migration Plan

1. Merge with the tools unregistered when `git_publish` is absent (default).
2. Check from the running gateway that `git ls-remote https://github.com/ryderdavid/hermes-compose.git` and `gh auth status` succeed without a prompt.
3. Add `git_publish` to `~/.hermes/config.yaml`, deploy, and publish compose.13–15 from the hermes-compose chat as the first real use.
4. Rollback: remove the `git_publish` section (tools disappear on the next session) or redeploy the previous commit.

## Open Questions

- Whether a pushed branch should also open its pull request. Out of scope here; a later change can add a `github_pull_request` tool on the same base.
