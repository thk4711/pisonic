# Remote control protocol — version 2

[Documentation home](README.md) · [Rendering overview](rendering.md)

This is the normative v2 control contract, extended by the Step 6
[presentation transport](esp32-remote-transport.md). ESP32 firmware is not yet
shipped. The existing `/api/v1/player` contract is unchanged.
MUST/SHOULD describe server requirements and client obligations respectively.

## Availability and security

The player MUST default to disabled. Set `[remote] enabled = true` in the
appliance's `/etc/radio/device.ini` override and restart the player to enable it.
The shipped `radio.conf` also declares the disabled default. Disabled operations
return 404 `remote_disabled`; a missing player returns 503 `player_unavailable`.
No new administration UI or persisted session data is introduced.

HTTP uses the existing trusted-LAN listener, port 8080, without authentication
or CORS permission headers. Client/session identities and volume tokens are
concurrency identifiers, NOT authentication. Anyone on this LAN can create a
session and control the radio. Never expose this service to an untrusted network.
The API MUST NOT expose paths, stream URLs, credentials, raw backend exceptions,
or other clients' ownership tokens. JSON responses use `Cache-Control: no-store`;
immutable presentation assets use the caching rules in the transport contract.

## Framing and validation

All routes are under `/api/v2/remote`. POST requires exactly one Content-Type
header identifying `application/json` (parameters allowed). Request bodies are
UTF-8 JSON objects, at most 2048 bytes. Duplicate keys, non-finite numbers,
unknown fields, wrong types, and unknown operations MUST be rejected. Booleans
are not integers. Control GET accepts no body or query parameters. Only the
Step 6 `/updates` endpoint accepts bounded `cursor` and `wait_ms` query parameters.

Identifiers match `[A-Za-z0-9._:-]{1,128}`. Sequence numbers are integers in
1..9007199254740991, strictly increasing within a session. Generations are
nonnegative integers. Volume levels are integers in 0..100; the player applies
its logical volume ceiling once. Pickup samples are finite numbers in 0..100.

Local transport uses the existing root-owned, group-restricted Unix socket,
one newline-terminated JSON request and response per connection, maximum 4096
bytes including newline. A v2 request has exactly `version: 2`, `operation`
(endpoint suffix), and `payload` (the validated HTTP object). Legacy unversioned
`action`/`args` requests and their four-field responses remain unchanged.

Every v2 response has exactly `version` (2), `ok` (Boolean), `code` (safe enum),
and `data` (operation-specific object). Unexpected local responses fail closed.
No automatic transport retries are performed by the web service.

## Operations

| Method | Suffix | Request and successful data |
| --- | --- | --- |
| GET | `/capabilities` | No payload. Returns `server_instance`, `protocol`, `presets`, `preset_revision`, `volume_ceiling`, `panel`, `scene_format`, `features`, `limits`. |
| POST | `/sessions` | `server_instance`, `client_id`; optional `session_id` for renewal. Returns `server_instance`, `client_id`, `session_id`, `expires_in`. |
| GET | `/state` | No payload. Returns the state described below. |
| POST | `/commands` | Identified typed command below. Returns command result below. |
| GET | `/time` | No payload. Returns `server_instance`, `received_ms`, `sent_ms` in the player's monotonic epoch. |
| GET | `/scene` | Published state/scene envelope; never uses the control socket. |
| GET | `/updates` | Bounded wait, at most ten seconds; see the transport contract. |
| GET | `/assets/<id>` | Validated immutable RGB565 or A8 bytes; see the transport contract. |

`presets` contains at most six `{index, name}` entries, 1-based, names truncated
to 80 characters with control characters removed. Disabled internet radio gives
an empty list. The opaque instance-scoped `preset_revision` describes the loaded
order, not draft web edits. A player restart changes the instance and revision.
`panel` gives width, height, shape (`rect`/`round`). Unknown geometry is null.
When publication starts for a supported panel, `scene_format` is 1 and
`features.scenes/assets/updates` are true. Publication failure or unsupported
geometry leaves these false and format null; controls remain independent.
Additional presentation limits advertise scene/asset/aggregate bytes, asset
count, text bounds, wait duration and download/waiter concurrency. First scene
generation is asynchronous and `/scene` may initially contain a null scene.

`/time` supports a four-timestamp exchange: client records send/receive times,
server returns receive/send times. Estimate offset and uncertainty using round
trip delay; never compare unrelated monotonic epochs without correlation.

## Sessions, limits, heartbeat

The player holds at most four sessions, one per client. Creation replaces that
client's session, invalidates ownership and cancels queued old commands; work
already started cannot be undone. Creation/renewal never changes volume, power,
or station. The player generates session IDs. Renewal requires the current ID;
an expired/replaced ID cannot resurrect a session. Renew at least every 60 seconds
while idle. Admitted commands and exact retries also renew the 300-second idle
lifetime. Session expiry does not mute or otherwise change effective settings.

If session creation's response is lost, create a replacement and resynchronize;
do not replay commands from the lost session. Creation itself is not deduplicated.
After any player restart, fetch capabilities/state and register afresh. There is
no durable exactly-once guarantee across restarts or session replacement.

