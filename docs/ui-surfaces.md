# UI surfaces — gateway wire contract

Gateway side of the `generative-ui-and-interactive-artifacts` change in
`ryderdavid/hermes-android` (`openspec/changes/generative-ui-and-interactive-artifacts/`,
decisions D2–D9). The Android app is coded against this file: every field
name below is the name on the wire.

A **surface** is a titled, versioned interface that the agent creates in a
chat. It is drawn by a client-side **renderer** and always carries a plain
text fallback. Surfaces are identified by `surface_id` (`s_<12 hex>`),
assigned by the gateway and unique for the life of the gateway's database.

Everything here is served by the legacy JSON-RPC surface (`tui_gateway/`),
like `docs/coordinator-threads.md`, and follows that file's conventions:
`session_id` in params is the **live** session id, unknown param keys are
rejected with `4000`, and fields documented "absent" are omitted, not
`null`.

Status of this file: sections 1–9 are milestone A and are served. Items
marked *(later)* are reserved and not yet served. [Deviations](#deviations)
lists where the implementation differs from the first draft of this file.
Golden examples of every shape below are in `tests/fixtures/ui_surfaces/`
(section 11).

## 1. Capabilities

### Client to gateway: `client.capabilities`

A client that can draw surfaces adds one optional key:

```json
{
  "server_requests": true,
  "surfaces": {
    "schema": 1,
    "renderers": {
      "a2ui": {"versions": ["1.0"], "catalogs": ["<catalog id>"]},
      "canvas": {"versions": ["1"]}
    },
    "max_payload_bytes": 262144
  }
}
```

- `schema` is the envelope schema the client understands. Only `1` exists.
  Any other value is treated as "supports none".
- `renderers` lists each renderer the client can draw. A renderer that is
  absent, or whose `versions` is empty, is unsupported. `canvas` is absent
  until milestone C.
- `catalogs` are A2UI catalog ids. The Hermes catalog id is
  `https://github.com/ryderdavid/hermes-agent/a2ui/catalogs/hermes/v1/catalog.json`.
  It is an identifier and is never fetched. The gateway also knows the A2UI
  v1.0 basic catalog,
  `https://a2ui.org/specification/v1_0/catalogs/basic/catalog.json`.
- `max_payload_bytes` is the largest `payload` the client accepts. The
  gateway uses the smaller of this and its own limit (262144). Absent or
  not a positive integer: the gateway's limit.
- Unknown keys **inside** `surfaces` are ignored, so a newer app is not
  refused by an older gateway. An unknown top-level key of
  `client.capabilities` is still rejected with `4000`.

The value is stored per connection and ends with it. A connection that
never sent `surfaces` supports none. Like the other keys of this call, a
later call that omits `surfaces` changes nothing; `"surfaces": null`
withdraws it. To stop advertising, reconnect without the key.

The result always carries what this gateway serves:

```json
{"surfaces": {"schema": 1, "max_payload_bytes": 262144}}
```

### Gateway to client: `session.info.capabilities`

New keys in the existing list, with the same "missing means no news once
seen" rule as the thread keys:

| Key | Served by |
|---|---|
| `ui.surfaces` | the envelope, `ui.surface.get`, `ui.surface.list`, `ui.surface.action`, the `ui.surface.*` events, the `ui_surface` history row |
| `ui.a2ui` | renderer `a2ui`, the `ui_render` tool |
| `ui.ask` | *(later)* the `ui_ask` tool, `open_asks`, the `answer` action kind |
| `ui.canvas` | *(later)* renderer `canvas`, `canvas_edit`, `ui.canvas.*` |

### When the agent gets the tools

The `ui_surfaces` toolset is added when a session's agent is built and at
least one client attached to that session (or the connection whose request
causes the build) advertised `surfaces`. The tool list is fixed for the
life of that agent: a capable client that attaches later gets the tool only
after the agent is rebuilt (a new or resumed session). Background threads
(`delegate_task` children) never draw: the tool refuses there.

At call time, if no attached client can draw the surface's renderer, the
surface is still stored and the tool result says that the user sees only
text.

When several attached clients can draw A2UI, a surface is written against a
catalog **all** of them advertised (the Hermes catalog if they all have it,
else the basic catalog), within the smallest of their payload limits. If
they share no catalog the gateway knows, `ui_render` is refused.

## 2. The envelope

```json
{
  "schema": 1,
  "surface_id": "s_9f2c41a07b3e",
  "name": "option_compare",
  "renderer": "a2ui",
  "renderer_version": "1.0",
  "catalog_id": "<catalog id>",
  "revision": 3,
  "title": "Option comparison",
  "fallback_text": "Three options; B is cheapest. (as of 14:02)",
  "status": "ready",
  "actions": ["pick_option", "start_thread"],
  "payload": {},
  "message_id": "1842",
  "created_at": "2026-11-28T08:00:00Z",
  "updated_at": "2026-11-28T08:00:04Z"
}
```

- `name` is the short name the model gave. Calling a surface tool again
  with the same `name` in the same conversation updates that surface.
- `revision` starts at 1 and rises by 1 on every accepted change.
- `status` is one of `streaming`, `ready`, `waiting` (a form holding the
  turn), `answered`, `error`, `removed`. Milestone A produces `ready` only
  (and `removed`, which no model tool triggers yet).
- `actions` lists the action names the current revision defines: the
  `name` of every A2UI `event` action in the payload, in document order. An
  action not in this list is refused. It is `[]` for a surface with no
  server actions.
- `fallback_text` is never empty.
- `message_id` is the stored transcript row the surface is anchored to: the
  decimal string of that row's `id` in REST history. Absent until that row
  exists (it never exists in the first `ui.surface.snapshot` of a surface,
  which is sent while the tool call is still running).
- `catalog_id` is present for renderer `a2ui` only.
- `created_at` / `updated_at` are UTC, to the second.

### Payload, renderer `a2ui`

```json
{"messages": [ {"version": "1.0", "createSurface": {
                  "surfaceId": "s_9f2c41a07b3e", "catalogId": "<catalog id>",
                  "components": [{"id": "root", "component": "Text", "text": "Hello"}],
                  "dataModel": {}}} ]}
```

`messages` is the complete, validated A2UI v1.0 agent-to-renderer message
list that rebuilds the surface from nothing. The first message, and only
the first, is `createSurface`; it may be followed by `updateComponents` and
`updateDataModel` messages. Surfaces written in A2UI Express compile to a
single `createSurface` that carries `components` and, when the surface has
a data model, `dataModel`. Inside A2UI messages the A2UI `surfaceId` always
equals the envelope's `surface_id`, `catalogId` equals `catalog_id`, and
A2UI's own camelCase is kept. `deleteSurface`, `callRendererFunction` and
`agentFunctionResponse` never appear.

## 3. Events

Delivered as ordinary async events (`"method": "event"`,
`params.type` below, `params.session_id` the live id). They are never
part of a `turn.reconcile` page: this gateway serves no `turn.reconcile`.
Like every event of this gateway they carry `params.seq` and are kept in
the in-memory replay ring that `session.events.since` reads.

| `type` | `payload` |
|---|---|
| `ui.surface.snapshot` | `{"surface": <envelope>}` — the whole surface at a revision. Sent on create and on any change that is not sent as a patch. |
| `ui.surface.patch` | `{"surface_id", "base_revision", "revision", "messages": [...], "status"?, "actions"?}` — A2UI messages to apply on top of `base_revision`. |
| `ui.surface.status` | `{"surface_id", "revision", "status", "reason"?}` — a status change with no payload change. It still raises `revision`. |
| `ui.surface.removed` | `{"surface_id", "revision"}` |

Client rule: apply a patch or status event only when `base_revision` (for
a patch) or `revision - 1` (for a status or removed event) equals the
revision held. A snapshot with a higher revision always replaces. Anything
else — a duplicate, a gap, an unknown `ui.surface.*` type, a reconnect, a
new replay epoch — is repaired with `ui.surface.get`.

What milestone A sends: `ui_render` sends one `ui.surface.snapshot` per
accepted call (create and update alike). The other three types are declared
and published by the gateway (`tui_gateway/methods_surfaces.py`), but no
model tool of milestone A causes them; a client must still handle them.

## 4. Reads

### `ui.surface.get`

```json
{"method": "ui.surface.get", "params": {"session_id": "<live id>", "surface_id": "s_..."}}
```

Result: `{"surface": <envelope>}`.

Errors: `4001` session not found; `4000` `surface_id` missing; `4004` with
`error.data = {"reason": "unknown_surface"}` for any id that is not a
surface of this session's conversation (another session's surface answers
exactly the same); `5031` surface storage unavailable.

