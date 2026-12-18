"""Native backport pins, patch selection and bounded client admission."""

import re
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
BOARD = ROOT / "buildroot/external/board/radio"
PINS = {
    "LIBOPENSSL": ("libopenssl", "3.6.5", "openssl-3.6.5.tar.gz"),
    "PCRE2": ("pcre2", "10.50", "pcre2-10.50.tar.bz2"),
    "EXPAT": ("expat", "2.11.0", "expat-2.11.0.tar.xz"),
    "LIBGLIB2": ("libglib2", "2.88.4", "glib-2.88.4.tar.xz"),
    "FFMPEG": ("ffmpeg", "6.1.7", "ffmpeg-6.1.7.tar.xz"),
}


def test_native_overrides_precede_stock_package_snapshots(tmp_path):
    makefile = tmp_path / "Makefile"
    text = f"BR2_EXTERNAL_RADIO_PATH = {ROOT}/buildroot/external\n"
    text += f"include {BOARD}/python-security.mk\n"
    for variable in PINS:
        text += f"{variable}_VERSION = stale\n"
        text += f"{variable}_DIR := build/$({variable}_VERSION)\n"
    text += "all:\n"
    for variable in PINS:
        text += f"\t@echo {variable}=$({variable}_DIR) hash=$({variable}_HASH_FILES)\n"
    text += "\t@echo kernel=$(LINUX_CPE_ID_VERSION)\n"
    makefile.write_text(text)
    result = subprocess.run(
        ["make", "-f", str(makefile)], check=True, capture_output=True, text=True
    )
    for variable, (package, version, archive) in PINS.items():
        hashes = BOARD / f"patches/{package}/{version}/{package}.hash"
        assert f"{variable}=build/{version} hash={hashes}" in result.stdout
        lines = [
            line.split() for line in hashes.read_text().splitlines() if line.startswith("sha256")
        ]
        assert any(line[2] == archive for line in lines)
        assert all(re.fullmatch("[0-9a-f]{64}", line[1]) for line in lines)
        assert all(
            line[1] != "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855"
            for line in lines
        )
    assert "kernel=6.12.122" in result.stdout


def test_kernel_keeps_board_configuration_and_both_uac_patches():
    config = (ROOT / "buildroot/external/configs/radio_rpi3_defconfig").read_text()
    commit = "fefecb86ee4660ce19924b2d36c61c8e5a9e883e"
    assert f"linux-{commit}.tar.gz" in config
    assert 'BR2_LINUX_KERNEL_DEFCONFIG="bcm2709"' in config
    assert "BR2_arm=y" in config
    assert "BR2_TOOLCHAIN_EXTERNAL_BOOTLIN_ARMV7_EABIHF_GLIBC_BLEEDING_EDGE=y" in config
    patches = BOARD / "patches/linux/custom"
    assert len(list(patches.glob("*.patch"))) == 2
    assert f"linux-{commit}.tar.gz" in (patches / "linux.hash").read_text()


def test_i2c_tools_retains_binaries_without_legacy_python_binding(tmp_path):
    makefile = tmp_path / "Makefile"
    makefile.write_text(
        f"include {BOARD}/python-security.mk\n"
        "define I2C_TOOLS_BUILD_PYSMBUS\n\t@echo legacy-python-build\nendef\n"
        "define I2C_TOOLS_INSTALL_PYSMBUS\n\t@echo legacy-python-install\nendef\n"
        "all:\n\t@echo native-diagnostics-build\n"
        "\t$(I2C_TOOLS_BUILD_PYSMBUS)\n"
        "\t@echo native-diagnostics-install\n"
        "\t$(I2C_TOOLS_INSTALL_PYSMBUS)\n"
    )
    result = subprocess.run(
        ["make", "-f", str(makefile)], check=True, capture_output=True, text=True
    )
    assert result.stdout.splitlines() == [
        "native-diagnostics-build",
        "native-diagnostics-install",
    ]
    config = (ROOT / "buildroot/external/configs/radio_rpi3_defconfig").read_text()
    assert "BR2_PACKAGE_I2C_TOOLS=y" in config
    assert "BR2_PACKAGE_PYTHON_SMBUS2=y" in config


def test_ffmpeg_retains_only_unmerged_stock_patches():
    names = sorted(path.name for path in (BOARD / "patches/ffmpeg/6.1.7").glob("*.patch"))
    assert len(names) == 3
    assert [name[:4] for name in names] == ["0002", "0003", "0004"]
    assert "override FFMPEG_PKGDIR =" in (BOARD / "native-security.mk").read_text()
    assert not list((BOARD / "ffmpeg").glob("*.patch"))


def test_busybox_backports_cover_all_three_reported_findings():
    patches = BOARD / "patches/busybox"
    text = "\n".join(path.read_text() for path in patches.glob("*.patch"))
    for cve in ("CVE-2026-38753", "CVE-2026-38754", "CVE-2026-38755"):
        assert cve in text
    assert "+\trepl_copy = xstrdup(repl);" in text
    assert "+\t\tifsfree();" in text
    assert "+\trestore_handler_expandarg(savehandler, err);" in text
    assert "+\tfunc_depth--;" in text
    assert "092360.html" in text  # reviewed v3 root-cause fix


