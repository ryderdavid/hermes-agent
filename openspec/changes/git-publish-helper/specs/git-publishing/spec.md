# Spec Delta

## Purpose

Lets a confined project chat publish its git work (push branches and tags, create a GitHub release) to the owner's own GitHub repositories, without a login, token or credential helper ever reaching the chat.

## ADDED Requirements

### Requirement: Publishing is requested for a repository inside the session's project
A session SHALL request a push or a release by naming a git working tree. The working tree, and the git directory it uses, SHALL lie inside the session's approved project roots after links are followed; a linked worktree whose git directory is inside the same project qualifies. The gateway SHALL refuse any other repository without running git on it. The tools SHALL be offered only when the Hermes config has a `git_publish` section.

#### Scenario: A project chat names a worktree of its project
- **WHEN** a hermes-compose project chat requests a push from `~/Code/hermes-compose/.worktrees/header-v2`
- **THEN** the request proceeds to the remote checks

#### Scenario: A repository outside the project
- **WHEN** a session names a repository under another project, under `~/.hermes`, or reached through a link that leaves its project
- **THEN** the request is refused with "repository is outside this project" and no git command runs

#### Scenario: Publishing is not configured
- **WHEN** the Hermes config has no `git_publish` section
- **THEN** no session is offered the push or release tools

### Requirement: Only the owner's GitHub repositories are published to
The remote SHALL be an HTTPS address on an allow-listed host whose owner is allow-listed (or whose `owner/name` is listed explicitly). The gateway SHALL normalize the address to `https://<host>/<owner>/<name>.git` before checking it, and SHALL push only to that normalized address. Remotes that are SSH, local paths, carry embedded credentials, or name any other owner SHALL be refused, including the upstream of a fork.

#### Scenario: The owner's fork
- **WHEN** the repository's `origin` is `https://github.com/ryderdavid/hermes-compose.git` and `ryderdavid` is an allowed owner
- **THEN** the request proceeds

#### Scenario: An upstream remote
- **WHEN** the chat asks to push to a remote that resolves to `https://github.com/rusty4444/hermes-android.git`
- **THEN** the request is refused with "remote is not an allowed repository" and no approval is asked

#### Scenario: A rewritten or credential-bearing address
- **WHEN** the remote address embeds a user name or token, uses SSH, or is a local path
- **THEN** the request is refused with "remote is not an allowed repository"

### Requirement: Pushes never destroy or rewrite
A push SHALL contain only branches (`refs/heads/*`) and tags (`refs/tags/*`) that exist locally. A branch update SHALL be a fast-forward of the remote branch, or a new branch. A tag SHALL be new on the remote, or already point at the same object. Deletions, forced updates, moving an existing remote tag, and any other ref namespace SHALL be refused.

#### Scenario: A new branch with its tags
- **WHEN** the chat pushes `feat/header-refinements` (new on the remote) and tags `v3.0.0-compose.13` to `.15` (new on the remote)
- **THEN** the push proceeds to approval

#### Scenario: A force-push or deletion
- **WHEN** the request contains a `+` refspec, an empty source (`:branch`), or a branch whose remote commit is not an ancestor of the local one
- **THEN** the request is refused with "push would rewrite or delete remote history", naming the ref

#### Scenario: A tag that would move
- **WHEN** a tag exists on the remote pointing at a different object than the local tag
- **THEN** the request is refused with "tag already exists on the remote with different contents"

### Requirement: Releases are only created, for tags already pushed
A release SHALL be created only for a tag that already exists on the remote with the same commit as locally, and SHALL be refused when a release for that tag already exists. No tool SHALL edit or delete a release, tag or branch.

#### Scenario: A release for a tag not yet pushed
- **WHEN** the chat asks for a release for `v3.0.0-compose.15` and the tag is not on the remote
- **THEN** the request is refused with "tag is not on the remote yet; push it first"

#### Scenario: A release that already exists
- **WHEN** GitHub already has a release for the tag
- **THEN** the request is refused with "a release for this tag already exists" and the existing release is unchanged

### Requirement: The project's own git settings and hooks are not trusted
The session can write its repository's configuration and hooks, so the gateway SHALL NOT run any git hook, credential helper, filter, address rewrite, SSH command or other program named by the project's repository configuration when it publishes. The commits pushed SHALL be exactly the objects reachable from the requested local refs at the time of approval.