### `ui.surface.list`

```json
{"method": "ui.surface.list", "params": {"session_id": "<live id>"}}
```

Result: `{"surfaces": [<envelope without payload>...], "open_asks": ["s_..."]}`,
oldest surface first. `open_asks` is always present and is empty until
`ui.ask` is served. Removed surfaces stay in the list with
`status: "removed"`.

Surfaces belong to the stored conversation, not to the live session id, so
both reads return the same data after a reconnect, a resume or a gateway
restart, and across context compression.

## 5. Actions

### `ui.surface.action`

```json
{"method": "ui.surface.action", "params": {
  "session_id": "<live id>", "surface_id": "s_...", "revision": 3,
  "action": "pick_option", "request_id": "<client uuid>",
  "context": {"option": "B"}}}
```

- `context` is a JSON object of at most 16384 bytes when serialized
  (compact UTF-8 JSON). It may be omitted (`{}`).
- `revision` is a JSON integer. `request_id` is a non-empty string of at
  most 128 characters. A missing or mistyped param answers `4000`.
- `request_id` makes the call idempotent: a repeat returns the first
  result and has no further effect. Only an **accepted** action is
  remembered (the newest 200 per conversation, stored, so it survives a
  gateway restart); a refused call records nothing and may be retried with
  the same id.

