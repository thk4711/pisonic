# Pi-side rendering and asset publication

[Documentation home](README.md)

The Pi publishes reusable artwork, text assets and scene descriptions, not video
streams or a remote framebuffer. Audio decoding, source integration and metadata
interpretation remain on the appliance. Client-side rendering and input handling
are outside this repository's scope.

## 1. The Raspberry Pi decides what to show

The player remains authoritative for station/source, playback, power and volume.
The display worker interprets source-specific metadata, chooses artwork, prepares
the background, and creates an immutable **scene** describing layout, colors,
text rows, clipping areas and timed effects.

The same scene feeds the Pi's local renderer and the remote asset encoder. The Pi
continues composing complete frames for its own SPI display. HTTP handlers do not
fetch artwork or render frames in the audio command path.

## 2. The Pi turns expensive content into reusable assets

- **Backgrounds/artwork:** prepared on the Pi, packed as big-endian **RGB565**
  (two bytes per pixel). A full 240×280 background is 134,400 bytes.
- **Text:** Pillow fonts produce **A8 masks** (one coverage byte per pixel),
  including outlines/shadows. Scenes carry colors, positions and layer order;
  clients need not ship fonts or parse artist/title separators.
- **Digits:** reusable masks/metrics for `0123456789:%` allow clock/percentage
  composition without downloading a new text bitmap every minute or volume step.
- **Scene JSON:** panel geometry, asset IDs, viewports, motion speed/start times,
  fades, overlay deadlines, playback/power state and a correlated Pi wall-clock sample.

Assets are content-addressed by hashes and reused when unchanged. Scrolling does
not generate new artwork every frame. A volume overlay may change timing and
state without regenerating unchanged background or song text.

## 3. Transport publishes complete, bounded generations

The Pi writes assets and atomically publishes a manifest under the volatile
`/run/pisonic-remote` directory. The web process reads this publication without
calling into audio backends. No rolling artwork cache is stored in the Pi's
persistent data partition.

Clients get `/scene`, follow `/updates` with an opaque cursor and a bounded long
poll (up to ten seconds), and download missing `/assets/<id>`. They must validate
format, geometry, length/hash and available memory before accepting assets, and
keep the old complete scene visible until a new complete scene is ready.

One scene references at most 448 KiB of unique assets. Clients must budget for
live and staged scenes, downloads and scratch storage. Protocol bounds do not
establish measured client memory or network performance.

## 4. Scenes describe elapsed-time animation

Scenes carry viewports, ordered text/shadow layers, fades, clock digits and
overlay deadlines. The Pi renderer remains the visual reference; the
[transport contract](scene-transport.md) specifies composition and blending rules.

Animation is based on elapsed time, not frame count. The `/time` exchange maps
client monotonic time into the Pi's time domain. Slow/dropped frames reduce
smoothness but must not change scrolling speed or extend expired overlays.
Pi and client raw uptimes are not directly comparable. Date/timezone
interpretation stays with the Pi.

## 5. Inputs travel back as commands, not pixels

Clients send identified commands to the Pi. The Pi serializes local and remote
inputs and returns accepted state. Volume uses **soft takeover**: an unowned knob
must reach/cross the current volume before gaining control, avoiding sudden jumps.
Connecting a client alone must not change volume, preset or power state.

## Enable the Pi API only on a trusted LAN

The Pi defaults to `[remote] enabled = false`. To exercise the API, set the
following in the appliance's absolute override file `/etc/radio/device.ini`
and restart the player service:

```ini
[remote]
enabled = true
```

The endpoints use port 8080 without authentication. Anyone who can reach them
can control the appliance. Client/session identifiers are concurrency tools, not
passwords. Never forward this port to the internet. Enabling the API does not add
a headless-Pi rendering implementation; remote-only Pi operation remains a
separate roadmap step.

See [shared scenes](shared-scenes.md), [transport](scene-transport.md)
and the [control protocol](remote-protocol.md) for precise contracts.
