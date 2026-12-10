# Push protocol: telling the app that something needs its owner

Two ways for the app to hear about a change while it is not on screen. Both end in the same place:
the app fetches `GET /api/selfbuild/runs` and posts its own notifications (`ImprovementSync`).
Neither carries the text of a notification.

| | Who holds the connection | Needs |
|---|---|---|
| **Stay connected** | The app's keep-alive service keeps the gateway socket open | Nothing on the gateway: it is the existing `selfbuild.run` event (self-build-protocol §5) |
| **Firebase (FCM)** | Google | A Firebase project: `google-services.json` in the app build, a service account on the gateway |

The 15-minute background check stays as the fallback for both.

## 1. `GET /api/push`

What this gateway can do. Same auth as every other dashboard REST call.

```json
{"providers": {"fcm": {"available": true, "project_id": "hermes-1234"}},
 "devices": [{"id": "…", "provider": "fcm", "app": "com.ryderdavid.hermes_you.compose",
              "name": "Fold8", "updated_at": 1796930000.0}]}
```

`fcm.available` is false, and `project_id` null, when `push.fcm` is not configured or its service
account cannot be read. Tokens are never returned. A gateway without this route answers 404: the
app then offers only "Stay connected".

## 2. `PUT /api/push/devices/{device_id}`

Registers or refreshes one device. `device_id` is a random id the app makes once per install
(`[A-Za-z0-9_-]{8,64}`), not a hardware id.

Body: `{"provider": "fcm", "token": "<registration token>", "app": "<package>", "name": "<model>"}`

- `200 {"device": {id, provider, app, name, updated_at}}`.
- `400` for an unknown provider, a bad id or an empty token.
- `409 {"detail": "…"}` when the provider is not available on this gateway.
- The app's Firebase project must be the gateway's: the app sends its own `project_id` in the body
  when it has one, and a different one is `409`.

The app calls this when the setting is turned on, when Firebase gives it a new token, and once a
day while the setting is on.

## 3. `DELETE /api/push/devices/{device_id}`

`204`, also when the device is unknown. The app calls it when the setting is turned off.

## 4. The message

A **data-only** FCM message, high priority, to every registered device of the profile:

```json
{"type": "selfbuild.run", "run_id": "sb_…", "state": "ready"}
```

Sent when a run reaches a state that waits on, or reports to, the owner: `needs_input`, `ready`,
`failed`, `promoted`, `rolled_back`, and a failed promote (state `ready` with an error). Not sent
for `filing`, `working`, `checking`, `building`, `promoting` or `abandoned`.

The app treats any message with a `type` it knows as "sync now" and reads the truth from the
gateway. An unknown `type` is ignored.

A token Google reports as unregistered (`UNREGISTERED`, or `404`) is dropped from the registry.
Any other send failure is logged and never fails or delays the run.

## 5. Gateway config

```yaml
push:
  fcm:
    service_account: ~/.hermes/secrets/firebase-service-account.json
```

The project id is read from that file. With no `push.fcm.service_account`, nothing is sent and
`fcm.available` is false.
