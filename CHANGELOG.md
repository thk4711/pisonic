# Changelog

All notable changes to this project are documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

## [0.4.3] - 2026-12-26

### Build provenance
- Buildroot 2026.05.2 at `72d9d4fa636a371ef9eb99c92a735ce9f6d829d5`.
- shairport-sync development source at
  `78eb528bac5a8fd8cc4cfe5b5023cce43fb063a6`.
- go-librespot v0.9.0 source archive SHA-256:
  `9e4e1ab1871267ba5cace600a7b3025681b5177195ce9a246e5c91e63b021328`.

### Changed
- **Web control panel redesign and accessibility.** Replaced the top bar with a
  responsive desktop sidebar shell, compact mobile drawer, four-item mobile
  bottom tab bar, and shell-level Sign In / Sign Out controls with CSRF tokens.
  Visually separated Playback and Configuration section headings from menu items
  with a dedicated accent token, hairline rule, and indented item rail.
- **Visual design and accessibility preferences.** Refreshed light and dark
  color tokens to meet WCAG AA contrast, added dark-mode styling to
  `PiSonic-Logo.svg`, added support for reduced-motion, reduced-transparency,
  and high-contrast preferences, and enforced 44px touch targets.
- **Interaction and form ergonomics.** Redesigned the Now Playing stage with SVG
  transport icons, status pills, and readable source labels; added a shared
  accessible confirmation dialog for destructive resets (including AJAX
  equalizer reset); added keyboard arrow/reset controls and larger hit targets
  for parametric equalizer points; disabled ADC calibration capture until live
  WebSocket readings arrive with inline status hints instead of `window.alert()`;
  and moved Device settings Save/Restore controls inside the settings form
  before the Root Password card.

### Reliability
- **Supervisor MPD health monitoring.** `appliance_supervisor` now periodically
  probes MPD's protocol banner when internet radio is enabled, restarts
  `S50mpd` with exponential backoff after consecutive probe failures, and
  performs an immediate MPD health check when recycling the player after a
  heartbeat timeout.

### Fixed
- **MPD stream stalls and unresponsive stop handling.** Configured curl
  connect/low-speed timeouts and TCP keepalive in `mpd.conf` so stalled or
  dropped streams abort instead of hanging MPD; hardened `S50mpd` to verify
  the PID belongs to `mpd`, clean stale PID files, and escalate from SIGTERM
  to SIGKILL if MPD deadlocks; and added an unhealthy backoff window in
  `MPDService` after `mpc` timeouts so background polling fails fast while
  explicit user play/preset requests probe immediately.

### Security
- Documented a temporary `pip-audit` exception for `CVE-2026-137940`
  (`GHSA-rr9w-vmjp-9cg9`) in `pillow==13.0.0` while no upstream fix exists on
  PyPI, with regression tests enforcing that `PIL.ImageMath` remains unused
  across first-party code and that CI and target audit configs stay in sync.

## [0.4.2] - 2026-12-18

### Build provenance
- Buildroot 2026.05.2 at `72d9d4fa636a371ef9eb99c92a735ce9f6d829d5`.
- shairport-sync development source at
  `78eb528bac5a8fd8cc4cfe5b5023cce43fb063a6`.
- go-librespot v0.9.0 source archive SHA-256:
  `9e4e1ab1871267ba5cace600a7b3025681b5177195ce9a246e5c91e63b021328`.

- Keep Pi remote APIs and rendering contracts under `doc/remote/`.


### Reliability
- Keep the restart supervisor outside the player process group, so freeze
  recovery cannot kill the process responsible for restarting the appliance.
- Detect missing startup heartbeats and stalled/dead metadata, ADC, display
  and control workers; legitimate idle/standby waits remain healthy.
- Use monotonic heartbeat ages, bounded tmpfs recovery logs, and pre-recovery
  thread-stack capture. Player recovery leaves the separate web/helper services
  running, with bounded TERM-to-KILL escalation and crash backoff.

### Security
- Select verified native maintenance releases: OpenSSL 3.6.5, PCRE2 10.50,
  Expat 2.11.0, GLib 2.88.4 and FFmpeg 6.1.7; backport the GLib XML-state,
  Avahi client-limit and three BusyBox AWK/ash fixes. Keep source/license hashes
  and the stock Buildroot checkout intact.
- Update the same Raspberry Pi 6.12 LTS kernel family to 6.12.122 without
  changing the architecture, toolchain or board configuration. Correct its
  numeric CPE version and retain both USB interface-name patches. Renewed
  hardware and native/CVE release qualification remain required.
- Preserve NumPy's authentic source distribution metadata during its Meson
  target installation, fixing the missing-version failure without weakening
  the target Python audit.
- Keep native I²C diagnostic binaries but omit I²C-tools' unused legacy Python
  smbus extension. The application uses the audited smbus2 package; no non-PyPI
  audit exception is introduced.
- Upgrade the development-only filelock dependency to 4.3.0 with regenerated
  hashes, fixing the lock acquisition, recovery and file-handling vulnerabilities
  reported by Dependabot. The appliance runtime dependencies are unchanged.
- Upgrade Pillow to 13.0.0 and Requests to 2.34.2; backport their verified
  Buildroot recipes plus urllib3 2.8.0, certifi 2026.10.23 and idna 3.20 without modifying
  the pinned stock checkout. Include Pillow's upstream cross-compilation fix.
- Replace the yanked NumPy 2.4.0 image version with its non-yanked 2.4.6
  maintenance release, sharing the target version in host-test constraints.
