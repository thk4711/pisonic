"""Server-rendered templates for network."""

from typing import Any, Dict, List, Optional

from .template_common import (
    _PLAIN_HTTP_NOTICE,
    _esc,
    _flash_block,
    _page,
    csrf_field,
)


def _wifi_pending_banner(csrf_token: str, pending: Dict[str, Any]) -> str:
    """Render the on-trial confirmation banner when a change is pending."""
    csrf = csrf_field(csrf_token)
    return (
        '<div class="card pending-card">'
        "<h2>New WiFi settings on trial</h2>"
        "<p>PiSonic is trying new WiFi settings. If it does not reconnect "
        "in time it will <strong>automatically revert</strong> to the previous "
        "network. If you can see this page, the connection works — confirm to "
        "keep it.</p>"
        '<div class="btnrow">'
        '<form method="post" action="/network" class="inline-form">'
        f"{csrf}"
        '<button class="btn-primary" type="submit" name="op" value="confirm">'
        "Keep These Settings</button>"
        "</form>"
        '<form method="post" action="/network" class="inline-form">'
        f"{csrf}"
        '<button class="btn-danger" type="submit" name="op" value="rollback">Revert Now</button>'
        "</form>"
        "</div></div>"
    )


def _scan_select(networks: List[Dict[str, Any]]) -> str:
    options = []
    for network in networks:
        if not isinstance(network, dict):
            continue
        ssid = network.get("ssid")
        if not isinstance(ssid, str) or not ssid:
            continue
        signal = network.get("signal_dbm")
        security = network.get("security", "")
        frequency = network.get("frequency_mhz")
        details = []
        if isinstance(signal, (int, float)):
            details.append(f"{signal:g} dBm")
        if security in ("secured", "open"):
            details.append(str(security))
        if isinstance(frequency, int):
            details.append("5 GHz" if frequency >= 5000 else "2.4 GHz")
        suffix = f" — {' · '.join(details)}" if details else ""
        options.append(f'<option value="{_esc(ssid)}">{_esc(ssid + suffix)}</option>')
    if not options:
        return ""
    return (
        '<p><label>Visible network<br><select name="scanned_ssid">'
        '<option value="">Choose a network…</option>' + "".join(options) + "</select></label></p>"
        '<p class="note">Choose a visible network above, or enter another or hidden network name below.</p>'
    )


def network_page(
    status: Dict[str, Any],
    csrf_token: str,
    *,
    form: Optional[Dict[str, str]] = None,
    message: Optional[str] = None,
    error: Optional[str] = None,
    scanned_networks: Optional[List[Dict[str, Any]]] = None,
) -> str:
    """Render the WiFi + static-IP editor."""
    csrf = csrf_field(csrf_token)
    form = form or {}
    pending = status.get("pending")
    banner = _wifi_pending_banner(csrf_token, pending) if pending else ""
    static_selected = (form.get("ip_mode") or status.get("mode")) == "static"
    networks = scanned_networks or []
    scan_results = _scan_select(networks)
    ssid_label = "Other or hidden network name (SSID)" if scan_results else "Network name (SSID)"
    ssid_required = "" if scan_results else " required"
    body = (
        "<h1>WiFi &amp; network</h1>"
        '<p class="sub">Change the WiFi network or set a static IP address.</p>'
        f"{_flash_block(message, error)}"
        f"{banner}"
        '<div class="card"><h2>Current</h2><dl>'
        f"<dt>SSID</dt><dd>{_esc(status.get('ssid'))}</dd>"
        f"<dt>Addressing</dt><dd>{_esc(status.get('mode'))}</dd>"
        "</dl></div>"
        '<div class="card"><h2>Find WiFi networks</h2>'
        "<p>Scan for visible networks without changing the current connection. "
        "Scanning can briefly affect WiFi traffic.</p>"
        '<form method="post" action="/network">'
        f"{csrf}"
        '<p class="btnrow"><button class="btn-secondary" type="submit" name="op" value="scan">'
        "Scan for Networks</button></p></form></div>"
        '<div class="card"><h2>Change WiFi</h2>'
        '<p class="notice">Changing WiFi may briefly drop this connection. The '
        "new settings are tried first and revert automatically if PiSonic "
        "cannot reconnect, so you cannot lock yourself out. The SD card "
        "<code>pisonic-config.txt</code> stays the recovery route.</p>"
        '<form method="post" action="/network">'
        f"{csrf}"
        f"{scan_results}"
        f"<p><label>{ssid_label}<br>"
        '<input type="text" name="ssid" maxlength="32" '
        f'value="{_esc(form.get("ssid", status.get("ssid") or ""))}"{ssid_required}>'
        "</label></p>"
        "<p><label>Password (8–63 characters)<br>"
        '<input type="password" name="psk" autocomplete="off" minlength="8" maxlength="63" required>'
        "</label></p>"
        "<p><label>Country code (optional, e.g. DE)<br>"
        f'<input type="text" name="country" maxlength="2" '
        f'value="{_esc(form.get("country", ""))}"></label></p>'
        '<fieldset class="addressing-fieldset"><legend>Addressing</legend>'
        '<p><label class="check-row">'
        f'<input type="radio" name="ip_mode" value="dhcp"'
        f"{'' if static_selected else ' checked'}><span>Automatic (DHCP)</span></label></p>"
        '<p><label class="check-row">'
        f'<input type="radio" name="ip_mode" value="static"'
        f"{' checked' if static_selected else ''}><span>Static IP</span></label></p>"
        '<div class="static-ip-fields">'
        "<p><label>IP address<br>"
        f'<input type="text" inputmode="decimal" name="ip_address" '
        f'value="{_esc(form.get("ip_address", ""))}" '
        'placeholder="192.168.1.42"></label></p>'
        "<p><label>Subnet prefix (CIDR)<br>"
        f'<input type="number" name="ip_prefix" min="1" max="32" '
        f'value="{_esc(form.get("ip_prefix", "24"))}"></label></p>'
        "<p><label>Gateway<br>"
        f'<input type="text" inputmode="decimal" name="ip_gateway" '
        f'value="{_esc(form.get("ip_gateway", ""))}" '
        'placeholder="192.168.1.1"></label></p>'
        "<p><label>DNS servers (space-separated, optional)<br>"
        f'<input type="text" inputmode="decimal" name="ip_dns" '
        f'value="{_esc(form.get("ip_dns", ""))}" '
        'placeholder="192.168.1.1 1.1.1.1"></label></p>'
        "</div></fieldset>"
        '<p class="btnrow">'
        '<button class="btn-primary" type="submit" name="op" value="apply">'
        "Save and Try</button>"
        "</p></form></div>"
        f"{_PLAIN_HTTP_NOTICE}"
    )
    return _page("WiFi & network", body, csrf_token=csrf_token)
