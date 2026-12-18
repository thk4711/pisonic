# Step 6: scene and asset transport

[Documentation home](README.md) · [Rendering overview](rendering.md)

The opt-in v2 API now publishes the shared Pi presentation. This is a host-tested
Pi implementation, **not ESP32 firmware or hardware qualification**. The control
contract is in [remote-protocol.md](remote-protocol.md); motion and event semantics
are in [esp32-remote-scenes.md](esp32-remote-scenes.md).

## Ownership and lifecycle

- `/Users/D033708/install/raspberry-radio/kitchen-radio-clean/lib/display/remote_assets.py`
  owns worker-local Pillow fonts, bounded rasterization and RGB565 conversion.
- `/Users/D033708/install/raspberry-radio/kitchen-radio-clean/lib/remote_publication.py`
  owns the replaceable generation queue, atomic writer and asset retention.
- `/Users/D033708/install/raspberry-radio/kitchen-radio-clean/radio_web/scene_protocol.py`
  owns format validation and bounded, non-symlink regular-file reads. It imports
  neither Pillow nor the hardware/audio stack.
- `/Users/D033708/install/raspberry-radio/kitchen-radio-clean/radio_web/remote_read_model.py`
  owns a watcher/condition shared by loopback and LAN listeners. Closing a replaced
  LAN listener cancels its waiters without stopping the shared watcher.

The display worker submits immutable scenes and prepared RGB background bytes.
There is one encoding job plus one replaceable pending job. A superseded job
cannot publish its manifest. A separate small writer publishes control changes
without waiting for encoding; the control callback does not acquire the writer's
filesystem lock. No HTTP scene request calls the player socket or an audio backend.
Publication ingress rejects older control revisions, including delayed metadata
samples; their completed-loop heartbeat can still update liveness.

`/run/pisonic-remote` is volatile, owned by the player, mode `0750`, group
`radio-web`. Every asset and atomic snapshot replacement has mode `0640` and the
same group, including after restart. The directory is not writable by the web
user or other users. No assets go into Git, `/data`, or ESP32 persistent flash.
The player clears old publications on enabled startup. Disabled startup removes
the old manifest and writes only a zero-byte `disabled` marker: no encoder,
publication workers, or remote assets are created. Unsupported/unwritable
publication fails without disabling audio or the independent control API.

## HTTP

All endpoints are under `/api/v2/remote`, trusted-LAN/passwordless, without CORS.
Only GET is supported here, with no request body:

| Endpoint | Result |
| --- | --- |
| `/scene` | Current complete state/scene envelope; scene can be null while first generation is pending. |
| `/updates?cursor=<opaque>&wait_ms=10000` | Same envelope after change or timeout. Both parameters are optional; absent/empty cursor returns immediately. |
| `/assets/<64-lowercase-hex-id>` | Immutable binary payload referenced by a published scene. |

Unknown/duplicate query keys, malformed numbers, waits outside 0..10000 ms,
overlong cursors, and non-opaque asset IDs are rejected. Queries are accepted
only for `/updates`. Cursors are opaque SHA-256 strings covering instance, public
control state, scene cursor/revision and the date label. They are not session or
volume-ownership tokens and survive web restarts when publication is unchanged.
Wire scene revisions/cursors are publisher-owned and cover date-asset changes
as well as internal scene changes; they need not equal the internal Pi counters.

JSON retains `{version:2, ok, code, data}` and `Cache-Control: no-store`. Successful
`data` contains `server_instance`, `cursor`, `changed`, `player_available`,
`snapshot_age_ms`, `scene_age_ms`, `sent_ms`, `state`, and `scene`. Timeout returns
the same complete state/scene with `changed:false`, current age and send time.
It never rebases a scroll, toast, OSD or fade timestamp. Use `/time` for the
four-timestamp clock mapping before interpreting the Pi monotonic timestamps.

`snapshot_age_ms` is time since the last **completed metadata-loop heartbeat**,
not since a web request or file rewrite. After 10 seconds without that heartbeat,
responses are 503 `player_unavailable`, optionally with explicitly stale data and
`player_available:false`; downloads also stop. Missing/corrupt snapshots fail
closed. `scene_age_ms` measures age of the encoded scene's clock sample, not
player health: a static scene may legitimately be older. Controls can be newer
than the last complete artwork scene. Check its `control_revision` separately.

Downloads carry `Content-Length`, an ETag equal to the quoted ID,
`X-Content-SHA256` equal to the raw-payload checksum, and
`Cache-Control: public, max-age=31536000, immutable`. Exact `If-None-Match` returns
304 without a body. Unknown/evicted, wrong-size or corrupt assets return 409
`resync_required`; refetch `/scene`, check the instance and stage again. Cached
assets alone never establish that a player is available. Restart requires fresh
capabilities/state/session synchronization.

Four concurrent long polls and two concurrent downloads have separate admission
pools from the eight short remote/control handlers. Slots cover response writes,
not just loading a file. Global request-rate and 32-connection-per-listener bounds
still apply. Parsing is limited to two seconds; response sockets use the existing
15-second timeout, above the ten-second poll maximum. Shutdown wakes waiters.

## Binary format 1

Each descriptor contains exactly `id`, `version` (1), `format`, `width`, `height`,
`stride`, `length`, and `sha256`. Payloads contain no header and no compression.

- `rgb565be`: row-major, top-left origin, two bytes per pixel, high byte first;
  `stride = width * 2`. R/G/B are truncated to 5/6/5 high bits as by the existing
  Pi packer. Background includes prepared artwork/scrims, **not** text or overlays.
- `a8`: row-major unsigned 8-bit coverage; `stride = width`. Straight alpha:
  color is separate from coverage and is not premultiplied. Transparent padding
  preserves Pillow's left/top bearings rather than clipping ascenders/descenders.
