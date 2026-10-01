"""Tests for bounded privileged WiFi scanning."""

import subprocess

from radio_web import actions, helper, helper_protocol, network_scan


def test_parse_scan_deduplicates_and_sorts():
    output = """
BSS aa(on wlan0)
    freq: 2412
    signal: -70.5 dBm
    SSID: Home
    RSN:
BSS bb(on wlan0)
    freq: 5180
    signal: -40.0 dBm
    SSID: Guest
BSS cc(on wlan0)
    signal: -55.0 dBm
    SSID: Home
"""

    found = network_scan.parse_iw_scan(output)

    assert [item["ssid"] for item in found] == ["Guest", "Home"]
    assert found[0] == {
        "ssid": "Guest",
        "signal_dbm": -40.0,
        "security": "open",
        "frequency_mhz": 5180,
    }
    assert found[1]["signal_dbm"] == -55.0


def test_parse_scan_accepts_decimal_frequency_from_device():
    output = "BSS aa(on wlan0)\n freq: 5260.0\n signal: -42.00 dBm\n SSID: Net\n"

    assert network_scan.parse_iw_scan(output)[0]["frequency_mhz"] == 5260


def test_parse_scan_omits_hidden_and_invalid_names():
    output = "BSS aa(on wlan0)\n SSID:\nBSS bb(on wlan0)\n SSID: bad\x00name\n"

    assert network_scan.parse_iw_scan(output) == []


def test_parse_scan_caps_result_count():
    output = "".join(
        f"BSS {index}(on wlan0)\n signal: -{index + 20} dBm\n SSID: Net-{index}\n"
        for index in range(network_scan._MAX_NETWORKS + 5)
    )

    assert len(network_scan.parse_iw_scan(output)) == network_scan._MAX_NETWORKS


def test_scan_runs_fixed_command(monkeypatch):
    seen = {}

    def fake_run(argv, **kwargs):
        seen["argv"] = argv
        seen["kwargs"] = kwargs
        output = "BSS aa(on wlan0)\n signal: -42 dBm\n SSID: Net\n"
        return subprocess.CompletedProcess(argv, 0, stdout=output)

    monkeypatch.setattr(network_scan.subprocess, "run", fake_run)

    ok, _message, data = network_scan.scan()

    assert ok is True
    assert seen["argv"] == ["iw", "dev", "wlan0", "scan"]
    assert seen["kwargs"]["timeout"] == network_scan._SCAN_TIMEOUT_SECONDS
    assert data["networks"][0]["ssid"] == "Net"


def test_scan_uses_cached_results_when_fresh_scan_is_busy(monkeypatch):
    calls = []

    def fake_run(argv, **_kwargs):
        calls.append(argv)
        if argv == network_scan._SCAN_CMD:
            return subprocess.CompletedProcess(argv, 1, stdout="", stderr="busy")
        output = "BSS aa(on wlan0)\n freq: 2412.0\n signal: -42 dBm\n SSID: Net\n"
        return subprocess.CompletedProcess(argv, 0, stdout=output, stderr="")

    monkeypatch.setattr(network_scan.subprocess, "run", fake_run)

    ok, _message, data = network_scan.scan()

    assert ok is True
    assert calls == [network_scan._SCAN_CMD, network_scan._SCAN_DUMP_CMD]
    assert data["networks"][0]["ssid"] == "Net"


def test_scan_failure_is_friendly(monkeypatch):
    result = subprocess.CompletedProcess([], 1, stdout="", stderr="busy")
    monkeypatch.setattr(network_scan.subprocess, "run", lambda *a, **k: result)

    assert network_scan.scan() == (
        False,
        "WiFi scan failed. Try again in a moment.",
        {},
    )


def test_scan_timeout_is_friendly(monkeypatch):
    def timeout(*_args, **_kwargs):
        raise subprocess.TimeoutExpired(network_scan._SCAN_CMD, 20)

    monkeypatch.setattr(network_scan.subprocess, "run", timeout)

    assert network_scan.scan() == (
        False,
        "WiFi scan timed out. Try again in a moment.",
        {},
    )


def test_scan_helper_action_is_whitelisted(monkeypatch):
    payload = {"networks": [{"ssid": "Net", "signal_dbm": -42.0}]}
    monkeypatch.setattr(helper.network_scan, "scan", lambda: (True, "found", payload))

    assert "scan_wifi" in helper_protocol.ACTION_IDS
    assert helper.dispatch("scan_wifi", {}) == (True, "found", payload)
    assert helper.dispatch("scan_wifi", {"bad": True})[0] is False


def test_scan_client_decodes_structured_response(monkeypatch):
    payload = {"networks": [{"ssid": "Net", "signal_dbm": -42.0}]}
    response = helper_protocol.encode_response(True, "found", payload)
    monkeypatch.setattr(actions, "_exchange_raw", lambda *a, **k: response)

    assert actions.query_wifi_scan() == (True, "found", payload)
