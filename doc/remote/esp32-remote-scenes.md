# Step 5: shared scene and motion contract

[Documentation home](README.md) · [Rendering overview](rendering.md)

This is the internal Pi presentation contract, not a shipped ESP32 feature.
The implemented [Step 6 transport](esp32-remote-transport.md) defines the separate
wire encoding, bounded publication and retention.

## Ownership and replay

- `/Users/D033708/install/raspberry-radio/kitchen-radio-clean/lib/display/scene.py`
  contains frozen records and publisher-owned revision tracking, with no Pillow,
  hardware, backend or control-state dependency.
- `/Users/D033708/install/raspberry-radio/kitchen-radio-clean/lib/display/motion.py`
  defines pure elapsed-time trajectories, pause accounting and fade progress.
- `/Users/D033708/install/raspberry-radio/kitchen-radio-clean/lib/display/display_control.py`
  captures input state, prepares/publishes a scene on the display worker and
  schedules the sole SPI writer. Pixel helpers remain in
  `/Users/D033708/install/raspberry-radio/kitchen-radio-clean/lib/display/display_rendering.py`.
  This keeps the new state/motion contract separate from hardware pixel rendering;
  it does not introduce another renderer dependency or worker in the audio path.

`snapshot_scene()` is display-worker-only, not an HTTP handler. `scene_assets()`
copies the bounded map of immutable RGB background bytes. Record both together
on that worker. A separately configured renderer calls
`render_scene(scene, assets, pi_monotonic_now)` without accessing live metadata,
backend state or artwork files. It must have matching layout/theme/fonts; a
mismatch is rejected. Rotation is validated against that configuration and
applied at the existing final panel push, not twice during composition.

The scene includes interpreted primary/secondary strings, font names/sizes and
metrics, colors, shadow strengths, row viewports, layout/theme identity, source
label, playback/power state, screen mode, background identity and overlay events.
The Pi keeps its existing source-specific text splitting; receivers do not parse
radio title separators. Text strips are now exported by the Step 6 encoder.

## Identities

| Field | Meaning |
| --- | --- |
| `server_instance` | Pi process epoch; never compare counters across restarts |
| `control_revision` | Last correlated control revision; not a display asset version |
| `revision` | Scene content/event changes, not each animation sample |
| `cursor` | Changes in scene, correlated control revision or wall-clock correction |
| background ID | SHA-256 of prepared RGB bytes; separate from control changes |
| row asset ID | Hash of interpreted text, font/style/metrics and adaptive shadow |
| layout/theme revision | Stable hashes of immutable layout/theme values |

No animation sample, repeat metadata poll or OSD value change regenerates
unchanged background/row content. OSD events can change motion pause state while
retaining row asset identity. Scene replay never rearms any event. The internal
cursor feeds Step 6; the HTTP update cursor is separately derived from complete
published state. Wire scene revisions also cover transport-only date assets.

## Time and motion

All animation timestamps are Pi monotonic seconds. The future remote must map
its clock using the existing v2 four-timestamp time exchange and account for
uncertainty; raw ESP32 uptime is never comparable to Pi uptime.

Each row bounces between `0` and `-overflow`. Overflow is measured against the
rectangular safe width or the round panel's row chord, with the existing leading/
trailing text padding. Fitting rows stay centered. Motion specifies pixels/second,
start time, phase in seconds, initial left/right direction and endpoint dwell.
Default dwell is zero. Sampling at 10/20/30/60 Hz or skipping frames changes
smoothness, not speed or endpoints. Position is rounded only for pixel drawing.

While the volume OSD replaces the rows, their motion pauses. A second volume
event extends the current pause; completed pause duration is folded into one
accumulator. Text arriving under OSD starts at zero and waits for its deadline.
Recorded scenes are replayable forward from capture; compact pause state is not
an unbounded history for reconstructing times before capture.

`[ui] title_scroll_pps` and `artist_scroll_pps` accept 0..100 px/s. Both default
to **16 px/s provisionally**, pending Pi video measurement. Zero holds the row
at its start. These values are not derived from the nominal display-loop interval.
The existing `animations` option still disables decorative fades, not scrolling.

Volume/toast events contain start and expiry timestamps. Crossfade contains the
outgoing background ID, start and deadline. Expired effects remain expired even
when rendered again. Paused playback records an idle deadline; playing prevents
idle and an active OSD suppresses it. Toast is drawn last. Power-off produces an
off scene and prevents panel writes until a wake event.

Pi wall time is recorded as an ISO local timestamp with UTC offset and timezone
label, correlated to monotonic time. Receivers advance from that sample rather
than using their local timezone. A clock step over 0.5 s or zone/offset change
advances the cursor without regenerating content. A recorded fixed-offset sample
cannot predict future timezone/DST changes: refresh it from the publisher.

## Scheduling and bounds

Producer notifications wake the display event. Animation uses absolute 50 ms
deadlines; late frames are skipped rather than queued. Static screens wait for
the next independent overlay, idle, wall-minute or 30-second self-healing deadline.
Off waits are event-driven and shutdown wakes them. Repeated producer events are
throttled to the same frame budget; packed-frame deduplication remains in place.

Only current/outgoing background bytes and two row descriptors are retained.
Prepared RGB bytes are host replay resources, not a claim that ESP32 can retain
these uncompressed Python-side representations. Step 6 separately encodes RGB565
and A8 with bounded publication independent of transient renderer memory.

Host tests cover both panel layouts, independent replay instances, immutable
records, unchanged metadata, concurrent arrival during art preparation, cadence,
frame skipping, pauses, overlay priority, idle, rotation and self-healing. Actual
Pi speed calibration, SPI timing and ESP32 execution remain hardware gates.