# Tasks

## 1. Publisher core (`agent/git_publisher.py`)

- [ ] 1.1 Load and validate the `git_publish` config (hosts, owners, optional repos); absent or empty means unavailable. Verify: unit tests for a valid section, a missing one, and malformed entries.
- [ ] 1.2 Locate a working tree's git directory and common directory (plain repo and linked worktree via `.git` file and `commondir`) and require both inside the session's project roots after `realpath`. Verify: tests for a repo, a worktree under `.worktrees/`, a worktree whose common dir is outside the project, and a symlink escape.
- [ ] 1.3 Resolve local branch and tag names to object ids by parsing loose refs and `packed-refs` (including peeled tags) without running git in the project. Verify: tests against fixture repositories, including a packed tag and a missing ref.
- [ ] 1.4 Read `remote.<name>.url` from the project's config file as data and normalize it to `https://<host>/<owner>/<name>.git`; refuse userinfo, ports, SSH, `file:` and local paths; check host and owner or `owner/name`. Verify: tests for the owner's fork, an upstream, `git@github.com:` form, an embedded token, mixed case and a trailing `.git/`.
- [ ] 1.5 Mirror management under `HERMES_HOME/git-publish/mirrors/<host>/<owner>/<name>.git`: create a bare repository with Hermes-written config (hooks off, no rewrites); import objects through a temporary alternate, `repack -a -d`, remove the alternate on success and failure; store `refs/publish/<request-id>/…`; `gc --auto` after a push. Verify: a test repo whose config sets `core.hooksPath`, a `pre-push` hook, `credential.helper=!touch <marker>` and `url.<x>.insteadOf` shows no marker file and an unchanged destination after a push to a local bare "remote".
- [ ] 1.6 Remote state check from the mirror: `ls-remote`, fetch existing remote branches, require fast-forward for branches and same object for tags; refuse `+`, deletions and refs outside `refs/heads/` and `refs/tags/`. Verify: tests for new branch, fast-forward, diverged branch, same tag, moved tag, deletion syntax.
- [ ] 1.7 Push: `git push --atomic --no-verify <normalized url> <oid>:<ref> …` with the minimal non-interactive environment; then update the project's `refs/remotes/<remote>/<branch>` with hooks off. Verify: test against a local bare remote that all refs land atomically and a planted `reference-transaction` hook does not run.
- [ ] 1.8 Release: copy notes and assets (inside project or scratch, unique names) into `HERMES_HOME/git-publish/tmp/<request-id>/` and hash them; require the remote tag's commit to equal the local one and no existing release (`gh release view`); create with `gh release create --verify-tag -R <owner>/<name>` from the temp folder; remove the temp folder afterwards. Verify: tests with a stubbed `gh` recording its argv and working directory.
- [ ] 1.9 Fixed failure reasons and output scrubbing (token-shaped strings, `https://user:…@`); raw git and `gh` output logged at gateway level only. Verify: tests that a fake helper's token never appears in results or captured logs.
- [ ] 1.10 JSON-lines ledger `HERMES_HOME/git-publish/ledger.jsonl` under a file lock, written for each approved publish with its outcome. Verify: test reads back one entry per publish with no secret fields.

## 2. Tools (`tools/git_publish_tool.py`)

- [ ] 2.1 Move the approvals-bypass check out of `tools/apk_signing_tool.py` into a shared helper and use it from `sign_apk`. Verify: existing `tests/tools/test_apk_signing_tool.py` passes unchanged.
- [ ] 2.2 Register `git_push` and `github_release`, offered only when `git_publish` is configured; descriptions tell the model to use them instead of `git push` or `gh` in the terminal. Verify: registry test with and without the section.
- [ ] 2.3 Check every path (working tree, notes, assets) with `enforce_path_access` before reading anything. Verify: tool tests for an out-of-scope path returning the scope error.
- [ ] 2.4 Refuse when approvals are bypassed; otherwise ask through `request_tool_approval` with the card text from the spec and a `rule_key` holding a fresh request id. Verify: tests for yolo/off/cron refusal, decline, timeout, and that an "always" answer does not approve a second request.
- [ ] 2.5 Return the spec's success payloads (refs with old and new commits; release URL, tag, asset digests). Verify: tool tests against a local bare remote and stubbed `gh`.

## 3. Deployment

- [ ] 3.1 Add `git-publish/mirrors/`, `git-publish/tmp/` and `git-publish/.ledger.lock` to `~/.hermes/.gitignore`. Verify: `git -C ~/.hermes check-ignore` reports each path.
- [ ] 3.2 From the running gateway process, confirm `git ls-remote https://github.com/ryderdavid/hermes-compose.git` and `gh auth status` succeed with no prompt. Verify: a one-off gateway-side check logs success without printing any token.
- [ ] 3.3 Add `git_publish` (host `github.com`, owner `ryderdavid`) to `~/.hermes/config.yaml`, deploy through `~/Code/handoffs/epic-runner-live-deploy.sh`. Verify: a new project chat lists both tools.
- [ ] 3.4 First real use (needs the phone): from the hermes-compose chat, push `feat/header-refinements` with tags `v3.0.0-compose.13`–`.15` and create the compose.15 release with its APK. Verify: the release page shows the APK with the SHA-256 from the card, and the ledger has both entries.
