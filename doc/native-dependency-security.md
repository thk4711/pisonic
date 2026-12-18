# Native dependency security backports

The appliance retains Buildroot 2026.05.2, the 32-bit Raspberry Pi 3A+ board
configuration and the Bootlin external toolchain. Early native overrides in
buildroot/external/board/radio/native-security.mk are included by
python-security.mk before package paths and versions are finalized.
The stock Buildroot checkout is not edited.

## Maintenance pins

| Package | Old version | Selected version | Reason |
| --- | --- | --- | --- |
| OpenSSL | 3.6.3 | 3.6.5 | September 2026 security fixes. |
| PCRE2 | 10.47 | 10.50 | Includes 10.48 matching, JIT and 32-bit conversion fixes. |
| Expat | 2.8.3 | 2.11.0 | Attribute lookup, entropy, parser lifetime, accounting and amplification fixes. |
| GLib | 2.88.3 | 2.88.4 + patch | Same-series maintenance plus CVE-2026-58016 XML state fix. |
| FFmpeg | 6.1.5 | 6.1.7 | Current 6.1 maintenance fixes, retaining the library ABI. |
| Raspberry Pi Linux | 6.12.61 | 6.12.122 | Same 6.12 LTS family, commit fefecb86ee4660ce19924b2d36c61c8e5a9e883e. |

Reviewed SHA-256 files under board/radio/patches cover source archives and
license contents, including host variants. Release-asset digests were checked
for OpenSSL, PCRE2 and Expat; GLib against its published checksum file. The
FFmpeg signature was checked with the published release-signing key
FCF986EA15E6E293A5644F10B4322F04D67658D8. The kernel archive is tied to its
immutable Raspberry Pi commit and locally calculated archive hash.

The kernel CPE version is 6.12.122, matching its source Makefile; its Buildroot
build-directory label remains custom. Both existing USB interface-name patches
remain applied from patches/linux/custom/.

## Backported fixes

- **Avahi CVE-2025-59529:** enforce the existing 50-client global limit before
  allocating a simple-protocol client, closing excess sockets without per-request
  logging. Existing cleanup releases slots. This bounds descriptor/memory
  exhaustion but does not implement the proposed per-UID policy: a local user can
  still occupy all simple-protocol slots. D-Bus discovery is separate.
- **BusyBox CVE-2026-38753:** copy AWK substitution replacement text before
  evaluating a regex which can invalidate its storage.
- **BusyBox CVE-2026-38754:** reviewed v3 error-unwinding cleanup using ifsfree
  in redirectsafe, expandstr and evaltree, not the superseded bounds workaround.
- **BusyBox CVE-2026-38755:** bound recursive ash function calls and restore
  the depth counter through the existing unwind path.
- **GLib CVE-2026-58016:** backport upstream commit
  c9da977c178fbfc0e4caf99f9fdf5dc433d6fcc2, rejecting node elements nested in
  invalid parents, including upstream malformed-XML regression tests.

These exact fixes are recorded in the existing Buildroot backport-accounting
lists, not waived as acceptable vulnerabilities. Recheck them whenever sources
change. Host tests cover Avahi bounding and recovery; BusyBox patches were
applied without fuzz and tested with an AddressSanitizer build and regression
inputs. Target validation is still required.

## Already-fixed scan matches

Only upstream-documented matches are recorded as already fixed:

- libplist 2.7.0: CVE-2017-5834, CVE-2017-5835 and CVE-2017-5836 appear in the
  upstream 2.0.0 NEWS fixes; NVD lacks their upper version bounds.
- FFmpeg: CVE-2023-49502, CVE-2023-50007, CVE-2023-50008, CVE-2024-31578 and
  CVE-2024-31582 are listed by the vendor as fixed in 6.1.3.

No blanket exclusion is made for other FFmpeg findings, codecs, kernel findings
or host-only tools. SWUpdate HTTP parsing and target libblkid require verifying
that the affected features are disabled, not globally excluding the package:
host libblkid remains enabled. Other custom sources still need review.

FFmpeg 6.1.7 supersedes several stock 6.1.5 patches. Its package patch base is
redirected to board/radio/ffmpeg; the reviewed remaining patches are applied
exactly once from the versioned global patch directory. The stock recipe,
build options and download/hash handling are retained.

## NumPy metadata packaging

The target recipe uses Meson rather than the wheel installer. A post-install
hook copies the hash-verified source PKG-INFO unchanged to the target NumPy
METADATA file. It neither synthesizes a version nor executes ARM code.
Missing source metadata fails installation; stale metadata still fails the audit.

I²C-tools' legacy Python smbus extension is not installed. The application and
ADS1115 driver use the separately pinned smbus2 package; the native I²C diagnostic
binaries are retained. This removes the unused non-PyPI smbus==1.1 distribution
instead of excluding it from pip-audit. A clean rebuild is required when changing
these packaging options, so stale bindings do not remain in an incremental target.

## Release validation

Run host regressions, a clean image build, the target Python inventory audit
and a fresh Buildroot show-info/pkg-stats review. New pins do not establish that
every NVD match is fixed. Remaining matches require individual source,
configuration and input-reachability assessment; publication remains blocked.

The kernel update requires renewed real-Pi boot, display, Bluetooth, AirPlay,
USB audio and sound-device tests, plus A/B trial acceptance, rollback and retained
data checks. Earlier hardware results do not validate this updated kernel.

## References

- [OpenSSL advisory](https://openssl-library.org/news/secadv/20260929.txt)
- [PCRE2 advisory](https://github.com/PCRE2Project/pcre2/security/advisories/GHSA-q8g2-wprr-34m9)
- [Expat release history](https://github.com/libexpat/libexpat/blob/R_2_11_0/expat/Changes)
- [GLib fix](https://github.com/GNOME/glib/commit/c9da977c178fbfc0e4caf99f9fdf5dc433d6fcc2)
- [FFmpeg security history](https://ffmpeg.org/security.html)
- [Avahi client-limit discussion](https://github.com/avahi/avahi/pull/975)
- [BusyBox AWK fix](https://lists.busybox.net/pipermail/busybox/2026-June/092352.html)
- [BusyBox IFS fix](https://lists.busybox.net/pipermail/busybox/2026-June/092360.html)
- [BusyBox recursion fix](https://lists.busybox.net/pipermail/busybox/2026-June/092354.html)