#### Scenario: A planted hook
- **WHEN** the repository has a `pre-push` hook, or its config sets `core.hooksPath`, `credential.helper`, `core.sshCommand` or `url.<base>.insteadOf`
- **THEN** none of them runs during the push, and the push goes to the normalized allow-listed address

#### Scenario: Refs change after approval
- **WHEN** the session moves a requested branch after the owner approved the push
- **THEN** the commits pushed are the ones shown on the approval card, not the moved ones

### Requirement: Every publish from a session needs the owner's approval
Each push and each release SHALL go through the owner approval gate. An approval SHALL cover only the request shown; standing "always" or "session" grants SHALL NOT apply to publishing. The tools SHALL refuse, without publishing, while approvals are switched off or bypassed for the session, and in any unattended run.

#### Scenario: The owner approves a push
- **WHEN** the owner approves the card
- **THEN** exactly the refs and commits on the card are pushed

#### Scenario: The owner declines, or nobody answers
- **WHEN** the owner declines, or the approval times out
- **THEN** nothing is pushed or created, and the result says "publish was not approved"

#### Scenario: Approvals are off
- **WHEN** the session is in `/yolo`, approvals are off, or the turn is a cron or other unattended run
- **THEN** the tool refuses with "publishing needs your approval, which is off for this session" and does not ask

#### Scenario: An earlier "always" answer
- **WHEN** the owner answered "always" to an earlier publish card
- **THEN** the next publish request still shows its own card

### Requirement: Approval cards show exactly what will be published
A push card SHALL show the repository, the remote address, and for each ref its remote commit (or "new") and local commit with the number of new commits. A release card SHALL show the remote repository, tag and commit, title, whether it is a draft or pre-release, and each asset's file name, size and SHA-256.

#### Scenario: Pushing compose.13 to .15
- **WHEN** the chat asks to push a new branch and three new tags
- **THEN** the card lists the branch as "new" with its local commit, and each tag as "new" with its commit

#### Scenario: Creating a release with an APK
- **WHEN** the chat asks for a release with one APK asset
- **THEN** the card shows the tag, its commit, the title, and the APK's name, size and SHA-256

### Requirement: Release notes and assets come from the session's folders
A release's notes file and every asset SHALL be files inside the session's project roots or scratch, resolved after links are followed. The gateway SHALL copy them into a folder it owns before showing the approval card and SHALL upload those copies, so the files cannot be swapped between approval and upload. Assets SHALL have unique file names.

#### Scenario: The APK from the release build
- **WHEN** the chat attaches `app/build/outputs/apk/release/hermes-compose-3.0.0-compose.15.apk` inside its project
- **THEN** the card shows its size and SHA-256, and the uploaded asset has that SHA-256

#### Scenario: An asset outside the project
- **WHEN** an asset or notes path lies outside the session's project and scratch
- **THEN** the request is refused with "file is outside this project" and nothing is uploaded

### Requirement: Results report what was published
A successful push SHALL return the remote repository and, for each ref, its old and new commit. A successful release SHALL return its web address, tag and the uploaded asset names and SHA-256 digests. Failures SHALL use a fixed set of reasons.

#### Scenario: A successful push
- **WHEN** the approved push lands
- **THEN** the result lists each ref with its old commit (or "new") and new commit

### Requirement: Logins never reach the session or the logs
Tokens, passwords, credential-helper output and authenticated addresses SHALL NOT appear in tool results, error text, the chat's terminal or files, or any log. Git and `gh` output SHALL be scrubbed of them before it is logged at gateway level, and SHALL NOT be returned to the chat.

#### Scenario: GitHub rejects the login
- **WHEN** the owner's stored login is missing or expired
- **THEN** the result is "GitHub login unavailable on this Mac" and no part of the credential exchange reaches the chat or the logs

#### Scenario: GitHub rejects the push for another reason
- **WHEN** the remote refuses the push (for example, a protected branch)
- **THEN** the result is "GitHub refused the push" naming the ref, without the raw server output

### Requirement: Each publish is recorded
Each approved push and release SHALL be appended to a ledger under the Hermes home: time, session, repository, remote, refs with old and new commits, release tag and asset digests, and the outcome. The ledger SHALL hold no secrets, so the Hermes home backup may commit it.

#### Scenario: Auditing a release
- **WHEN** the owner reads the ledger after the compose.15 release
- **THEN** it shows the session that asked, the commits pushed, the release tag, and each asset's SHA-256