def test_glib_backport_includes_upstream_invalid_xml_regressions():
    patch = (
        BOARD / "patches/libglib2/2.88.4/0001-gdbus-fix-node-element-nesting.patch"
    ).read_text()
    assert "CVE-2026-58016" in patch
    assert "c9da977c178fbfc0e4caf99f9fdf5dc433d6fcc2" in patch
    assert '+      if (stack->next != NULL && strcmp (stack->next->data, "node") != 0)' in patch
    assert "+test_invalid (void)" in patch
    assert "G_MARKUP_ERROR_INVALID_CONTENT" in patch


def test_native_backport_accounting_is_narrow_and_evidenced():
    text = (BOARD / "native-security.mk").read_text()
    entries = dict(re.findall(r"^(\w+)_IGNORE_CVES \+= (.+)$", text, re.MULTILINE))
    assert set(entries) == {"AVAHI", "BUSYBOX", "LIBGLIB2", "LIBPLIST", "FFMPEG"}
    assert entries["AVAHI"] == "CVE-2025-59529"
    assert entries["LIBGLIB2"] == "CVE-2026-58016"
    assert len(entries["BUSYBOX"].split()) == 3
    assert len(entries["LIBPLIST"].split()) == 3
    assert len(entries["FFMPEG"].split()) == 5
    assert "override" not in "\n".join(
        line for line in text.splitlines() if "_IGNORE_CVES" in line
    )  # preserve the stock backport lists


def test_avahi_admission_is_bounded_and_recovers(tmp_path):
    compiler = shutil.which("cc")
    if compiler is None:
        pytest.skip("host C compiler unavailable")
    source = tmp_path / "avahi-daemon/simple-protocol.c"
    source.parent.mkdir()
    source.write_text(
        """#include <assert.h>
#include <stddef.h>
#include <errno.h>
#include <string.h>
#define AVAHI_GCC_UNUSED __attribute__((unused))
#define AVAHI_WATCH_IN 1
#define CLIENTS_MAX 50
#define accept fake_accept
#define close fake_close
typedef int AvahiWatch;
typedef int AvahiWatchEvent;
typedef int AvahiPoll;
typedef struct { unsigned n_clients; } Server;
static int result_fd = 7, allocations, closes, accepts, logs;
static int fake_accept(int fd, void *address, void *length) {
    (void)fd; (void)address; (void)length; accepts++; return result_fd;
}
static int fake_close(int fd) { assert(fd == 7); closes++; return 0; }
static void avahi_log_error(const char *format, const char *error) {
    (void)format; (void)error; logs++;
}
static void client_new(Server *s, int fd) {
    assert(fd == 7); allocations++; s->n_clients++;
}
static void server_work(AVAHI_GCC_UNUSED AvahiWatch *watch, int fd, AvahiWatchEvent events, void *userdata) {
    Server *s = userdata;

    assert(s);

    if (events & AVAHI_WATCH_IN) {
        int cfd;

        if ((cfd = accept(fd, NULL, NULL)) < 0)
            avahi_log_error("accept(): %s", strerror(errno));
        else
            client_new(s, cfd);
    }
}

int simple_protocol_setup(const AvahiPoll *poll_api) {
    (void)poll_api;
    return 0;
}
int main(void) {
    Server server = {0};
    for (int i = 0; i < CLIENTS_MAX; i++) server_work(NULL, 1, AVAHI_WATCH_IN, &server);
    assert(allocations == CLIENTS_MAX && closes == 0);
    for (int i = 0; i < 1000; i++) server_work(NULL, 1, AVAHI_WATCH_IN, &server);
    assert(server.n_clients == CLIENTS_MAX && allocations == CLIENTS_MAX);
    assert(closes == 1000 && logs == 0);
    server.n_clients--; /* client_free releases a slot */
    server_work(NULL, 1, AVAHI_WATCH_IN, &server);
    assert(server.n_clients == CLIENTS_MAX && allocations == CLIENTS_MAX + 1);
    int before = accepts;
    server_work(NULL, 1, 0, &server);
    assert(accepts == before);
    result_fd = -1;
    server_work(NULL, 1, AVAHI_WATCH_IN, &server);
    assert(logs == 1 && allocations == CLIENTS_MAX + 1);
    return 0;
}
"""
    )
    patch = BOARD / "patches/avahi/0018-simple-protocol-enforce-client-limit.patch"
    subprocess.run(
        ["patch", "--batch", "--fuzz=0", "-p1", "-i", str(patch)],
        cwd=tmp_path,
        check=True,
        capture_output=True,
        text=True,
    )
    executable = tmp_path / "admission-test"
    subprocess.run(
        [compiler, "-std=c99", "-Wall", "-Wextra", "-Werror", str(source), "-o", str(executable)],
        check=True,
        capture_output=True,
        text=True,
    )
    subprocess.run([str(executable)], check=True)
