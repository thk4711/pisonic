# How the rendering is divided between Pi and ESP32

[Documentation home](README.md)

The design is **hybrid rendering**, not video streaming or a remote framebuffer.
The Pi prepares expensive artwork and text once; the ESP32 is intended to reuse
those assets while drawing animation locally. The remote does not decode music,
contact Spotify/MPD/AirPlay itself, or generate fonts from metadata strings.

```text
Raspberry Pi (implemented)                         ESP32-S3 (intended pipeline)
─────────────────────────                         ────────────────────────────
Audio backends → playback state
Artwork + interpreted title/artist
           ↓
Display worker: immutable scene
           ├→ Pillow composition → Pi's own SPI LCD
           ↓
Asset encoder: RGB565 backgrounds
               A8 text/outline masks
               digit atlases
           ↓
Atomic publication in /run/pisonic-remote
           ↓
HTTP :8080 /api/v2/remote ──Wi-Fi──→ scene + missing assets → PSRAM cache
           ↑                                      ↓
           │                               local time-based compositor
           │                                      ↓
           │                               RGB565 pixels → SPI → ST7789
           │
           └──── commands/state ───── ADS1115 knob/buttons + standby switch
```

**Implementation boundary:** Pi scene generation, encoding, publication and HTTP
routes exist. The ESP32 currently has only bounds checks and pure motion/blending
primitives. Its Wi-Fi client, asset cache, full compositor and LCD drivers **do not
exist yet**. The diagram describes where those remaining pieces belong.

## 1. The Raspberry Pi decides what to show

The player remains authoritative for station/source, playback, power and volume.
The existing display worker interprets source-specific metadata, chooses artwork,
prepares the background, and creates an immutable **scene**: a description of the
layout, colors, text rows, clipping areas and timed effects.

The same scene feeds the Pi's local renderer and the remote asset encoder. The Pi
continues composing complete frames for its own SPI display. That display and
the remote's display have independent buses and power/control assemblies.
HTTP handlers do not fetch artwork or render frames in the audio command path.

## 2. The Pi turns expensive content into reusable assets

- **Backgrounds/artwork:** prepared on the Pi, packed as big-endian **RGB565**
  (two bytes per pixel). A full 240×280 background is 134,400 bytes.
- **Text:** the Pi's existing Pillow fonts produce **A8 masks** (one coverage byte
  per pixel), including outlines/shadows. The scene carries colors, positions and
  layer order. The ESP32 need not ship the font or parse artist/title separators.
- **Digits:** reusable masks/metrics for `0123456789:%` allow local clock/percentage
  composition rather than downloading a new text bitmap every minute or volume step.
- **Scene JSON:** panel geometry, asset IDs, viewports, motion speed/start times,
  fades, overlay deadlines, playback/power state and a correlated Pi wall-clock sample.

Assets are content-addressed by hashes and reused when unchanged. A scrolling row
does not generate new artwork every frame. A volume overlay may change timing and
state without regenerating the unchanged background or song text.

## 3. Transport publishes complete, bounded generations

The Pi writes assets and atomically publishes a manifest under the volatile
`/run/pisonic-remote` directory. The web process can read this publication without
calling back into audio backends. Nothing is stored in the Pi's persistent data
partition or the ESP32's flash as a rolling artwork cache.

The intended ESP32 client gets `/scene`, follows `/updates` with an opaque cursor
and a bounded long poll (up to ten seconds), and downloads missing `/assets/<id>`.
It must validate format, geometry, length/hash and available memory before accepting
assets. It should keep the old complete scene visible until a new complete scene
is ready, rather than displaying half a generation.

One scene references at most 448 KiB of unique assets. Live and staged scenes plus
scratch are budgeted at 1 MiB within the reference 2 MiB PSRAM. These are enforced
protocol/design bounds, **not measured Wi-Fi/compositor heap performance**.

## 4. The ESP32 will draw and animate locally

The compositor will crop scrolling masks into viewports, blend shadows/text and
overlays over the background, perform fades, compose clock digits and pack RGB565
for the native ESP-IDF ST7789 SPI driver. Correct color order, inversion, rotation
and the reference +20 Y offset still require testing on the actual 240×280 panel.

Animation is based on elapsed time, not frame count. The `/time` exchange maps
ESP32 monotonic time into the Pi's time domain. Slow/dropped frames reduce smoothness
but must not change scrolling speed or extend expired overlays. Pi and ESP32 raw
uptimes are not directly comparable. Date/timezone interpretation stays with the Pi.

The current C++ primitives implement motion trajectories, coverage blending and
RGB565 conversion. They are **not a complete renderer**. Offline/setup screens,
DMA buffer ownership and network-loss behavior are still roadmap work.

## 5. Inputs travel back as commands, not pixels

The intended ESP32 driver reads its own ADS1115, filters/debounces controls, and
sends identified commands to the Pi. The Pi serializes local and remote inputs
and returns accepted state. Volume uses **soft takeover**: moving an unowned knob
must reach/cross the current volume before it gains control, avoiding sudden jumps.
Connecting a remote alone must not change the volume, preset or power state.
The defaults button resets only the remote's user configuration—not the Pi—and
its actual GPIO/NVS implementation is still missing.

## Enable the Pi API only on a trusted LAN

The Pi defaults to `[remote] enabled = false`. To exercise its implemented API,
set the following in the appliance's absolute override file `/etc/radio/device.ini`
and restart the player service:

```ini
[remote]
enabled = true
```

The endpoints use port 8080 without authentication. Anyone who can reach them
can control the appliance. Client/session identifiers are concurrency tools, not
passwords. Never forward this port to the internet. Enabling the API does not add
the missing ESP32 client or a headless-Pi rendering implementation; remote-only
Pi operation remains a separate roadmap step.

See [shared scenes](esp32-remote-scenes.md), [transport](esp32-remote-transport.md)
and the [control protocol](remote-protocol.md) for precise contracts.