- Restrict external image decoders to PNG/JPEG, bound cover dimensions and
  streaming downloads, and reject decompression-bomb warnings/errors.
- Standardize application development/CI on the appliance's Python 3.14;
  drop obsolete interpreter compatibility, lock host dependencies with hashes,
  run scheduled security audits, and gate firmware builds on the installed
  Python distribution inventory. Native/CVE and hardware release review remain required.
- Re-audit the target after local/remote fast builds; forward an explicitly
  configured remote audit interpreter and preserve compilation failure status
  so stale target packages cannot pass the firmware security gate.

### Added
- **Bounded Pi presentation transport.** Opt-in v2 scene, long-poll update and
  immutable RGB565/A8 asset endpoints; worker-isolated publication, read-only
  volatile files, stale-player detection, bounded retention and independent
  HTTP control/download/waiter admission. See `doc/remote/scene-transport.md`.
  Pi hardware performance qualification remains open.
- **Shared Pi presentation scenes.** Immutable interpreted rows, independent
  revisions/content identities, replay-safe overlay timing and recorded-scene
  rendering support reusable presentation; see `doc/remote/shared-scenes.md`
  and the scene transport contract.
- **Opt-in v2 remote control API.** Adds capabilities, sessions/renewal, effective
  state, identified commands and monotonic time correlation. Player-owned retry
  results survive web restarts; volume pickup tokens reject stale writers. The
  API is disabled by default and remains trusted-LAN/passwordless when enabled.
  See [`remote protocol`](doc/remote/remote-protocol.md).
- **Bounded Pi control dispatcher.** A single worker now orders control intents,
  expires queued work, and supports internal session-scoped retry tickets with
  bounded result retention. Adds cooperative writer shutdown and both-panel
  synthetic baseline scenarios.
- **Pi control foundations.** Adds internal typed
  intents, confirmed control state/generations, player-owned volume application,
  and stale source-observation rejection.
- **WiFi network scanning.** The authenticated Network page can scan for nearby
  visible SSIDs in an explicit selector while retaining manual network-name
  entry for hidden networks.

### Fixed
- **Display motion and scheduling.** Scrolling now uses elapsed time instead of
  composition count, preserving OSD pauses across frame skips. Event/deadline
  waits replace fixed off/idle sleeps and independently expire overlays while
  retaining one SPI writer and periodic self-healing repaint. Configurable
  16 px/s defaults remain provisional until Pi baseline calibration.
- **Local inputs and volume takeover.** Float-preserving filtering, stable
  press/release debounce and fault-aware sampling replace blocking debounce sleeps.
  A bounded nonblocking adapter retains command completion tickets, coalesces
  knob samples, expires stale edges and requires deliberate pickup after another
  volume owner. ADC failures cannot manufacture OFF or release transitions.
- **Control latency and backend failure reporting.** Metadata fetching no longer
  runs in control application. Cached status updates remain immediate without
  reporting accepted playback as observed audio. D-Bus/Spotify calls have explicit
  timeouts, socket handlers are bounded, and failed competing-source inhibition
  prevents successful preset feedback. Native hardware stalls still require
  appliance qualification and supervisor recovery.
- **Local standby and volume application.** Failed ALSA writes no longer produce
  successful volume feedback; presets are rejected in standby or with radio
  disabled. Booting OFF does not start a preset. Amplifier shutdown precedes
  backend operations, and no-amplifier profiles remain mixer-muted in standby.
- **MPD command failures.** Bound each `mpc` subprocess and prevent the watchdog
  from restarting a partially replaced playlist after a failed preset change.
- **Cached DHCP leases no longer remain active indefinitely without server
  confirmation.** An optimistic address, route and DNS configuration is removed
  after 20 seconds without a DHCP ACK, preventing stale state from blocking a
  network with the same SSID but a different subnet.

## [0.4.1] - 2026-09-25

### Added
- **Public playback API and dashboard transport controls.** Trusted-LAN clients
  can read a stable now-playing schema and send Play, Pause, Previous, and Next
  commands without an administrator session. The dashboard uses the same API.
  See [`doc/public-api.md`](doc/public-api.md).
- **Persistent, network-bound DHCP lease caching.** PiSonic validates and saves
  the last WiFi lease under `/data`, applies it optimistically on reconnect, and
  keeps `udhcpc` resident for renewal while invalidating rejected or stale
  network state.

### Changed
- **Music sources now implement Previous and Next transport operations.** The
  expanded `MusicSource` contract lets the controller expose consistent
  transport controls across Internet Radio, AirPlay, Bluetooth, Spotify, and
  USB Audio backends.

### Fixed
- **Spotify Connect playback controls no longer report successful commands
  as rejected.** go-librespot returns JSON `null` after accepting a player
  command; PiSonic now distinguishes that valid response from a request failure.
- **AirPlay 2 playback controls no longer reject valid commands.** The
  `RemoteControl.Available` D-Bus property describes only the legacy DACP
  channel and remains false for AirPlay 2, whose commands use a separate path.
  PiSonic now dispatches the D-Bus commands directly and uses `PlayPause` to
  resume a sender that reports itself paused.
- **AirPlay playback is no longer paused by a false Bluetooth takeover.**
  Bluetooth source arbitration now follows the matching A2DP transport instead
  of AVRCP's global media status, which can report playback while a phone sends
  its audio through AirPlay.

