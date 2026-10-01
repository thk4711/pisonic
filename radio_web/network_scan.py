"""Bounded, read-only WiFi scanning for the privileged helper.

The web process cannot invoke ``iw`` directly. This module runs fixed
commands as root and returns only sanitized SSID metadata; BSSIDs and raw scan
output never cross the helper boundary.
"""

import re
import subprocess
from typing import Any, Dict, List, Optional, Tuple

from . import validators

_SCAN_CMD = ["iw", "dev", "wlan0", "scan"]
_SCAN_DUMP_CMD = ["iw", "dev", "wlan0", "scan", "dump"]
_SCAN_TIMEOUT_SECONDS = 20.0
_MAX_NETWORKS = 32

_SIGNAL_RE = re.compile(r"^signal:\s*(-?[0-9]+(?:\.[0-9]+)?)\s+dBm")
_FREQUENCY_RE = re.compile(r"^freq:\s*([0-9]+)(?:\.[0-9]+)?$")


def _finish_network(networks: Dict[str, Dict[str, Any]], current: Optional[Dict[str, Any]]) -> None:
    if current is None:
        return
    raw_ssid = current.get("ssid")
    if not isinstance(raw_ssid, str):
        return
    try:
        ssid = validators.validate_ssid(raw_ssid)
    except ValueError:
        return
    signal = current.get("signal_dbm")
    if not isinstance(signal, (int, float)):
        signal = -100.0
    candidate: Dict[str, Any] = {
        "ssid": ssid,
        "signal_dbm": round(float(signal), 1),
        "security": "secured" if current.get("secured") else "open",
    }
    frequency = current.get("frequency_mhz")
    if isinstance(frequency, int):
        candidate["frequency_mhz"] = frequency
    previous = networks.get(ssid)
    if previous is None or candidate["signal_dbm"] > previous["signal_dbm"]:
        networks[ssid] = candidate


def parse_iw_scan(output: str) -> List[Dict[str, Any]]:
    """Parse, sanitize and deduplicate ``iw dev wlan0 scan`` output."""
    networks: Dict[str, Dict[str, Any]] = {}
    current: Optional[Dict[str, Any]] = None
    for raw_line in output.splitlines():
        line = raw_line.strip()
        if line.startswith("BSS "):
            _finish_network(networks, current)
            current = {"secured": False}
            continue
        if current is None:
            continue
        if line.startswith("SSID: "):
            current["ssid"] = line[6:]
        elif line == "SSID:":
            current["ssid"] = ""
        elif line.startswith("RSN:") or line.startswith("WPA:"):
            current["secured"] = True
        elif line.startswith("capability:") and "Privacy" in line:
            current["secured"] = True
        else:
            signal_match = _SIGNAL_RE.match(line)
            if signal_match:
                current["signal_dbm"] = float(signal_match.group(1))
                continue
            frequency_match = _FREQUENCY_RE.match(line)
            if frequency_match:
                current["frequency_mhz"] = int(frequency_match.group(1))
    _finish_network(networks, current)
    return sorted(
        networks.values(),
        key=lambda network: (-network["signal_dbm"], network["ssid"].casefold()),
    )[:_MAX_NETWORKS]


def scan() -> Tuple[bool, str, Dict[str, Any]]:
    """Run a fixed WiFi scan and return bounded, sanitized results."""
    try:
        result = subprocess.run(  # noqa: S603 - fixed argv, shell=False
            _SCAN_CMD,
            capture_output=True,
            text=True,
            timeout=_SCAN_TIMEOUT_SECONDS,
            check=False,
        )
    except FileNotFoundError:
        return False, "WiFi scanning is unavailable on this device.", {}
    except subprocess.TimeoutExpired:
        return False, "WiFi scan timed out. Try again in a moment.", {}
    except OSError:
        return False, "Could not start a WiFi scan.", {}
    if result.returncode != 0:
        # nl80211 permits only one scan at a time. wpa_supplicant or a second
        # request can make the fresh scan fail even though cached results exist.
        try:
            cached = subprocess.run(  # noqa: S603 - fixed argv, shell=False
                _SCAN_DUMP_CMD,
                capture_output=True,
                text=True,
                timeout=_SCAN_TIMEOUT_SECONDS,
                check=False,
            )
        except (FileNotFoundError, subprocess.TimeoutExpired, OSError):
            return False, "WiFi scan failed. Try again in a moment.", {}
        if cached.returncode != 0:
            return False, "WiFi scan failed. Try again in a moment.", {}
        result = cached
    networks = parse_iw_scan(result.stdout)
    if not networks:
        return True, "No visible WiFi networks were found.", {"networks": []}
    return True, f"Found {len(networks)} WiFi networks.", {"networks": networks}
