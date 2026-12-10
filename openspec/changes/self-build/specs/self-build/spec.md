# Spec Delta

## Purpose

Let the owner ask Hermes, from any conversation, to fix or build something in Hermes itself, and
get back a tagged dev build that only the owner can promote to the main channel.

## ADDED Requirements

### Requirement: Tag recognition

The gateway SHALL treat a message as a self-build request when, after trimming, it starts with
`@Hermes` (any case) followed by end of text, whitespace, `,` or `:`. A mention elsewhere in the
text, or inside a code fence, SHALL be ordinary text. The gateway SHALL only take the request from
the owner and only when `selfbuild.enabled` is true.

#### Scenario: Tagged message in an idle chat

- WHEN the owner sends `@Hermes app: the model picker flickers`
- THEN no model turn starts in that session
- AND the transcript holds the message followed by one assistant row naming the filed issue

#### Scenario: Tagged message while a turn runs

- WHEN the owner sends a tagged message while the session is running a turn
- THEN the running turn is not interrupted
- AND the run is filed without waiting for the turn to end

#### Scenario: Mention in the middle of a message

- WHEN a message reads `tell @Hermes to fix it`
- THEN it is handled as an ordinary message

### Requirement: Run record

The gateway SHALL keep one durable run per request with the states `filing`, `needs_input`,
`working`, `checking`, `building`, `ready`, `promoting`, `promoted`, `failed`, `abandoned`,
`rolled_back`. Failed and abandoned runs SHALL remain listed.

#### Scenario: Restart during work

- WHEN the process working a run exits before the run finishes
- THEN at the next start the run is `failed` with `error.phase` `interrupted`
- AND it can be retried, and no work resumes by itself

### Requirement: Routing and filing

The gateway SHALL choose the target from an explicit hint, else keywords, else one auxiliary model
call, and SHALL ask the owner when the target is still unknown. It SHALL create one Beads issue in
the target repository, labelled `self-build`, carrying the request and its origin.

#### Scenario: Unclear target

- WHEN the request names no target and none can be inferred
- THEN the run is `needs_input` with the options `app` and `gateway`
- AND no issue is created until the owner answers

### Requirement: Pipeline

The gateway SHALL work each run in its own worktree and branch, SHALL run the repository's checks
itself, SHALL allow at most `max_repair_rounds` repair rounds, and SHALL commit, build, verify and
tag only when the checks pass.

#### Scenario: Checks fail after the repair round

- WHEN a check still fails after the repair round
- THEN the run is `failed` with the check's output in `error.log_tail`
- AND no tag is created and no channel changes

#### Scenario: Agent changes nothing

- WHEN the worker ends without changing a file
- THEN the run is `failed` with the summary `The agent made no change`

### Requirement: Dev channel

A successful run SHALL publish a build to the dev channel of its target as an annotated tag
`dev/<bead>-<attempt>`. The build it replaces SHALL become the channel's `previous`. An app dev
build SHALL be an APK with package `com.ryderdavid.hermes_you.compose.dev` and a valid signature. A
gateway dev build SHALL be running and healthy in the dev gateway instance before it is published.

#### Scenario: Dev gateway unhealthy

- WHEN the dev gateway does not become healthy on the new commit
- THEN it is returned to its previous commit
- AND the run is `failed` and the dev channel is unchanged

### Requirement: Owner-only release actions

Promote and rollback SHALL be reachable only through owner RPC methods. They SHALL NOT be
registered as model tools. The pipeline SHALL NOT write a release branch or a stable channel.

#### Scenario: Promote an app build

- WHEN the owner promotes a ready app run
- THEN the dev tag is merged into `main` with a merge commit, the version is bumped, the checks
  pass, a release APK signed with the pinned certificate is built, `v<version>` is tagged
- AND the stable channel's current build is the new one and the issue is closed

#### Scenario: Promote fails

- WHEN any promote step fails
- THEN the release branch, the stable channel and the issue are unchanged
- AND the run is `failed` with `error.phase` `promoting` and can be promoted again

#### Scenario: Roll back the dev channel

- WHEN the owner rolls back a dev channel that has a previous build
- THEN `current` and `previous` swap and the run of the rolled-back build is `rolled_back`

### Requirement: Events and reads

The gateway SHALL send `selfbuild.run` with the run and the channels on every state or phase
change to every connected client of the owner, and SHALL serve the run list and APK bytes over
REST behind the dashboard's authentication. An unknown run id SHALL answer JSON-RPC error `-32004`.

#### Scenario: APK of a gateway build

- WHEN a client requests the APK of a build that has none
- THEN the answer is 404
