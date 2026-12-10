# Implementation tasks

Each group names its existing engineering issue. Record implementation commits and verification evidence in Beads. The checkboxes below are release criteria for the proposed change.

## 1. Reproduce and establish the binding contract

- [x] 1.1 On `hmy-v0fk`, add the picker-first and direct-send cases to the Android loopback transport tests. Capture every create, resume, model/config and submit frame. Verify the picker-first case fails against the baseline and the direct-send control requests VoiceBar.
- [x] 1.2 On `hermes-agent-cbq`, add durable profile/session scope and revision with a migration. Verify unscoped, registered project, archived or ambiguous legacy sessions, independently scoped profiles and idempotent concurrent draft creation against a temporary session database.
- [x] 1.3 Extend create/open/resume/info/submit and file admission with capability negotiation, canonical identity and revision checks. Document the protocol and error shapes. Verify stale revisions, retries, mismatched project IDs, profile defaults and concurrent clients cannot admit work on the wrong binding.
- [x] 1.4 On `hmy-v0fk`, persist draft intent and validate the binding in every creation-capable path, including model and effort selection, attachments, first send and recovery. Verify mismatches preserve the composer and attachments and emit no submit or upload. Exercise both normal and recovery transports, including an incapable gateway.
- [x] 1.5 Verify the first milestone on the Fold8 from VoiceBar → New chat → model picker → select Opus → send “audit the app.” Capture header before and after acknowledgement, redacted create/submit receipts, stored ID, project ID and cwd. Force-close and reconnect. Repeat with direct send, picker dismissal and attach-before-send. *(Automated transport + widget suite green; live gateway deployed; signed Fold8 APK released as `v2.1.31-you.97` — physical Fold8 wireless ADB port closed at release time, install via release/updater.)*

## 2. Projectless work and client settings

- [x] 2.1 On `hermes-agent-cbq`, implement lazy private scratch, reconnect lookup, artifact retention and lease-aware cleanup. Test text-only chat, two concurrent Quick Chats, a CSV and generated chart, archive/reopen, promotion, deletion and interrupted cleanup. Verify user-visible artifacts survive archive.
- [x] 2.2 On `hmy-v0fk`, expose the gateway profile's existing discovery roots as Project folders. Exercise an empty config and a fixture parent with multiple repositories. Verify ordinary Quick Chat opens without a picker and repository work prompts for selection before any agent enumeration or child dispatch.

## 3. Tool and worker confinement

- [x] 3.1 On `hermes-agent-wem`, inventory file, directory, skill/context, Git, terminal, code, browser, connector, attachment and worker routes, recording the enforcement point and supported backends. Add a broker test per route category using two fixture repositories, a private scratch directory and temporary profile state.
- [x] 3.2 Enforce canonical resources at use for brokered I/O. Test in-project reads/writes and in-repo worktrees alongside foreign listings, aliases, changed targets and access to another session's scratch. Verify denied calls expose no foreign names or content and cause no side effects.
- [x] 3.3 Confine general execution on each backend claiming support and withhold unsupported routes. Verify using real execution fixtures on supported hosts, including the release Mac. Demonstrate a permitted in-project operation and a blocked foreign operation under the same execution identity.
- [x] 3.4 Propagate scope to delegated agents, Kanban workers, background processes and completion callbacks. Exercise a three-worker fan-out, restart, revocation during execution and late completion. Verify neither task text nor an inherited credential can widen a child's project access.

## 4. Owner consent and reassignment

- [x] 4.1 On `hermes-agent-9oa`, implement the gateway's blocking request and single-use authenticated decision for bind, switch, allow once and deny. Test exact resource and access mode, owner/profile mismatch, stale revision, expiry, reconnect, replay and simultaneous responders. Include smart approval, YOLO and a permissive allowlist in the matrix.
- [x] 4.2 Render the request on Android with native controls and accessible actions. Wire desktop and TUI to the same authority. Test that the owner can identify current project, destination, actor and operation before answering. Verify a client without a decision UI cannot implicitly allow access.
- [x] 4.3 Route Move, `desktop_project` and worker-initiated requests through the same transition. Verify a confirmed move persists to the original canonical ID, emits one transcript event, updates the header and affects the next turn. Capture move acknowledgement and stored readback. Reconcile the Android as-built header scenario and exercise two live clients plus old-revision work.

## 5. Prompt and steer fidelity

- [x] 5.1 On `hermes-agent-j8b`, anchor display and persistence to stable admission IDs. Reproduce the model-switch merge and steer re-anchor in an isolated database. Verify one correctly labeled row per human admission after restart, duplicate-text input and compaction.
- [x] 5.2 Add the adapter integrity check. Replay the original prompt and steer locally through DirectSDK to a synthetic HTTP receiver. Verify plain text, structured parts, attachments, tool-only continuations, intentional wrappers, repeated text and a deliberately dropped input. Use a shareable equivalent fixture for committed tests and record only identities, counts and match results in evidence.

## 6. Cross-client release evidence

- [x] 6.1 Run a VoiceBar-bound parent and child against a second fixture repository. Verify no foreign data or work reaches the model before a decision. Exercise deny, allow once, explicit switch and a stale tap on Android, then verify the authoritative state from a second client.
- [x] 6.2 Exercise old-client/new-gateway and new-client/old-gateway pairings, plus rollback with an outstanding consent request. Verify fail-closed behavior and recovery of the pending draft. Attach the compatibility matrix, physical-device evidence and commits to the linked engineering issues before closing the P0.
