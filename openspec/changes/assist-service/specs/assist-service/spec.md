# Spec Delta

## Purpose

The gateway side of the assist service: prompt triage, routed turns, branch with context, wiki capture
and search, mind map notes, and their settings. The wire shapes are those of `docs/assist-protocol.md`
in hermes-compose.

## ADDED Requirements

### Requirement: Model helpers have a deadline and a fallback

Every assist method that asks a model SHALL use the auxiliary model path, SHALL NOT use a session's
agent or prompt cache, and SHALL answer its documented fallback instead of an error when the model does
not answer inside its deadline, fails, or returns a malformed reply. Prompt text SHALL NOT be logged at
info level or above.

#### Scenario: The judge is late

- **WHEN** `assist.triage` asks the judge and it has not answered after 2.5 seconds
- **THEN** the result is `route: main` and `drift: continuation`, each with `source: "fallback"`

#### Scenario: The writer fails

- **WHEN** `assist.capture` asks the writer and the provider returns an error
- **THEN** the result is `{items: [], round_summary: ""}`

### Requirement: Default models are subscription models

When the owner has not named a model, the service SHALL use only models of a subscription provider
(Claude subscription, ChatGPT sign-in, Google AI Ultra), SHALL prefer a fast one for the quick model and
the judge, and SHALL NOT call a metered or local model. With no subscription provider it SHALL make no
model call.

#### Scenario: Only a metered provider is signed in

- **WHEN** the only authenticated provider is metered and `assist.route` is unset
- **THEN** `assist.settings.get` lists its models as candidates with `subscription: false`
- **AND** `assist.triage` makes no model call for a prompt the rules leave open

### Requirement: Triage runs rules before the judge and leaves the main model only when sure

`assist.triage` SHALL answer from the rule table without a model call when a rule applies, SHALL make at
most one judge call for the keys the rules leave open, and SHALL return a route other than `main` only at
confidence 0.7 or more, `quick` only when a quick model exists and `delegate` only for a code session.
A chat's first four user turns SHALL never be reported as drift.

#### Scenario: A clear prompt

- **WHEN** the prompt is "thanks!"
- **THEN** the route is `quick` with `source: "rule"` and no model call is made

#### Scenario: An unsure judge

- **WHEN** the judge answers `quick` with confidence 0.69
- **THEN** the route is `main`

### Requirement: A quick turn runs once on the quick model and the session's model is restored

`prompt.submit` with `route: "quick"` SHALL run that turn on the quick model with the session's history,
SHALL store the exchange in the session like any other turn, and SHALL leave the session on its own
model afterwards, including when the turn fails. `message.complete` and the turn's stored assistant rows
SHALL carry `answered_by {provider, id, label, route}`. A turn that could not leave the main model SHALL
carry none.

#### Scenario: Quick turn, then a normal turn

- **WHEN** a turn is submitted with `route: "quick"` and the next without a route
- **THEN** the first request goes to the quick model and the second to the session's model
- **AND** the second request's history contains the quick exchange

#### Scenario: The quick model fails

- **WHEN** the quick model returns an error
- **THEN** the session's model, endpoint and reasoning effort are what they were before the turn

### Requirement: A delegate turn stays on the main model

`prompt.submit` with `route: "delegate"` SHALL run the turn on the session's model with a model-only note
asking it to hand the chore to `delegate_task`, only when the agent has that tool. The note SHALL NOT be
stored in the user's message.

#### Scenario: A chat without delegation

- **WHEN** the agent has no `delegate_task` tool
- **THEN** the turn runs unchanged and carries no `answered_by`

### Requirement: A branch starts with context, not a copy

`assist.branch` SHALL create a stored child session that records the parent the way
`session.branch_whole` does, and whose only rows are a model-only context note (a summary of the parent
when the writer answered, and the parent's last two exchanges) and its acknowledgement. Those rows SHALL
be sent to the model and SHALL NOT appear in any transcript, preview or search a person sees. A retry
with the same `idempotency_key` SHALL return the same child.

#### Scenario: Branching a five-turn chat

- **WHEN** `assist.branch` is called on a chat with five exchanges
- **THEN** the child's model history holds two rows and its display transcript is empty
- **AND** the note contains the parent's last two exchanges and not its first

### Requirement: Wiki access is confined and capture only adds

Wiki search, wiki read and the `wiki_search` / `wiki_read` model tools SHALL read only Markdown notes
inside the configured wiki folder and SHALL NOT write. `assist.capture.save` SHALL write only new files
in the wiki's inbox folder, SHALL NOT overwrite a file, SHALL record the source chat in the note's
frontmatter, and SHALL refuse an item whose text the secret redaction would change. With no wiki
configured these SHALL be unavailable and the model tools SHALL NOT be offered.

#### Scenario: A path outside the wiki

- **WHEN** `wiki_read` is called with `../notes.md` or a symlink that leaves the wiki
- **THEN** it is refused and no file content is returned

#### Scenario: Saving the same item twice

- **WHEN** an item is saved twice on one day
- **THEN** two files exist and the first is unchanged

### Requirement: Mind map writes are guarded by the content hash

`assist.notes.put` SHALL replace a note only when `base_hash` equals the SHA-256 of the stored content,
SHALL create a note only when none exists and no `base_hash` was sent, and otherwise SHALL answer error
4090 with the current `{content, hash}` and write nothing. Notes methods SHALL touch only files in the
mind map folder that carry `hermes-mindmap` in their frontmatter. `assist.notes.delete` SHALL move the
file to the vault's `.trash` folder.

#### Scenario: Two editors

- **WHEN** a put arrives with the hash of a version that has since been replaced
- **THEN** the answer is 4090 with the newer content and its hash, and the file is unchanged

### Requirement: Eagerness changes only the "How far to go" guidance

`assist.enrich.eagerness` (0..4, default 2) SHALL change only the "How far to go" block of the surface
guidance, for agents built afterwards. At 2 the guidance SHALL be identical to the guidance of an agent
built without the setting. At 0 the block SHALL tell the model to answer in text unless a card is asked
for. The "do not wait to be asked" line SHALL appear only at 2 and above. A reply's card budget SHALL be
two cards, and three at 4.

#### Scenario: The default

- **WHEN** eagerness is 2 or unset
- **THEN** the system prompt section is the same either way

#### Scenario: Text only

- **WHEN** eagerness is 0
- **THEN** the "How far to go" block has no ladder and every other guidance block is unchanged

### Requirement: Cards are honest about missing data and sparing with actions

The surface guidance SHALL, at every eagerness level, tell the model: to say so in text (or draw a
StatusRow with status error or pending) when data is missing, empty or a tool failed, and never to show
an action as done before its tool result confirms it; to add a card action only when a tap replaces a
turn the user would type, at most three per card; to write a chart's summary as the finding and never
to let colour alone carry meaning; and to keep one purpose per card that fits about one phone screen.

#### Scenario: Any level

- **WHEN** an agent with `ui_render` is built at any eagerness level
- **THEN** its guidance contains those rules

### Requirement: Settings are stored under `assist:` and refused on managed installs

`assist.settings.set` SHALL change only the fields sent, SHALL ignore read-only fields a client sends
back, SHALL store the result under `assist:` in the profile's config, and SHALL answer 4006 on a managed
install without writing.

#### Scenario: A managed install

- **WHEN** `assist.settings.set` is called on a managed install
- **THEN** the answer is error 4006 and the config file is unchanged
