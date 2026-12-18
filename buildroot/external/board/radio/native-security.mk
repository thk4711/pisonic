# Security maintenance releases for the pinned Buildroot recipes. Loaded before
# package infrastructure snapshots versions, paths and download/hash inputs.
# Keep the stock checkout, architecture and external toolchain unchanged.
override LIBOPENSSL_VERSION = 3.6.5
override PCRE2_VERSION = 10.50
override EXPAT_VERSION = 2.11.0
override LIBGLIB2_VERSION = 2.88.4
override FFMPEG_VERSION = 6.1.7

# i2c-tools unconditionally builds its legacy py-smbus extension when Python
# is enabled. The appliance uses the separately pinned/audited smbus2 package.
# Keep the native diagnostic tools, but do not install an unused non-PyPI
# distribution named smbus==1.1 into the Python inventory.
override I2C_TOOLS_BUILD_PYSMBUS =
override I2C_TOOLS_INSTALL_PYSMBUS =

# FFmpeg 6.1.7 already contains several stock 6.1.5 patches, so applying all
# of them would fail (or reverse an upstream fix). Retain the stock recipe,
# but use the reviewed patch subset in the versioned global patch directory.
# The separate, empty package patch base prevents duplicate patch application.
override FFMPEG_PKGDIR = $(BR2_EXTERNAL_RADIO_PATH)/board/radio/ffmpeg

# The archive is selected by an immutable commit, but NVD ranges require the
# numeric version in that commit's Makefile, not the Buildroot label "custom".
override LINUX_CPE_ID_VERSION = 6.12.122

# Buildroot backport accounting: these exact findings are fixed by the
# committed patches, not waived as acceptable vulnerabilities. Keep the
# existing stock backport list and recheck when changing package versions.
AVAHI_IGNORE_CVES += CVE-2025-59529
BUSYBOX_IGNORE_CVES += CVE-2026-38753 CVE-2026-38754 CVE-2026-38755
LIBGLIB2_IGNORE_CVES += CVE-2026-58016

# Upstream libplist NEWS documents these as fixed in 2.0.0; the stock
# recipe already uses 2.7.0. NVD currently lacks an upper version bound.
LIBPLIST_IGNORE_CVES += CVE-2017-5834 CVE-2017-5835 CVE-2017-5836

# ffmpeg.org/security.html lists these fixes in the 6.1.3 maintenance
# release. NVD bounds spanning the entire 6.1 branch miss those backports.
FFMPEG_IGNORE_CVES += CVE-2023-49502 CVE-2023-50007 CVE-2023-50008 CVE-2024-31578 CVE-2024-31582

# Use exactly the reviewed source/license hashes, including host variants.
# This also avoids checking changed license files against older stock hashes.
override LIBOPENSSL_HASH_FILES = $(BR2_EXTERNAL_RADIO_PATH)/board/radio/patches/libopenssl/$(LIBOPENSSL_VERSION)/libopenssl.hash
override HOST_LIBOPENSSL_HASH_FILES = $(LIBOPENSSL_HASH_FILES)
override PCRE2_HASH_FILES = $(BR2_EXTERNAL_RADIO_PATH)/board/radio/patches/pcre2/$(PCRE2_VERSION)/pcre2.hash
override HOST_PCRE2_HASH_FILES = $(PCRE2_HASH_FILES)
override EXPAT_HASH_FILES = $(BR2_EXTERNAL_RADIO_PATH)/board/radio/patches/expat/$(EXPAT_VERSION)/expat.hash
override HOST_EXPAT_HASH_FILES = $(EXPAT_HASH_FILES)
override LIBGLIB2_HASH_FILES = $(BR2_EXTERNAL_RADIO_PATH)/board/radio/patches/libglib2/$(LIBGLIB2_VERSION)/libglib2.hash
override HOST_LIBGLIB2_HASH_FILES = $(LIBGLIB2_HASH_FILES)
override FFMPEG_HASH_FILES = $(BR2_EXTERNAL_RADIO_PATH)/board/radio/patches/ffmpeg/$(FFMPEG_VERSION)/ffmpeg.hash
override LINUX_HASH_FILES = $(BR2_EXTERNAL_RADIO_PATH)/board/radio/patches/linux/custom/linux.hash