- `length = stride * height`. Validate dimensions, format, multiplication and
  limits before allocating. Validate exact length and checksum before use.
- `sha256` hashes raw payload. `id` hashes UTF-8 compact JSON
  `[1,format,width,height]`, then one LF byte, then the payload. Hashes therefore
  distinguish equal byte strings interpreted with different dimensions/formats.

Only 240x280 rectangular ST7789 and 240x240 round GC9A01 compose geometry is
accepted. Rotation is 0 or 180 and is applied once at output; panel GRAM offsets
are not part of asset pixels. Unsupported geometry/format is rejected.

## Text, labels and composition

Metadata rows carry bounded text, truncation flag, Pillow bounding box and
fractional advance, ordered layers, viewport, elapsed-time motion, edge-fade width
and circular clipping flag. Layer `offset` is relative to Pillow's text origin;
each layer supplies an asset, RGB color and opacity. Restore the background before
composing a changed region. Draw drop shadow, optional adaptive outline, then
text; retain that order when layers overlap. Adaptive shadow opacity comes from
the artwork-dependent scene, not an ESP32 estimate. Edge fades apply at the
moving viewport, never inside an immutable text mask.

For fitting rows center the measured width in the viewport. For scrolling rows
start at viewport X and add the shared motion position. Vertically use viewport
Y plus half the spare row height minus the Pillow top bearing. Add the layer
offset to that text origin. Clip to the row viewport and, for round panels, the
declared circle. Use the existing scene layout/theme for idle gradients, source
badge, play/pause primitives, toast pill, and bar/arc volume geometry. The Pi
renderer remains the visual reference; the ESP32 compositor is Step 9.

Source, idle source, preset toast, date and `VOL` are rasterized labels. Four
small fixed-cell atlases (`small`, `title`, `status`, `idle`) provide `0123456789:%`,
cell dimensions, glyph index, bounding box and advance. Glyph pixels begin at
cell X+2, Y+2 relative to their Pillow origin. These support HH:MM and volume
percentages without a font engine. Date is interpreted/rasterized on the Pi;
midnight changes publication identity even if control state is unchanged.

Existing Apache-2.0 Roboto Condensed fonts and broadcaster-art policies apply;
see [asset policy](../assets.md). Input text is limited to 256 characters, nonprintable
characters are removed, and suffix characters are dropped until width plus
padding fits 1024 pixels. `truncated:true` makes this deliberate limitation
visible. Overflow is recomputed for the transmitted strip. Local Pi text is not
silently changed by this transport-only safety policy.

### Blend rounding and tolerance

For coverage `m` and layer opacity `o`, effective alpha is `(m*o+127)//255`.
Each RGB channel is `(background*(255-alpha)+foreground*alpha+127)//255`.
Apply viewport fade to coverage using the same rule. Expand RGB565 channels by
bit replication (5-bit: `(v<<3)|(v>>2)`, 6-bit: `(v<<2)|(v>>4)`) before blending,
and pack to RGB565 only at output, not after every layer.

Unblended RGB565 expansion differs from RGB888 by at most 7/3/7 channel levels.
For common geometry/coverage, allow 16/8/16 levels against the Pi RGB888 reference
after final packing; this covers background and output quantization plus integer
rounding. Adaptive-outline overlap and separately assembled digit kerning are
not claimed byte-identical to Pillow. Step 9 must compare actual composed pixels
and record any additional visual tolerance rather than masking geometric errors
with a large global threshold.

## Bounds and retention

| Resource | Bound |
| --- | --- |
| Scene JSON | 32 KiB |
| Stored state + scene snapshot | 40 KiB |
| Single asset protocol ceiling | 512 KiB (geometry imposes tighter actual sizes) |
| Unique payloads referenced by one scene | 448 KiB, at most 64 assets |
| Metadata strip / atlas | 1024x128, at most 256 input characters per label |
| Encoder byte LRU / fonts | 448 KiB / 8 font objects |
| Background job input | At most two 240x280 RGB888 buffers per job |
| Volatile retained asset store | 4 MiB / 256 assets |
| Download grace | 15 seconds after retirement |

Current and previous asset sets are pinned. Newly generated assets precede the
atomic snapshot; superseded/unreferenced assets are reclaimed after grace. A full
store rejects a new scene rather than evicting promised downloads. Controls still
publish with the last complete scene. If the first generation fails, scene is
null; remote controls remain available and the receiver must show local fallback.

Two worst-case scene sets use 896 KiB, leaving 128 KiB within the proposed 1 MiB
ESP32 live/staged/scratch budget. The receiver must account for deduplicated
assets, manifests, downloads and scratch before allocation; this is not measured
PSRAM/heap qualification. Pi job/cache/writer buffers are separately bounded,
but total Python/Pillow process RSS must be measured on the appliance.

## Qualification

Host tests cover both real Pi panel scene exporters, binary bytes and metrics,
reuse, long text, corrupt files, traversal/symlinks, superseded jobs, write failure,
retention pressure, permissions/restart, fresh/stale state, disabled mode, real
HTTP/Unix-socket control concurrency and shutdown. A 50 ms watcher is implemented.
The host probe reports end-to-end control-publication latency and idle **process**
CPU, not isolated watcher CPU or Pi performance.

Run the existing test
`/Users/D033708/install/raspberry-radio/kitchen-radio-clean/tests/test_remote_publication.py::test_watcher_latency_and_idle_cpu_sample`
with pytest `-q -s` on the Pi as well. Measure service CPU/RSS and command latency
under art churn and downloads on the actual appliance before accepting the
cadence. Native ESP32 consumption, rendering comparison and performance remain
Steps 9–12; no firmware is included in this increment.
