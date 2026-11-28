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

Status of this file: sections 1–6 are milestone A. Sections marked
*(later)* are reserved and not yet served.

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
- `renderers` lists each renderer the client can draw. A renderer that is
  absent is unsupported. `canvas` is absent until milestone C.
- `catalogs` are A2UI catalog ids. The Hermes catalog id is
  `https://github.com/ryderdavid/hermes-agent/a2ui/catalogs/hermes/v1/catalog.json`.
  It is an identifier and is never fetched.
- `max_payload_bytes` is the largest `payload` the client accepts. The
  gateway uses the smaller of this and its own limit (262144).

The value is stored per connection. A client that omits `surfaces`
supports none. The result gains, when the gateway supports surfaces:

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
least one client attached to that session advertised `surfaces`. At call
time, if no attached client can draw the surface's renderer, the surface
is still stored and the tool result says that the user sees only text.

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
  "message_id": "<stored message row id>",
  "created_at": "2026-11-28T08:00:00Z",
  "updated_at": "2026-11-28T08:00:04Z"
}
```

- `name` is the short name the model gave. Calling a surface tool again
  with the same `name` in the same conversation updates that surface.
- `revision` starts at 1 and rises by 1 on every accepted change.
- `status` is one of `streaming`, `ready`, `waiting` (a form holding the
  turn), `answered`, `error`, `removed`.
- `actions` lists the action names the current revision defines. An
  action not in this list is refused.
- `fallback_text` is never empty.
- `message_id` is the stored transcript row the surface is anchored to.
  Absent until that row exists.
- `catalog_id` is present for renderer `a2ui` only.

### Payload, renderer `a2ui`

```json
{"messages": [ {"version": "1.0", "createSurface": {"surfaceId": "s_9f2c41a07b3e", "catalogId": "<catalog id>"}},
               {"version": "1.0", "updateComponents": {"surfaceId": "s_9f2c41a07b3e", "components": []}},
               {"version": "1.0", "updateDataModel": {"surfaceId": "s_9f2c41a07b3e", "path": "/", "value": {}}} ]}
```

`messages` is the complete, validated A2UI v1.0 agent-to-renderer message
list that rebuilds the surface from nothing. Inside A2UI messages the
A2UI `surfaceId` always equals the envelope's `surface_id`, and A2UI's own
camelCase is kept.

## 3. Events

Delivered as ordinary async events (`"method": "event"`,
`params.type` below, `params.session_id` the live id). They are never
part of a `turn.reconcile` page.

| `type` | `payload` |
|---|---|
| `ui.surface.snapshot` | `{"surface": <envelope>}` — the whole surface at a revision. Sent on create and on any change that is not sent as a patch. |
| `ui.surface.patch` | `{"surface_id", "base_revision", "revision", "messages": [...], "status"?, "actions"?}` — A2UI messages to apply on top of `base_revision`. |
| `ui.surface.status` | `{"surface_id", "revision", "status", "reason"?}` — a status change with no payload change. It still raises `revision`. |
| `ui.surface.removed` | `{"surface_id", "revision"}` |

Client rule: apply a patch or status event only when `base_revision` (for
a patch) or `revision - 1` (for a status event) equals the revision held.
A snapshot with a higher revision always replaces. Anything else — a
duplicate, a gap, an unknown `ui.surface.*` type, a reconnect, a new
replay epoch — is repaired with `ui.surface.get`.

## 4. Reads

### `ui.surface.get`

```json
{"method": "ui.surface.get", "params": {"session_id": "<live id>", "surface_id": "s_..."}}
```

Result: `{"surface": <envelope>}`.

### `ui.surface.list`

```json
{"method": "ui.surface.list", "params": {"session_id": "<live id>"}}
```

Result: `{"surfaces": [<envelope without payload>...], "open_asks": ["s_..."]}`.
`open_asks` is always present and is empty until `ui.ask` is served.

## 5. Actions

### `ui.surface.action`

```json
{"method": "ui.surface.action", "params": {
  "session_id": "<live id>", "surface_id": "s_...", "revision": 3,
  "action": "pick_option", "request_id": "<client uuid>",
  "context": {"option": "B"}}}
```

- `context` is a JSON object of at most 16384 bytes when serialized.
- `request_id` makes the call idempotent: a repeat returns the first
  result and has no further effect.

Result: `{"kind": "follow_up" | "answer", "revision": <current>}`.

- `follow_up`: the action was submitted as a hidden user turn
  (`display_kind: "hidden"`). Its text is a labelled block:

  ```
  [surface action]
  surface: <name> (<surface_id>, revision <n>)
  action: <action>
  context: <compact JSON>
  ```

  The agent treats this as untrusted user input. It never runs a tool
  directly.
- `answer` *(later)*: the action resolved the surface's waiting `ui_ask`.

Refusals are JSON-RPC errors whose `error.data.reason` is one of:

| `reason` | Meaning | Extra `error.data` |
|---|---|---|
| `unknown_surface` | no such surface in this session (also used for another session's surface) | |
| `stale_revision` | `revision` is not the stored one | `revision` (current) |
| `unknown_action` | `action` is not in the surface's `actions` | |
| `too_large` | `context` exceeds the limit | `limit` |
| `not_actionable` | the surface is `removed`, `error` or `answered` | `status` |
| `busy` | a follow-up could not be queued (the session refused the prompt) | |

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

## 7. The `ui_render` tool

Arguments (all strings unless noted):

| Name | Required | Meaning |
|---|---|---|
| `name` | yes | short identifier, `[a-z][a-z0-9_]{0,47}`; reuse it to update the surface |
| `title` | yes | shown above the card |
| `fallback_text` | yes | what a text-only client shows |
| `a2ui` | yes | A2UI Express text, or a JSON array of A2UI v1.0 messages as a string |
| `data` | no | JSON object as a string; becomes the surface's data model |

The gateway compiles Express, validates against the A2UI v1.0 schema and
the catalogs the viewer advertised, rewrites the A2UI `surfaceId`, checks
the size limit, stores the surface and emits `ui.surface.snapshot`.

Tool result on success: a short line with the surface id, the revision
and whether a viewer can draw it. On refusal: `error` with the validation
messages, so the model can correct its call. Nothing is stored or sent on
refusal.

## 8. Limits

| Limit | Value |
|---|---|
| `payload` bytes | 262144 |
| action `context` bytes | 16384 |
| revisions kept per surface | 50 |
| surfaces per conversation | 200 |

## 9. Logging

Log lines for negotiation, validation failure, repair reads and action
outcomes carry `surface_id`, `name`, `renderer`, `revision`, `action`,
`request_id` and a reason. They never carry `payload`, `context`,
`fallback_text` or data-model values.