Result: `{"kind": "follow_up" | "answer", "revision": <current>}`.

- `follow_up`: the action was submitted as a hidden user turn
  (`display_kind: "hidden"`). Its text is a labelled block:

  ```
  [surface action]
  surface: <name> (<surface_id>, revision <n>)
  action: <action>
  context: <compact JSON>
  ```

  `context` is serialized compactly with sorted keys. The agent treats this
  as untrusted user input. It never runs a tool directly. If the session is
  mid-turn the hidden prompt follows the session's busy rule (queued, or
  steered into the running turn); that is still an accepted action.
- `answer` *(later)*: the action resolved the surface's waiting `ui_ask`.

Refusals are JSON-RPC errors whose `error.data.reason` is one of:

| `reason` | Code | Meaning | Extra `error.data` |
|---|---|---|---|
| `unknown_surface` | `4004` | no such surface in this session (also used for another session's surface) | |
| `too_large` | `4013` | `context` exceeds the limit | `limit` |
| `stale_revision` | `4090` | `revision` is not the stored one | `revision` (current) |
| `not_actionable` | `4091` | the surface is `removed`, `error` or `answered` | `status` |
| `unknown_action` | `4005` | `action` is not in the surface's `actions` | |
| `busy` | `4092` | a follow-up could not be queued (the session refused the prompt) | |

Switch on `reason`; the code only groups them. The checks run in the order
of the table, so a stale client is told `stale_revision` before anything
that depends on the current revision.

## 6. History

The transcript row a surface is anchored to is stored with:

```json
{"display_kind": "ui_surface",
 "display_metadata": {"surface_id": "s_...", "name": "...", "renderer": "a2ui",
                      "revision": 3, "title": "...", "status": "ready",
                      "fallback_text": "..."}}
```

`GET /api/sessions/{id}/messages` returns these fields unchanged. A
client that understands them draws the surface in that row's place and
fetches the payload with `ui.surface.get`. A client that does not sees an
ordinary row. `display_metadata` is refreshed when the surface's
revision, title, status or fallback changes.

The row is the **tool-result row** (`role: "tool"`, `tool_name: "ui_render"`)
of the call that **created** the surface, so the surface sits where the
agent drew it, between the text before and after. A later `ui_render` with
the same name updates the surface and refreshes that first row; its own
tool-result row stays an ordinary tool row. `role`, `content` and
`tool_call_id` of the row are never changed, and the annotation never
reaches the model (`tests/agent/test_ui_surface_row_annotation.py`).

The row is annotated right after it is stored, when the tool call
completes, and again on every `ui.surface.get` / `ui.surface.list`. Match a
row to a surface by `display_metadata.surface_id`. `display_metadata` may
carry keys other writers stored (a reaction, an inline diff): ignore keys
you do not know.

During the live turn the same call is visible as the existing `tool.start`
/ `tool.complete` events (`name: "ui_render"`); the `tool.complete` result
is the tool result of section 7 and names the `surface_id`.

## 7. The `ui_render` tool

Arguments (all strings unless noted):

| Name | Required | Meaning |
|---|---|---|
| `name` | yes | short identifier, `[a-z][a-z0-9_]{0,47}`; reuse it to update the surface |
| `title` | yes | shown above the card; at most 200 characters |
| `fallback_text` | yes | what a text-only client shows; at most 4000 characters |
| `a2ui` | yes | A2UI Express text, or a JSON array of A2UI v1.0 messages as a string |
| `data` | no | JSON object as a string; becomes the surface's data model |

The gateway compiles Express, validates against the A2UI v1.0 schema and
the catalogs the viewer advertised, rewrites the A2UI `surfaceId` and
`catalogId`, checks the size limit, stores the surface and emits
`ui.surface.snapshot`. `data` is merged over the data model the A2UI itself
sets (its top-level keys win). An `<a2ui>…</a2ui>` wrapper or a code fence
around the `a2ui` argument is accepted and removed.

Tool result on success (a JSON object):

```json
{"surface_id": "s_b7e2a9015c3d", "name": "option_compare", "revision": 1,
 "viewer_can_draw": true, "actions": ["pick_option", "start_thread"],
 "message": "Surface option_compare (s_b7e2a9015c3d) created at revision 1. The user's app is drawing it."}
```

On refusal: `{"error": "<validation messages>", "reason": "<rule>"}`, so
the model can correct its call. Nothing is stored or sent on refusal.
`reason` is one of `invalid_name`, `invalid_title`, `missing_fallback`,
`fallback_too_long`, `invalid_data`, `empty`, `malformed_express`,
`invalid_express`, `malformed_json`, `malformed_message`,
`unsupported_message`, `unsupported_version`, `unknown_component`,
`invalid_payload`, `too_large`, `too_many_surfaces`, `no_shared_catalog`,
`no_session`, `storage_unavailable`.

## 8. Limits

| Limit | Value |
|---|---|
| `payload` bytes (compact UTF-8 JSON) | 262144 |
| action `context` bytes (compact UTF-8 JSON) | 16384 |
| revisions kept per surface | 50 |
| surfaces per conversation | 200 |
| `title` characters | 200 |
| `fallback_text` characters | 4000 |
| `request_id` characters | 128 |
| remembered accepted actions per conversation | 200 |

At 200 surfaces a `ui_render` with a new name is refused
(`too_many_surfaces`); updating an existing surface still works. Removed
surfaces count.

## 9. Logging

Log lines for negotiation, validation failure, repair reads and action
outcomes carry `surface_id`, `name`, `renderer`, `revision`, `action`,
`request_id` and a reason. They never carry `payload`, `context`,
`fallback_text` or data-model values.

Logger `ui_surfaces`, level INFO, one line per event:

```
ui_surface negotiated reason=supported catalogs=1 max_payload_bytes=262144
ui_surface toolset session_id=ui-1 viewers=1 tools=true
ui_surface render_refused session_id=ui-1 name=option_compare renderer=a2ui reason=unknown_component
ui_surface rendered session_id=ui-1 surface_id=s_… name=option_compare renderer=a2ui revision=1 reason=drawn
ui_surface read session_id=ui-1 surface_id=s_… name=option_compare renderer=a2ui revision=1 reason=get
ui_surface action session_id=ui-1 surface_id=s_… name=option_compare revision=1 action=pick_option request_id=… reason=follow_up
ui_surface status session_id=ui-1 surface_id=s_… name=option_compare renderer=a2ui revision=2 reason=removed
```

`reason` on `render_refused` is the rule of section 7, never the message
given to the model. `action` is written only when the surface defines it. A
value that is not a short identifier is written as `<redacted>`.

## 10. The Hermes catalog

Source of truth: `ui_surfaces/catalogs/hermes_v1.json`, an A2UI v1.0
catalog file (`protocolVersion: "1.0"`, `instructions` in Markdown). It is
the A2UI v1.0 basic catalog of the pinned `a2ui-agent-sdk` without `Video`
and `AudioPlayer`, plus:

| Component | Properties (Express order) |
|---|---|
| `Metric` | `label`, `value`, `delta`?, `trend`? (`up`/`down`/`flat`), `caption`? |
| `StatusRow` | `label`, `status` (`ok`/`warning`/`error`/`info`/`pending`/`running`), `detail`? |
| `Progress` | `value`? (0 to `max`; absent means indeterminate), `max`? (default 100), `label`? |

and the pure functions `add`, `subtract`, `multiply`, `divide`, `min`,
`max` (arguments `a`, `b`), `round` (`value`, `decimals`?) and `percent`
(`value`, `total`), all returning a number. They run on the device. Their
semantics are fixed by `ui_surfaces/arithmetic.py` and the golden cases in
`tests/fixtures/ui_surfaces/functions/arithmetic_cases.json`: a string that
reads as a finite number counts as that number, anything else that is not a
number counts as 0, `divide` by 0 and `percent` of a 0 total return 0, and
`round` rounds halves away from zero on the double `value * 10^decimals`.

To extend the catalog, add the component or function entry and its
`$ref` in `$defs.anyComponent` / `$defs.anyFunction`
(`tests/ui_surfaces/test_catalog.py` checks both), then regenerate the
fixtures.

## 11. Fixtures

`tests/fixtures/ui_surfaces/` holds golden JSON for clients and for this
gateway's own tests, with `manifest.json` (SHA-256 per file). Regenerate
with `scripts/gen_ui_surface_fixtures.py` (`--check` fails when stale).

| Directory | Content |
|---|---|
| `render/` | `ui_render` calls: valid (metric card, calculator, follow-up card, JSON input) with the envelope each produces; refused (unknown component, oversized, missing fallback, malformed Express / JSON / A2UI) with the tool result, and a `client_case` envelope a client must show as fallback |
| `events/` | sequences in order, with a duplicate, with a gap, out of order, and a removal, each with the state a client must end in |
| `actions/` | an accepted follow-up with its hidden turn text, and one refusal per `reason` |
| `reads/`, `history/`, `capabilities/` | `ui.surface.get` / `list` results, the REST row, the capability exchange |
| `catalog/`, `functions/` | a byte-identical copy of the Hermes catalog, and the arithmetic cases |

## 12. Implementation map

| Piece | Where |
|---|---|
| Envelope, limits, store and migration | `ui_surfaces/envelope.py`, `limits.py`, `store.py` |
| A2UI compile and validation, catalog | `ui_surfaces/a2ui.py`, `ui_surfaces/catalogs/hermes_v1.json` |
| Viewer capabilities | `ui_surfaces/capabilities.py` |
| `ui_render` | `tools/ui_render_tool.py`, `ui_surfaces/service.py`, toolset `ui_surfaces` in `toolsets.py` |
| Action checks, follow-up text | `ui_surfaces/actions.py` |
| Diagnostics | `ui_surfaces/diagnostics.py` |
| RPCs, events, toolset fold-in, capability keys | `tui_gateway/methods_surfaces.py` |
| Row annotation | `hermes_state_display.py` (`SessionDB.set_message_display`, `tool_result_row_ids`) |
| Typed contracts | `tui_gateway/contracts/ui_surfaces.py`, `liveness.py`; generated `apps/shared/src/gateway-contract.*` |
| Tests | `tests/ui_surfaces/`, `tests/tui_gateway/test_ui_surfaces.py`, `tests/tui_gateway/contracts/test_ui_surfaces.py`, `tests/hermes_cli/test_ui_surface_history.py`, `tests/hermes_state/test_display_annotation.py`, `tests/agent/test_ui_surface_row_annotation.py` |

Storage: tables `ui_surfaces`, `ui_surface_revisions`, `ui_surface_actions`
and the one-row `ui_surface_schema` in the session state database, created
on the first write by `ui_surfaces.store.migrate` and removed by
`ui_surfaces.store.downgrade` (after which an annotated row reads as an
ordinary tool row).

## Deviations

Differences from the first draft of this file (commit `abf7329944`) and
from `design.md` in the app repo.

1. **Payload example.** The draft showed `createSurface` followed by
   `updateComponents` and `updateDataModel`. A2UI v1.0 lets `createSurface`
   carry `components` and `dataModel`, and that single message is what the
   pinned SDK compiles Express to. Both shapes are valid; a client must
   handle a `createSurface` with inline components.
2. **`message_id` type.** It is the decimal string of the REST row's
   integer `id`, not the integer.
3. **`turn.reconcile`.** This gateway has no such method, so "never part of
   a `turn.reconcile` page" holds trivially. Surface events are ordinary
   events: they carry `seq` and are in the `session.events.since` replay
   ring like all others.
4. **`surfaces` omitted on a later call.** The draft said a client that
   omits `surfaces` supports none. That holds per connection; a later
   `client.capabilities` call without the key does not clear an earlier
   advertisement (the Desktop sends a second call naming other keys only).
5. **Result `surfaces`.** Returned on every `client.capabilities` result,
   also to a client that sent no `surfaces`.
6. **Events served but unused.** `ui.surface.patch`, `ui.surface.status`
   and `ui.surface.removed` are declared and published, but no milestone A
   tool causes them. Every `ui_render` change is a snapshot.
7. **Refusal codes and order.** The draft gave reasons only. The codes and
   the check order of section 5 are additions.
8. **Idempotency scope.** Only accepted actions are remembered per
   `request_id`; a refusal is recomputed on a retry.
9. **Extra tool-result and limit fields.** The `ui_render` result object,
   its `reason` values, the `title` / `fallback_text` / `request_id` limits
   and the 200 remembered actions are additions.
10. **Envelope has no `session_id`** (design D3 lists one). The contract
    draft already left it out; a surface belongs to the stored
    conversation, which a live session id does not name.
11. **A third table.** `ui_surface_actions` (remembered request ids) and a
    version table exist beside the two tables of design D6.
12. **Tool-search.** `ui_render` stays a direct tool when the profile
    defers tools behind `tool_search`, like the Desktop's GUI tools.
13. **A row is anchored only when the tool call has a tool-call id.** The
    tool reads it from the tool dispatcher's call context. A runtime that
    dispatches the tool without one still stores the surface and sends the
    snapshot, but its transcript row stays an ordinary tool row and
    `message_id` stays absent. Which runtimes do that was not surveyed.
14. **After context compression** a carried-forward copy of the tool row
    is annotated on the next surface read or `ui_render` completion, not at
    the moment of compression.