### Reproducible build inputs
- Buildroot `2026.05.2`, commit
  `72d9d4fa636a371ef9eb99c92a735ce9f6d829d5`.
- go-librespot `v0.9.0`, vendored source archive SHA-256
  `9e4e1ab1871267ba5cace600a7b3025681b5177195ce9a246e5c91e63b021328`.
- shairport-sync development revision
  `78eb528bac5a8fd8cc4cfe5b5023cce43fb063a6` (immutable Git commit used through
  `SHAIRPORT_SYNC_OVERRIDE_SRCDIR`; no source archive is generated).
- nqptp `1.2.4`, source archive SHA-256
  `1df1d5edd5b713010d6495b3abca4c1cf4ad8fa6029df0abeb9e4de8e0eb707a`.

## [0.4.0] - 2026-09-24

### Added
- **Opt-in online cover art for Bluetooth AVRCP tracks.** When enabled on the
  Display page, PiSonic asynchronously uses artist/title/album metadata to find a
  conservative MusicBrainz match and fetch a validated Cover Art Archive image
  for the SPI display and web dashboard. The feature is disabled by default,
  respects MusicBrainz identification and request pacing, uses a bounded
  RAM-backed cache, and always retains the Bluetooth glyph for pending, offline,
  ambiguous, or missing artwork. USB Audio remains unchanged because it has no
  native track metadata. See [`doc/bluetooth.md`](doc/bluetooth.md#optional-online-cover-art).
- **Source glyphs rendered from SVG.** The USB and Bluetooth placeholder tiles
  (shown when a source carries no cover art) now use glyphs derived from the
  committed SVGs `radio_web/static/usb-symbol.svg` and
  `radio_web/static/bluetooth-symbol.svg`. Because the appliance image ships no
  SVG rasteriser, the new `scripts/render-source-glyphs.py` (dev/build-time,
  using the new dev-only `cairosvg`) rasterises them into white-on-transparent
  PNGs under `lib/display/glyphs/`, which are committed and shipped verbatim.
  `logo_fallback` loads a PNG at runtime, tints it to the theme colour via its
  alpha mask, and composites it centred on the tile. The **USB source now shows
  a dedicated USB-trident glyph on a muted-teal tile** (`render_usb_tile`,
  selected per source in `DisplayController._fallback_logo()`) instead of the
  generic `"US"` initials tile it fell back to before.
- **Loudness compensation for the parametric equalizer.** The Audio page's
  equalizer form gained a **Loudness Level** control (`0`–`10`, where `0` is off)
  that adds a Fletcher-Munson "smile": a low shelf (~120 Hz, up to +10 dB) and a
  gentle high shelf (~10 kHz, up to +4 dB) whose boost tracks the volume knob live
  and tapers to `0 dB` at full volume. There is no separate on/off switch — the
  level is the control. It lives inside the existing `radio_equalizer` LADSPA
  plugin (so it is active while the equalizer is enabled) and rides the same live
  `/run/radio/equalizer.rt` runtime file, so both the control and the volume-knob
  movement apply without interrupting playback. The runtime layout grew three
  control floats (loudness enabled, amount, current volume) and its magic was
  bumped `REA1`→`REA2`; `radio.py` pushes the current volume into the runtime file
  from the ADC volume loop. Settings persist in `equalizer.ini` (new `[loudness]`
  section) and survive A/B firmware updates. The graph previews the loudness shape
  at a representative low volume.
- **Automatic anti-clipping preamp for the equalizer.** The **Preamp Gain** field
  is now computed and shown read-only instead of being user-editable. It reserves
  headroom equal to about minus the largest boost in the chain — the biggest
  positive gain among the enabled bands, or the loudness low-shelf boost,
  whichever is greater — clamped to the `-24`…`0 dB` range, so boosted bands and
  loudness never clip. A flat EQ with no loudness needs no reduction (`0 dB`). The
  value updates live as bands and the loudness level change, both in the browser
  preview and in the applied ALSA/runtime values. The read-only field is also
  sized to fit its `-24`…`0 dB` range. See
  [`doc/equalizer.md`](doc/equalizer.md#global-controls).
- **Change the root/SSH password from the web interface.** The Device settings
  page gained a **Change root password** control directly below Enable SSH. It
  posts to a dedicated `/device/root-password` route (auth + CSRF), confirms the
  password twice, validates it (8..128 characters, no control characters or `:`),
  and applies it through a new root-owned helper action `set_root_password`
  (BusyBox `chpasswd`, `shell=False`, secret piped on stdin and never logged).
  Only the resulting hash is persisted to
  `/data/identity/root-password.hash` so it survives A/B firmware updates, and
  the `root-credential-provisioned` marker is created so Enable SSH becomes
  available. Previously a unique root password could only be set via
  `pisonic-config.txt`. See
  [`doc/web-interface.md`](doc/web-interface.md#device-settings-device).
- **USB Audio can now pause the host (composite HID media key).** The USB gadget
  gained a consumer-control HID interface (`functions/hid.usb0`) next to the
  sound card, and on stop the app sends a Play/Pause media key via the new
  `radio-usb-audio-hid` helper (`/dev/hidg0`). This lets a host that honours media
  keys actually pause its player instead of streaming into a muted device; the
  `/run/usb-audio-inhibited` marker remains the guaranteed fallback. Requires the
  new `CONFIG_USB_CONFIGFS_F_HID=y` kernel option and a host re-enumeration. See
  [`doc/usb-audio.md`](doc/usb-audio.md#source-switching).
- **AirPlay now honors the single-active-source rule.** When another music
  source starts (or a preset button is pressed), the app now stops AirPlay via a
  layered mechanism: a best-effort remote `Pause` over the
  `org.gnome.ShairportSync.RemoteControl` D-Bus interface plus a guaranteed local
  inhibit marker (`/run/airplay-inhibited`, configurable via `[airplay]
  inhibit_file`). Previously `AirplayService.set_play_state(False)` was a no-op,
  so AirPlay kept playing when it should have yielded. See
  [`doc/airplay.md`](doc/airplay.md).
- **New [`doc/airplay.md`](doc/airplay.md)** documenting the AirPlay source, the
  pinned shairport-sync development branch, source switching, and on-target
  validation.

### Changed
- **Faster appliance startup.** U-Boot now uses `bootdelay=0`, removing the
  unnecessary boot-menu pause while retaining normal A/B slot selection and
  rollback behaviour.
- **USB Audio identifies as PiSonic.** The USB gadget product name now matches
  the renamed project when shown by a connected host.
- **Replaced the vendored `lib/ADS1x15` ADS1115 driver with a small
  first-party driver, `lib/ads1115.py`.** The old third-party library
  (`Adafruit_ADS1x15.py` + `Adafruit_I2C.py`, ~800 lines) implemented ADS1015
  support, differential reads, the comparator/threshold registers, and
  continuous-conversion mode — none of which the appliance used. The new driver
  implements only the single-ended, single-shot millivolt read the radio
  actually needs (`ADS1115.read_channel_mv(channel)`), talks to the chip
  directly over `smbus2`, and is fully typed, documented, unit-tested, and
  covered by ruff/mypy like the rest of `lib/`. `ADCController` now imports
  `from ads1115 import ADS1115`; ADC calibration constants in `radio.conf`
  (`[adc]`) are unchanged (readings stay in millivolts at the ±6.144 V range).

- **AirPlay moved to a pinned shairport-sync development revision.** PiSonic
  builds commit `78eb528bac5a8fd8cc4cfe5b5023cce43fb063a6` instead of the mainline
  stable release, enabling experimental remote-control support for AirPlay 2
  clients. This is a major jump (4.3.7 → 5.6-dev); revalidate `airplay.conf` and
  the D-Bus interface on-target after bumping the pin.
- **Preset buttons stop other sources immediately.** `handle_button_press` now
  stops the other sources at press time (shared `_stop_other_services` helper)
  rather than waiting for the next arbitration tick, so switching to a preset is
  reliable even for sources whose stop is best-effort remote control (AirPlay,
  USB).

### Fixed
- **AirPlay now-playing metadata and cover art restored on the shairport-sync
  development branch.** The 5.x development branch defaults to AirPlay-2 *plist*
  metadata (`diagnostics.get_plist_metadata = "yes"`), which shairport-sync routes
  only to its D-Bus/MPRIS interface and never writes to the classic metadata FIFO
  that [`AirplayMetadataProcessor`](lib/airplay_service/airplay_metadata_processor.py)
  reads — so title/artist/album and artwork silently disappeared after the
  4.3.7→5.6-dev pin change while audio kept playing. `airplay.conf` now pins
  `diagnostics.get_plist_metadata = "no"`, which advertises the classic metadata
  feature bits (15/16/17 instead of bit 50) so metadata flows through the FIFO as
  before. Documented in [`doc/airplay.md`](doc/airplay.md) (the option is upstream-
  *Deprecated*, so re-verify after every pin bump).
- **Buildroot image build no longer fails on the pinned shairport-sync
  development commit.** Repointing the mainline package's `_VERSION`/`_SITE` from
  `buildroot/external/external.mk` proved unreliable: the mainline `.mk` is
  included afterwards and finalises the package with `$(eval …)`, so an
  `override` produced an inconsistent package (source extracted into
  `shairport-sync-<commit>` but the build/stamp dir stayed
  `shairport-sync-4.3.7`, failing with `tar: … No such file`), and the git
  archive also tripped the `4.3.7` source hash. Instead, `buildroot/build.sh`
  now clones the pinned commit (`SHAIRPORT_SYNC_DEV_COMMIT`) into a persistent
  cache dir and passes it to Buildroot as `SHAIRPORT_SYNC_OVERRIDE_SRCDIR`, which
  rsyncs the source into `output/build/shairport-sync-custom/` and skips
  download/extract/hash entirely. `scripts/build_image.py` forwards the same
  override on its `--fast` path. See [`doc/airplay.md`](doc/airplay.md). Note:
  after switching, run `make shairport-sync-dirclean` on the build host and
  remove any stale `output/build/shairport-sync-4.3.7/` /
  `output/build/shairport-sync-<commit>/` directories from earlier attempts.

### Reproducible build inputs
- Buildroot `2026.05.2`, commit
  `72d9d4fa636a371ef9eb99c92a735ce9f6d829d5`.
- go-librespot `v0.9.0`, vendored source archive SHA-256
  `9e4e1ab1871267ba5cace600a7b3025681b5177195ce9a246e5c91e63b021328`.
- shairport-sync development revision
  `78eb528bac5a8fd8cc4cfe5b5023cce43fb063a6` (immutable Git commit used through
  `SHAIRPORT_SYNC_OVERRIDE_SRCDIR`; no source archive is generated).
- nqptp `1.2.4`, source archive SHA-256
  `1df1d5edd5b713010d6495b3abca4c1cf4ad8fa6029df0abeb9e4de8e0eb707a`.

## [0.3.1] - 2026-09-21

### Changed
- **Project renamed to PiSonic** (formerly "Raspberry Kitchen Radio"). The
  rename spans documentation, the install path (`/opt/pisonic`), the Python
  package name, the default hostname (`pisonic`), firmware artifact naming
  (`pisonic-<version>.swu`), and the SWUpdate hardware-compatibility string
  (`pisonic-rpi3a-plus`). The compatibility change is intentional and prevents
  installing PiSonic firmware over an image still identifying as
  `raspberry-kitchen-radio`.
- **First-boot config file renamed** from `radio-config.txt` to
  `pisonic-config.txt`. The provisioning helper, image build, and documentation
  all use the new filename; edit `pisonic-config.txt` on the FAT boot partition.
- **HiFiBerry Amp / Amp+ is now hardware-tested.** Raspberry Pi 3A+ verification
  confirmed TAS5713 discovery, stable ALSA routing through `sndrpihifiberry`, the
  hardware `Master` volume control and `S16_LE` / 44100 Hz playback.

## [0.3.0] - 2026-09-16

### Added
- **Selectable round-display support** adds the 240×240 GC9A01 panel alongside
  the existing 240×280 ST7789. A shared panel factory, base driver, shape-aware
  layout, circular volume gauge, and web setting make panel selection testable
  off-target and configurable without maintaining separate display stacks.
- **Display rotation and wiring references** add a `rotate_180` setting, a full
  radio hardware schematic, and a generated color-coded sound-device pinout
  published through GitHub Pages.
- **Bounded operational recovery summary** preserves only privacy-safe boot,
  shutdown, radio-restart, firmware-slot, and health outcomes across reboots
  while routine logs remain volatile. The 16 KiB/32-event summary is included in
  diagnostics but excluded from user backup and restore.
- **Enforced Python formatting baseline** applies Ruff format to all first-party
  Python and verifies it in CI and pre-commit while excluding vendored code.
- **TI TAS5713 amplifier support** via the `hifiberry-amp` overlay (HiFiBerry
  Amp / Amp+). New experimental audio profile `hifiberry_amp` using the codec's
  hardware `Master` control on ALSA card `sndrpihifiberry`; the TAS5713 codec
  driver (`CONFIG_SND_SOC_TAS5713`) is now built into the image.
- **Automated release-consistency validation** checks the application and package
  versions, changelog release/date, canonical update artifact name, generated
  firmware metadata, public documentation examples, and Git tag type/date in CI.
- **Repository-contained build orchestrator** (`scripts/build_image.py`) supports
  local builds without SSH and opt-in remote builds with verified artifact
  transfer. A dummy INI example provides reusable settings without embedding a
  maintainer's host, user, or filesystem paths.
- **Strict Buildroot checkout validation** rejects non-Git, wrong-revision, and
  dirty source trees by default. Build logs and firmware metadata record both
  source commits; an explicit development-only override permits local changes.

### Changed
- **Display architecture and themes** now use a panel-neutral `lib/display`
  package, full-frame compositor, panel-specific geometry, and configurable OSD
  arc span and ring thickness while retaining the existing ST7789 behavior.
- **Release quality gates** expand firmware, partition, networking, route-handler,
  and off-target hardware tests, raise the first-party coverage floor to 83%, and
  enforce Ruff formatting and complete production-code mypy checks in CI.

### Fixed
- **Remote image builds** now honor non-default SSH ports, auto-detect parallel
  jobs on the build host, validate SWUpdate hardware compatibility, avoid an
  ambiguous shell fallback, and embed the exact source commit even though the
  staged source intentionally excludes `.git`.
- Corrected documentation indexing and development dependency declarations used
  by CI type checking.

### Reproducible build inputs
- Buildroot `2026.05.2`, commit
  `72d9d4fa636a371ef9eb99c92a735ce9f6d829d5`.
- go-librespot `v0.9.0`, vendored source archive SHA-256
  `9e4e1ab1871267ba5cace600a7b3025681b5177195ce9a246e5c91e63b021328`.
- shairport-sync `4.3.7`, source archive SHA-256
  `a1242d100b61fe1fffbbf706e919ed51d6a341c9fb8293fb42046e32ae2b3338`.
- nqptp `1.2.4`, source archive SHA-256
  `1df1d5edd5b713010d6495b3abca4c1cf4ad8fa6029df0abeb9e4de8e0eb707a`.

## [0.2.0] - 2026-09-10

### Added
- **Local web administration interface** (`radio_web`) for configuring the
  appliance from a browser: dashboard status, music sources and stations,
  display settings, device settings (name, timezone, NTP), and a Maintenance
  page. The server runs as an unprivileged `radio-web` user; every privileged
  operation goes through a fixed-whitelist, root-owned unix-socket helper.
  CSRF protection and fresh-password confirmation guard destructive actions.
- **Selectable sound card from the web UI** backed by a declarative, tiered
  I2S catalog (IQaudIO, generic PCM510x/MAX98357A, HiFiBerry, Allo BOSS,
  Audiophonics I-SABRE Q2M, Allo Katana, JustBoom, MERUS) plus the Pi's
  built-in headphone jack. Profiles route by stable ALSA card id, use hardware
  volume where available and a shared softvol control otherwise; applying edits
  `config.txt`/`asound.conf`/MPD safely and is a reboot-level operation.
- **USB Audio Class 1 music source.** The Pi 3A+ DWC2 controller runs in
  peripheral mode and exposes a stereo 48-kHz UAC1 gadget bridged to the I2S
  DAC, with automatic source switching (D+/D-/GND-only wiring; no VBUS).
- **Bluetooth (A2DP) music source.** A phone/tablet can stream over the on-chip
  Bluetooth radio (attached over the PL011 UART). BlueZ + bluez-alsa are built,
  the adapter stays discoverable and auto-accepts pairing with no PIN while
  idle, AVRCP track metadata drives the display, and the radio auto-switches to
  Bluetooth on playback. See [`doc/bluetooth.md`](doc/bluetooth.md).
- **Ten-band ALSA/LADSPA parametric equalizer** on the Audio page, with a
  draggable response graph, validated persistent settings, per-band and global
  controls, live apply (via a memory-mapped runtime file, no playback
  interruption), and a user/developer guide at `doc/equalizer.md`.
- **Safe A/B firmware updates.** A fixed four-partition image (loader, A/B root
  slots, shared `/data`) with U-Boot redundant-environment slot selection,
  trial-boot counting and automatic rollback, and a health check that accepts
  firmware only after local data/schema/web/heartbeat/MPD checks pass. A guided
  Maintenance overlay handles authenticated upload, install, reboot, reconnect
  and health reporting as one workflow, and can switch to the retained
  compatible slot. Image builds emit a deterministic, versioned SWUpdate package
  alongside `sdcard.img`.
- **Persistent-data compatibility contract** shared by release metadata and
  update packages, with ordered atomic early-boot migrations, rollback-protected
  trial acceptance, and rejection of schema combinations that would leave the
  retained firmware unable to read `/data`.
- **Authenticated backup and restore** in Maintenance: versioned,
  integrity-checked archives of radio/network/device/admin settings and
  Bluetooth pairings (firmware/update bookkeeping excluded). Restore rejects
  traversal, links, special files, incompatible schemas, oversized archives and
  hash mismatches, and rolls back if activation fails.
- **Project tooling & hygiene.** Single-source project version
  (`lib/_version.py`, boot splash + `--version`), `ruff` and `mypy` wired into
  CI (mypy gated incrementally), a Python version matrix (3.9/3.11/3.13), the
  `transient_state.TransientState` display state machine extracted with unit
  tests, and repository-artifact hygiene checks.
- **Contributor & community files:** `CONTRIBUTING.md`, `SECURITY.md`,
  `CODE_OF_CONDUCT.md`, GitHub issue/PR templates, `.editorconfig`, and a
  `.pre-commit-config.yaml` mirroring the repo's lint/format/hygiene rules.

### Changed
- Reorganised the web UI's display and audio settings for clarity, standardised
  control styling (explicit colors for save/apply/utility/warning/destructive
  actions, no rounded corners), and clarified the Maintenance distinction
  between restarting the player and rebooting/shutting down the device.
- **Bluetooth simplified to read-only status.** The separate Bluetooth page was
  removed; adapter status now appears as a read-only card on the dashboard, and
  the unused privileged helper actions were dropped.
- **Bluetooth placeholder art.** When a Bluetooth phone is connected (no cover
  art), the display renders the official Bluetooth logo on a muted-blue tile
  instead of a name-derived initials tile.
- Documented the complete persistent-data inventory and fail-closed early-boot
  `/data` mount/link setup, and expanded firmware-update documentation into
  operator, architecture/porting, and troubleshooting/recovery guides.
- Generic images now ship with obvious defaults (`changeme` hostname/password,
  UTC, SSH disabled) and a one-shot boot `radio-config.txt`; the display SPI
  chip-select is configurable (`spi_device`).
- `radio.py` startup progress now goes through `logging` instead of `print()`,
  and CI enforces a coverage floor so test coverage cannot silently regress.

### Removed
- **Build-time per-device configuration** (`buildroot/configure.sh`, its
  `local-device.conf` handoff, generated WiFi overlay, and `build.sh
  --configure`). Builds now always produce a reusable generic image; edit the
  shipped `radio-config.txt` after flashing and use the web UI thereafter.
- **Internal planning documents** (`WEB-INTERFACE.md`,
  `doc/sound-card-selection-plan.md`) now that the features they described are
  implemented and covered by the user-facing docs; their code citations were
  stripped with no behaviour change.

## [0.1.0] - 2026-09-04

Initial tracked baseline of the Buildroot appliance radio (MPD internet radio,
AirPlay, Spotify Connect, Bluetooth A2DP, USB Audio, SPI display, ADS1115 analog
controls, and the local web administration interface).

### Fixed
- **Web dashboard and first-use setup permissions.** Player snapshots are now
  published mode `0644` so the unprivileged `radio-web` service can display
  now-playing information. Buildroot applies `radio-web` ownership to
  `/etc/radio` and `/var/lib/radio-web` through a fakeroot device/permission
  table, allowing first-use password and managed-setting writes. Unexpected web
  request failures now return HTTP 500 instead of an empty response, and the
  service keeps a volatile `/tmp/radio-web.log` for diagnostics.

### Changed
- **Web administration — Bluetooth simplified to read-only status.** The
  separate **Bluetooth** page has been removed. Its adapter status (visible
  name, powered, discoverable) now appears as a **read-only** card on the
  dashboard (`radio_web/bluetooth_store.adapter_info()` via
  `system_status.collect()`). The page's "Enable pairing mode" button was
  redundant — the appliance keeps the adapter discoverable and auto-accepts
  pairing with no PIN whenever nothing is connected (`S42bluetooth`), so no
  manual action is needed. The now-unused privileged helper actions
  `bt_remove`, `bt_disconnect` and `bt_pairing_on` were dropped from
  `radio_web/helper.py` and `radio_web/helper_protocol.py`; forget/disconnect,
  if ever needed, is a `bluetoothctl` task on the device itself.

### Added
- **Web administration — selectable sound card.** A new **Sound card** page
  (`/audio-hardware`) lets you switch the active sound card from the web UI —
  as shipped, between the **IQaudIO DAC+ (I2S)** and the Raspberry Pi's
  **built-in headphone jack** — automating the manual procedure in
  [`doc/analog-audio.md`](doc/analog-audio.md). The choice is saved to
  `/etc/radio/audio_hardware.ini` from a single declarative profile catalog
  (`radio_web/audio_hardware_store.py`), and a new re-validated helper action
  `set_audio_hardware` (in `radio_web/audio_hardware_apply.py`) applies it: it
  briefly mounts the FAT boot partition read-write to edit **only** the
  `dtparam=audio=` / `dtoverlay=` lines in `config.txt` (backing it up first and
  always unmounting), writes `/etc/asound.conf` (I2S dmix→`hw:0,0`, or a stable
  `sysdefault:CARD=…` block for on-board audio), rewrites the MPD `audio_output`
  `device`/`mixer_control`, writes any `modules-load.d` entry, and sets the
  profile-derived mixer and per-card amplifier-enable GPIO in the sound-card
  catalog so the volume knob, MPD and the player's amp control agree;
  `audio.ini` now stores only the user-selected maximum-volume cap. Because a DAC
  overlay is resolved by the firmware at boot, applying is a **reboot-level**
  operation that ends on a "Reboot required" confirmation — nothing is changed
  live, and the SD-card `radio-config.txt` remains the recovery route. Adding a
  future I2S card is a one-row catalog change (plus, optionally, the build-time
  `VALID_DACS` list). A missing `audio_hardware.ini` resolves to the shipped
  sound-card default. See
  [`doc/web-interface.md`](doc/web-interface.md).
- **Web administration — device settings, maintenance & privilege split
  (Phase 7).** The local web UI (`radio_web`) gains a **Device settings** page
  (device name, timezone, NTP server — written to `/etc/radio/device.ini` and
  applied like `provision-from-boot`; the device name is saved now and applied
  on reboot, and is locked when the SD-card `radio-config.txt` overrides it) and
  a **Maintenance** page (restart radio / MPD, reboot, shut down, and a
  size-capped, secret-free diagnostics `tar.gz` download of the volatile `/tmp`
  logs). Reboot/shutdown require a confirmation page and a fresh password check.
  This phase also completes the **privilege split**:
  the web server now runs as a dedicated unprivileged `radio-web` user, and all
  privileged operations go through a new **root-owned unix-socket helper**
  (`radio_web.helper`, started by `S79radio-helper` before `S80radio-web`) that
  accepts only a fixed whitelist of action ids, each mapped to one hard-coded
  `shell=False` operation and re-validated server-side.
- **USB Audio Class 1 music source.** The Pi 3A+ DWC2 controller now runs in
  peripheral mode and exposes a stereo S16_LE/48-kHz playback-only UAC1 gadget.
  BusyBox service `S39usb-audio` owns the ConfigFS lifecycle and an adaptive
  `alsaloop`/libsamplerate bridge to the shared I2S DAC output. The Python
  `USBAudioService` auto-selects active host streams and uses an inhibition latch
  to switch reliably to other sources when a host keeps its stream open. Added
  unit tests, diagnostics, and explicit D+/D−/GND-only wiring guidance that
  forbids connecting USB VBUS/+5 V.
- **Bluetooth (A2DP) music source.** A fourth `MusicSource` backend
  (`lib/bluetooth_service`) streams audio from any phone/tablet over Bluetooth.
  The appliance's on-chip Bluetooth radio is enabled and attached over the
  **PL011 UART** (`ttyAMA0`); `config.txt` deliberately does **not** use
  `dtoverlay=pi3-miniuart-bt` (the mini-UART cannot sustain the A2DP data rate —
  it caused continuous HCI `continuation frame` errors and choppy/silent audio),
  and sets `enable_uart=1` so the PL011 comes up deterministically. The image now
  builds BlueZ (`bluez5_utils` with the A2DP/AVRCP audio plugins + the CLI
  client) and `bluez-alsa`. A new init script `S42bluetooth` holds one
  long-lived `bluetoothctl` session (driven through a `/run` control FIFO) that
  registers a no-PIN auto-accept agent (`agent auto`, which auto-confirms SSP
  numeric-comparison pairing so no code/tap is needed) and sets the adapter
  alias to the hostname (the name phones display), keeps the adapter
  discoverable / pairable **whenever no device is bonded** (only stopping once a
  device is fully paired + connected, so it never aborts an in-flight pairing
  handshake — and re-opening automatically when the phone disconnects), and runs
  `bluealsa` (A2DP receiver) +
  `bluealsa-aplay` (routing the received PCM to the ALSA default device / I2S
  DAC). `bluetoothd` itself is owned by Buildroot's `S40bluetoothd`, augmented
  with `--experimental` via `/etc/default/bluetoothd` so the AVRCP
  `org.bluez.MediaPlayer1` track metadata (title/artist) is exposed on D-Bus and
  read by the Python service for the display. A2DP/AVRCP carries no cover art,
  so the display shows a generated **Bluetooth-logo placeholder tile** for this
  source instead of album art (see the Changed entry below). The radio
  auto-switches to Bluetooth when the phone
  reports playback over AVRCP, stopping whatever was playing. Security note:
  no-PIN + discoverable-while-idle means any device in range can connect — a
  deliberate, documented choice for a home audio appliance. See
  [`doc/bluetooth.md`](doc/bluetooth.md) for usage, behaviour and troubleshooting.
- Project version single source (`lib/_version.py`, re-exported from `lib`),
  surfaced on the boot splash subtitle and via a `radio.py --version` flag.
- `ruff` (lint) and `mypy` (static type check) wired into
  `requirements-dev.txt` and CI. mypy is gated incrementally on the fully-typed,
  self-contained modules first (`mypy` reads its `files` list from
  `pyproject.toml`) and widened as older modules gain types. (`ruff format` is
  available for authoring but not yet gated repo-wide to avoid churn on the
  hand-formatted display code.)
- `transient_state.TransientState`: the display's OSD / preset-toast / art
  crossfade / idle-activity timing extracted from `DisplayController` into a
  dependency-free, unit-tested state machine (with unit tests).
- CI now runs across a Python version matrix (3.9 / 3.11 / 3.13).
- `scripts/check-repository.sh` now fails the build if `.coverage`, `.DS_Store`,
  or any `*.pyc` / `__pycache__` artifact is ever tracked.

### Changed
- **Bluetooth placeholder art.** When a Bluetooth phone is connected (no cover
  art over A2DP/AVRCP), the display now renders the **Bluetooth logo on
  a muted-blue tile** instead of the name-derived initials tile (which, with a
  blank artist, showed a "?" on a violet chip). The glyph is rasterised at build
  time from `radio_web/static/bluetooth-symbol.svg` into a committed PNG and
  tinted with Pillow at runtime — faithful to the mark with no runtime SVG
  rasteriser (`logo_fallback.render_bluetooth_tile`, selected per source in
  `DisplayController._fallback_logo()`). Previously the glyph was a hand-
  transcribed polyline stroked with Pillow.
- `radio.py` startup progress now goes through `logging` instead of `print()`.
- `pyproject.toml` declares `requires-python = ">=3.9"` and project metadata.
- **Web administration — reorganised display/audio pages.** The web UI's
  display and audio settings were regrouped for clarity:
  - The **Display & audio** page (`/settings`) is now just **Display** — it keeps
    only the display theme/behaviour options.
  - The **Sound card** page (`/audio-hardware`) is now **Audio** and also hosts
    the **Maximum volume** cap (moved off the old Display & audio page). The
    maximum volume applies with a radio restart; the sound-card selection remains
    a reboot-level change.
  - The **ALSA mixer name** field was removed from the UI: the mixer control is
    already set automatically by the sound-card selection, so there is nothing to
    configure by hand (`audio_store.validate_settings` now preserves the stored
    `mixer`/`amp` when a form omits them).
  - The **Physical controls** card (ADC debug & calibration link) moved from the
    old Display & audio page to **Device settings** (`/device`).
  - The read-only **Dependencies** (D-Bus/Avahi) box was removed from the
    **Music sources** page since there was nothing there for the user to
    configure.

  The `/settings` and `/audio-hardware` URLs and the managed
  `/etc/radio/display.ini` / `/etc/radio/audio.ini` files are unchanged, so a
  fresh image behaves exactly as before.

<!--
Release checklist (when cutting X.Y.Z):
  1. Bump __version__ in lib/_version.py and version in pyproject.toml.
  2. Move the Unreleased notes under a new "## [X.Y.Z] - DATE" heading.
  3. Record the pinned Buildroot revision + media-backend source hashes
     (see doc/buildroot.md, "Reproducible builds / pinned sources").
  4. Commit the release, create an annotated tag dated on the changelog date:
     git tag -a vX.Y.Z -m "vX.Y.Z"
  5. Run python3 scripts/check-release-consistency.py.
  6. Run a clean supported-host Buildroot build and retain its build log.
  7. Confirm exactly one fresh, non-empty sdcard.img and one matching versioned
     pisonic-X.Y.Z.swu; reject stale or ambiguous outputs.
  8. Confirm SWUpdate check mode accepts the .swu for both slot-a and slot-b,
     and verify release metadata, hardware compatibility, payload size/hash,
     and exclusion of credentials or device-specific state.
  9. Record and publish the size and SHA-256 of both release artifacts.
 10. On a disposable Pi 3A+ card, test A-to-B and B-to-A installation, healthy
     trial acceptance, automatic rollback, manual switch/rollback, and retained
     persistent configuration. Record the hardware evidence; do not infer this
     result from host tests.
 11. Push the release commit and its annotated tag: git push origin main vX.Y.Z

Steps 5-7 and 9 (and the GitHub release upload) are automated by
scripts/release.py; see doc/releasing.md. Steps 1-4, 8, 10, and 11 stay manual.
Typical use, after completing steps 1-4:
    python3 scripts/release.py X.Y.Z --notes notes.md          # build + draft
    python3 scripts/release.py X.Y.Z --notes notes.md \
        --skip-build --publish --force                          # after step 10

Tag policy: release tags must be annotated. v0.2.0 is the sole historical
exception: it was published as a lightweight tag before this policy was enforced
and is retained unchanged to avoid rewriting a public tag.
-->
