# Security Policy

## Supported versions

This is a hobbyist appliance project. Security fixes are made on the `main`
branch; there is no long-term support for older tags. Always build from the
latest `main` for the newest fixes.

## Reporting a vulnerability

Dependency maintenance targets the appliance's Python 3.14 interpreter.
Python locks are hash-pinned and audited in scheduled CI; firmware builds also
audit installed target distribution metadata. Native image components require
separate Buildroot/CVE release review. These checks find known vulnerabilities,
not proof of vulnerability-free software. See
[`doc/dependency-security.md`](doc/dependency-security.md).

**Please do not open a public GitHub issue for security problems.**

Instead, report privately using GitHub's
[private vulnerability reporting](https://docs.github.com/en/code-security/security-advisories/guidance-on-reporting-and-writing-information-about-vulnerabilities/privately-reporting-a-security-vulnerability)
("Report a vulnerability" under the repository's **Security** tab). Include:

- a description of the issue and its impact,
- steps to reproduce (a proof of concept if possible),
- the affected component (app, `radio_web`, Buildroot image, a media backend),
- any suggested remediation.

We will acknowledge the report, investigate, and coordinate a fix and
disclosure timeline with you.

## Threat model & deliberate design trade-offs

This device is designed for a **trusted home LAN**. Several choices are
intentional and are *not* considered vulnerabilities on their own — but reports
that show a way to exploit them beyond the documented scope are welcome:

- **Web administration UI (port 8080)** is served over **plain HTTP** on the
  LAN and protected by a single admin password (PBKDF2-HMAC, sessions +
  CSRF-protected mutating administration routes). It is not intended to be
  exposed to the public internet. See
  [`doc/web-interface.md`](doc/web-interface.md).
- **Playback controls and metadata are public on the trusted LAN.** The
  dashboard and `/api/v1/player` API require no password, session, or CSRF token,
  so every device that can reach port 8080 can read playback metadata and issue
  Play, Pause, Previous, and Next. The API sends no CORS permission headers, but
  CORS is not authentication and does not restrict non-browser clients. Do not
  port-forward, proxy, or otherwise expose this service to an untrusted network.
  See [`doc/public-api.md`](doc/public-api.md).
- **Opt-in remote controls are also passwordless.** Enabling `[remote] enabled`
  exposes `/api/v2/remote` power, preset, and pickup-controlled volume operations
  to the same LAN. Session IDs and volume ownership tokens prevent stale control
  writes; they are not authentication. The feature is disabled by default. See
  [`doc/remote/remote-protocol.md`](doc/remote/remote-protocol.md).
- **Opt-in remote presentation is public too.** Scene metadata and rasterized
  artwork/text are readable over the same plain-HTTP LAN API. Opaque hashes and
  checksums detect corruption; they are not authentication. Downloads are
  allowlisted, bounded and non-symlink regular-file reads from player-owned
  volatile storage. Never place secrets in display metadata. See
  [`doc/remote/esp32-remote-transport.md`](doc/remote/esp32-remote-transport.md).
- **Bluetooth A2DP** is discoverable and **auto-accepts pairing with no PIN**
  whenever nothing is connected — a deliberate home-appliance convenience.
  See [`doc/bluetooth.md`](doc/bluetooth.md).
- **SSH (dropbear)** may be enabled with root login for development images.
- **Firmware update packages are unsigned.** Their embedded and displayed
  SHA-256 values detect accidental corruption but do not authenticate the
  publisher: an attacker could replace both a package and its checksum. Obtain
  `.swu` files through a trusted channel and upload them only over the trusted
  LAN described above. Authentication to the plain-HTTP web UI does not make an
  untrusted firmware package authentic. See
  [`doc/firmware-updates.md`](doc/firmware-updates.md).

### Why no HTTPS or firmware signing?

The plain-HTTP web UI and the unsigned firmware packages above are **deliberate
choices, not oversights**. Both HTTPS and a meaningful firmware signature
require a *cryptographic chain of trust* that this project cannot establish:

- **HTTPS needs a certificate a browser already trusts**, bound to a stable
  hostname or IP. This appliance is built by unknown people and deployed onto
  private home LANs with unknown, frequently changing IP addresses and
  hostnames, and it is never reachable from the public internet, so no
  certificate authority can issue a valid certificate for it. A self-signed
  certificate would only add browser warnings and key handling without adding
  real assurance on a network the operator already controls.
- **A useful firmware signature needs a signing key that verifiers already
  trust**, kept offline, with defined rotation and revocation. There is no
  shared trust anchor between the (unknown) publisher of a `.swu` and the
  (unknown) operator installing it, so a signature the device generated or
  accepted by default would prove nothing. The embedded SHA-256 therefore
  guards against accidental corruption only.

Because no shared trust anchor exists for this deployment model, serving the
admin UI over plain HTTP and shipping SHA-256-verified but unsigned packages
**on a trusted LAN** is the honest trade-off rather than security theatre.
Anyone who controls their own fleet — a single stable network with a private CA
and a protected signing key — can add real authenticity by enabling HTTPS in
front of the UI, turning on SWUpdate's `CONFIG_SIGNED_IMAGES`, and adopting
verified boot for the stable loader (see
[`doc/firmware-update-architecture.md`](doc/firmware-update-architecture.md)).

Issues we *do* want to hear about include: privilege-escalation past the
root-owned helper's fixed action whitelist, injection through the web form
validators, path traversal, secrets leaking into logs/diagnostics bundles, or
remote code execution.