Limits: 32 waiting commands plus one running; 128 completed identified results
shared across sessions. Remote player admission uses a global 100 request/sec,
burst 100 bucket, creation/renewal 2/sec burst 4, and each session's new commands
25/sec burst 5. HTTP admission independently limits requests to 100/sec burst
100 and eight short v2 handlers, plus separate pools of four long polls and
two downloads. Buckets use monotonic time and bounded
storage. Rate limits return 429; queue/session exhaustion returns 503. Clients
SHOULD send at most 20 volume commands/sec, keep one command in flight and one
coalesced latest volume level, and maintain bounded ordered button/switch events.
Each HTTP listener additionally limits connections to 32 before header parsing;
overflow connections close without a response. The local panel keeps one ticket,
16 ordered pending edges with two-second expiry, and the latest filtered volume
sample. Dropped/expired edges and last completion code are diagnostic fields.

Local filtering uses an EMA coefficient of 0.35, one-point movement/quantization
hysteresis, and 50 ms stable press/release and switch qualification. AIN1 release
requires the pull-up region above the configured button maximum; inter-band gaps
are unavailable samples, not release. A button-band change without release cannot
produce another press. Fault recovery reseeds the knob and requires fresh movement.
These are host-tested defaults, not substitutes for measured ADC noise traces.

## Command envelope

Every command object has exactly `server_instance`, `client_id`, `session_id`,
`sequence`, `command_id`, `action`, and `args`. IDs are scoped to the session.

| Action | Exact args |
| --- | --- |
| `power` | `on`: Boolean logical power, not a raw switch reading |
| `preset` | `index`: 1..6, `preset_revision`: capability revision |
| `volume_acquire` | `volume_generation`, `previous`, `position` |
| `volume` | `token`: returned acquisition token, `level`: 0..100 |

Pickup requires fresh deliberate movement of at least one percentage point,
crossing the observed effective volume or approaching within one point. The
client MUST filter noise and reset movement history after target changes or
reconnection; a moving target across a stationary knob is not a pickup. Samples
are capped to the logical domain before submission. Acquisition checks the
observed volume generation at application time and changes ownership, not level.
It returns a new token when ownership changes. Subsequent volume updates require
that token AND the same live session. Own acknowledged level updates preserve
ownership; another owner's acquisition invalidates it, even at the same level.
Power, source, and metadata changes do not invalidate volume ownership.

New power/preset events use Pi FIFO dispatch ordering, not client timestamps or
global optimistic revisions. Presets are rejected in standby. Wake resumes the
selected source if supported. Same-value power/volume writes do not restart
playback. A deliberate new same-preset press restarts it and its toast.

The first admission assigns a two-second **start** deadline. A started operation
is never cancelled or repeated because a waiter times out. HTTP waits at most
0.25 seconds for completion; incomplete commands return 202 `pending`. Retry the
exact envelope and arguments to recover the original ticket/result. Retries do
not extend start deadlines. Changed arguments/sequence for a retained command ID
return `identity_conflict`. Sequences older than the accepted watermark and no
longer retained return `expired_sequence`, never execute again. Do not reuse IDs.
Admission failures (busy/rate-limited/invalid/stale) do not consume a sequence.

## State and results

State fields: `server_instance`, `revision`, `volume_generation`,
`power_generation`, `source_generation`, `volume` (nullable integer), `power`,
`preset` (nullable index), `active_source` (nullable safe ID), `playing` (nullable
observed Boolean). No token or raw physical input is in public state.

Command result data has `identity` (the five identity fields), `status`
(`pending`, `accepted`, `failed`), `state`, and `token` (nonempty only for successful
acquisition). Completed state is captured at application completion and retained
unchanged with the result. GET state is the latest state; pending and pre-admission
failures show current state. Accepted means dispatch/application succeeded, not
that audio was observed. Clients MUST NOT restore stale cached ownership tokens
after seeing a newer generation/owner conflict; refetch state and requalify pickup.

## Status codes

| HTTP | Codes |
| --- | --- |
| 200 | `accepted` |
| 202 | `pending` |
| 400 | `invalid_request`, `invalid_json`, `invalid_identity`, `invalid_deadline` |
| 404 | `not_found`, `remote_disabled` |
| 405 | `method_not_allowed` |
| 409 | `stale_instance`, `stale_session`, `stale_presets`, `stale_volume`, `pickup_required`, `ownership_conflict`, `identity_conflict`, `expired_sequence`, `expired`, `power_off`, `source_disabled`, `command_failed`, `resync_required` |
| 413 | `request_too_large` |
| 415 | `unsupported_media_type` |
| 429 | `rate_limited` |
| 500 | `internal_error` |
| 503 | `busy`, `session_limit`, `shutdown`, `player_unavailable` |

Control errors outside command admission have empty `data`. Presentation 503
may include explicitly stale data with `player_available:false`. Malformed/unknown local
responses map to `player_unavailable` without exposing their content. A 503 or
broken connection after submission is ambiguous: recover using the SAME identity,
never create a new command to retry a preset/power change.