"""Server-rendered templates for dashboard."""

from typing import Any, Dict, Optional

from .template_common import (
    _esc,
    _fmt_bytes,
    _fmt_seconds_ago,
    _fmt_uptime,
    _page,
)

# Sources whose now-playing tile has no native cover art fall back to a source
# glyph that mirrors the SPI display (see ``lib/display/logo_fallback``) instead
# of the generic music note.  The URLs point at the allowlisted static SVGs.
SOURCE_GLYPHS: Dict[str, str] = {
    "usb": "/static/usb-symbol.svg",
    "bluetooth": "/static/bluetooth-symbol.svg",
}

SOURCE_DISPLAY_NAMES: Dict[str, str] = {
    "mpd": "Internet Radio",
    "radio": "Internet Radio",
    "airplay": "AirPlay",
    "spotify": "Spotify",
    "bluetooth": "Bluetooth",
    "usb": "USB Audio",
}

_PLAYBACK_ICONS: Dict[str, str] = {
    "previous": (
        '<svg class="transport-icon" viewBox="0 0 24 24" aria-hidden="true">'
        '<rect x="4" y="5" width="2.4" height="14" rx="1" fill="currentColor"/>'
        '<path d="M19.5 6.2a1 1 0 0 0-1.54-.84L8.5 11.16a1 1 0 0 0 0 1.68l9.46 5.8a1 1 0 0 0 1.54-.84V6.2z" fill="currentColor"/></svg>'
    ),
    "play": (
        '<svg class="transport-icon" viewBox="0 0 24 24" aria-hidden="true">'
        '<path d="M7 5.6a1 1 0 0 1 1.52-.85l10.4 6.4a1 1 0 0 1 0 1.7l-10.4 6.4A1 1 0 0 1 7 18.4V5.6z" fill="currentColor"/></svg>'
    ),
    "pause": (
        '<svg class="transport-icon" viewBox="0 0 24 24" aria-hidden="true">'
        '<rect x="6" y="5" width="4.2" height="14" rx="1.2" fill="currentColor"/>'
        '<rect x="13.8" y="5" width="4.2" height="14" rx="1.2" fill="currentColor"/></svg>'
    ),
    "next": (
        '<svg class="transport-icon" viewBox="0 0 24 24" aria-hidden="true">'
        '<rect x="17.6" y="5" width="2.4" height="14" rx="1" fill="currentColor"/>'
        '<path d="M4.5 6.2a1 1 0 0 1 1.54-.84l9.46 5.8a1 1 0 0 1 0 1.68l-9.46 5.8a1 1 0 0 1-1.54-.84V6.2z" fill="currentColor"/></svg>'
    ),
}


def _source_label(source_id: Optional[str]) -> str:
    if not source_id:
        return ""
    return SOURCE_DISPLAY_NAMES.get(source_id, source_id)


def _system_card(status: Dict[str, Any]) -> str:
    mem = status.get("memory", {})
    root = status.get("rootfs", {})
    wifi = status.get("wifi", {})
    total_kib = mem.get("total_kib")
    avail_kib = mem.get("available_kib")
    mem_text = "&mdash;"
    if total_kib is not None and avail_kib is not None:
        used_kib = max(0, total_kib - avail_kib)
        mem_text = f"{_fmt_bytes(used_kib * 1024)} / {_fmt_bytes(total_kib * 1024)}"
    temp = status.get("cpu_temperature_c")
    temp_text = _esc(f"{temp:.1f} °C") if temp is not None else "&mdash;"
    signal = wifi.get("signal_dbm")
    signal_text = _esc(f"{signal} dBm") if signal is not None else "&mdash;"
    return (
        '<div class="card system-card"><h2>System</h2><dl>'
        f"<dt>WiFi network</dt><dd>{_esc(wifi.get('ssid'))}</dd>"
        f'<dt>IP address</dt><dd class="metric-value">{_esc(wifi.get("ip"))}</dd>'
        f'<dt>WiFi signal</dt><dd class="metric-value">{signal_text}</dd>'
        f'<dt>Uptime</dt><dd class="metric-value">{_fmt_uptime(status.get("uptime_seconds"))}</dd>'
        f'<dt>CPU temperature</dt><dd class="metric-value">{temp_text}</dd>'
        f'<dt>Memory used</dt><dd class="metric-value">{mem_text}</dd>'
        f'<dt>Storage free</dt><dd class="metric-value">{_fmt_bytes(root.get("free"))} of '
        f"{_fmt_bytes(root.get('total'))}</dd>"
        f'<dt>Player check-in</dt><dd class="metric-value">{_fmt_seconds_ago(status.get("heartbeat_age_seconds"))}</dd>'
        f'<dt>App version</dt><dd class="metric-value">{_esc(status.get("version"))}</dd>'
        "</dl></div>"
    )


def _bluetooth_card(status: Dict[str, Any]) -> str:
    """Render read-only Bluetooth adapter status for the dashboard."""
    bt = status.get("bluetooth", {}) or {}
    if not bt.get("available"):
        body = (
            '<p class="note">Bluetooth adapter status is unavailable. It may be '
            "disabled in Music sources, or still starting.</p>"
        )
    else:
        powered = (
            '<span class="badge on">On</span>'
            if bt.get("powered")
            else '<span class="badge off">Off</span>'
        )
        discoverable = (
            '<span class="badge on">Discoverable</span>'
            if bt.get("discoverable")
            else '<span class="badge off">Hidden</span>'
        )
        body = (
            "<dl>"
            f"<dt>Name</dt><dd>{_esc(bt.get('alias'))}</dd>"
            f"<dt>Powered</dt><dd>{powered}</dd>"
            f"<dt>Discoverable</dt><dd>{discoverable}</dd>"
            "</dl>"
            '<p class="note">The name follows the device name under '
            '<a href="/device">Device settings</a>. When nothing is connected, PiSonic '
            "is discoverable and pairs with no PIN automatically.</p>"
        )
    return f'<div class="card bluetooth-card"><h2>Bluetooth</h2>{body}</div>'


def _playback_controls(*, available: bool, power_on: bool, is_playing: Optional[bool]) -> str:
    controls_enabled = available and power_on
    if not available:
        default_message = "Playback controls unavailable."
    elif not power_on:
        default_message = "Playback controls disabled while power is off."
    else:
        default_message = ""

    buttons = []
    for action, label in (
        ("previous", "Previous"),
        ("play", "Play"),
        ("pause", "Pause"),
        ("next", "Next"),
    ):
        enabled = controls_enabled
        if action == "play" and is_playing is True:
            enabled = False
        elif action == "pause" and is_playing is False:
            enabled = False
        disabled = "" if enabled else " disabled"
        icon = _PLAYBACK_ICONS[action]
        buttons.append(
            f'<button type="button" class="playback-control" data-playback-action="{action}" '
            f'data-playback-enabled="{str(enabled).lower()}" aria-label="{label}" '
            f'title="{label}"{disabled}>{icon}</button>'
        )

    return (
        '<div class="playback-controls" role="group" aria-label="Playback controls">'
        f"{''.join(buttons)}</div>"
        '<p class="playback-control-status" role="status" aria-live="polite" '
        f'aria-atomic="true" data-default-message="{_esc(default_message)}">'
        f"{_esc(default_message)}</p>"
    )


def _now_playing_card(player: Dict[str, Any]) -> str:
    available = player.get("available") is True
    raw_metadata = player.get("metadata")
    metadata = raw_metadata if isinstance(raw_metadata, dict) else {}
    stale_hidden = "" if available and player.get("stale") else " hidden"
    power_on = bool(player.get("power"))
    power_badge = (
        '<span class="badge on" data-player-power>Power On</span>'
        if power_on
        else '<span class="badge off" data-player-power>Power Off</span>'
    )
    active_source = player.get("active_source")
    source_text = _source_label(active_source)
    source_hidden = "" if source_text else " hidden"
    is_playing = player.get("playing") if isinstance(player.get("playing"), bool) else None
    if is_playing is True:
        playback_badge = '<span class="badge on" data-player-playing>Playing</span>'
    elif is_playing is False:
        playback_badge = '<span class="badge off" data-player-playing>Not playing</span>'
    else:
        playback_badge = '<span class="badge off" data-player-playing>Unknown</span>'
    artwork = metadata.get("artwork", {})
    art_url = artwork.get("url") if isinstance(artwork, dict) else ""
    image_hidden = "" if art_url else " hidden"
    fallback_hidden = " hidden" if art_url else ""
    image_source = f' src="{_esc(art_url)}"' if art_url else ""
    glyph_url = SOURCE_GLYPHS.get(active_source or "") if not art_url else ""
    if glyph_url:
        fallback_inner = (
            f'<span class="source-glyph" data-source="{_esc(active_source or "")}" '
            'role="img" aria-label="Audio source"></span>'
        )
    else:
        fallback_inner = "♪"
    unavailable_hidden = " hidden" if available else ""
    details_hidden = "" if available else " hidden"
    album = metadata.get("album") or ""
    album_hidden = "" if album else " hidden"
    track_title = metadata.get("title") or ""
    station_artist = metadata.get("name") or ""
    return (
        '<div class="card now-playing"><div class="now-playing-content">'
        '<div class="now-playing-media">'
        f'<div class="artwork" data-player-artwork{image_hidden}>'
        f"<img data-player-artwork-image{image_source} "
        f'alt="Artwork for {_esc(station_artist or "now playing")}" '
        'width="200" height="200"></div>'
        f'<div class="artwork artwork-fallback" data-player-artwork-fallback '
        f'aria-hidden="true"{fallback_hidden}>{fallback_inner}</div>'
        f"{_playback_controls(available=available, power_on=power_on, is_playing=is_playing)}"
        "</div>"
        '<div class="now-playing-details">'
        '<div class="now-playing-head"><h2>Now playing</h2>'
        f'<div class="now-playing-pills">{playback_badge}{power_badge}'
        f'<span class="badge source-pill" data-player-source{source_hidden}>{_esc(source_text)}</span>'
        f'<span class="badge off" data-player-stale{stale_hidden}>Stale</span>'
        "</div></div>"
        f'<p class="warn" role="alert" data-player-unavailable{unavailable_hidden}>'
        "Player status unavailable — PiSonic may be starting or stopped.</p>"
        f'<div class="now-playing-stage" data-player-details{details_hidden}>'
        f'<p class="now-playing-title" data-player-title>{_esc(track_title) if track_title else "&mdash;"}</p>'
        f'<p class="now-playing-artist" data-player-name>{_esc(station_artist) if station_artist else "&mdash;"}</p>'
        '<dl class="now-playing-meta">'
        f"<dt data-player-album-label{album_hidden}>Album</dt>"
        f"<dd data-player-album{album_hidden}>{_esc(album)}</dd>"
        "</dl></div></div></div></div>"
    )


def _sources_card(status: Dict[str, Any]) -> str:
    player = status.get("player", {})
    available = player.get("available")
    sources = player.get("sources", {}) or {}
    active = player.get("active_source")
    rows = []
    for key, label in status.get("source_labels", []):
        if not available:
            state = "&mdash;"
            badge_class = ""
        else:
            entry = sources.get(key, {}) or {}
            playing = bool(entry.get("playing"))
            if key == active and playing:
                state = "Active"
                badge_class = "badge on"
            elif playing:
                state = "Playing"
                badge_class = "badge on"
            else:
                state = "Ready"
                badge_class = "badge off"
        rows.append(
            f'<tr><td>{_esc(label)}</td><td><span class="{badge_class}" '
            f'data-player-source-state="{_esc(key)}">{state}</span></td></tr>'
        )
    return (
        '<div class="card sources-card"><h2>Sources</h2><div class="table-wrap"><table>'
        "<tr><th>Source</th><th>State</th></tr>"
        f"{''.join(rows)}</table></div></div>"
    )


def _setup_warning(status: Dict[str, Any]) -> str:
    incomplete = status.get("provisioning", [])
    if not incomplete:
        return ""
    labels = ", ".join(_esc(value) for value in incomplete)
    return (
        '<div class="setup-warning" role="alert"><strong>Setup incomplete.</strong> '
        f"Configure {labels} in <code>pisonic-config.txt</code> on the SD card. "
        "Known example credentials are rejected."
        "</div>"
    )


def dashboard(status: Dict[str, Any], *, csrf_token: Optional[str] = None) -> str:
    """Render the public "Now playing" page from sanitized status values.

    Every dynamic value is HTML-escaped. Playback metadata and controls use the
    passwordless public player API; administration remains authenticated separately.
    """
    host = _esc(status.get("hostname") or "PiSonic")
    body = (
        f"<h1>{host}</h1>"
        f"{_setup_warning(status)}"
        '<div class="dashboard-grid">'
        '<div id="now-playing" class="now-playing-region">'
        f"{_now_playing_card(status.get('player', {}))}"
        "</div>"
        "</div>"
    )
    return _page("Now playing", body, csrf_token=csrf_token)


def status_page(status: Dict[str, Any], *, csrf_token: Optional[str] = None) -> str:
    """Render the "Status" page with source, system, and Bluetooth cards.

    Every dynamic value is HTML-escaped. Source states use the passwordless
    public player API; administration remains authenticated separately.
    """
    host = _esc(status.get("hostname") or "PiSonic")
    body = (
        f"<h1>{host}</h1>"
        '<p class="sub">Device status</p>'
        f"{_setup_warning(status)}"
        '<div class="dashboard-grid status-grid">'
        f"{_sources_card(status)}"
        f"{_system_card(status)}"
        f"{_bluetooth_card(status)}"
        "</div>"
        '<p class="note">Logs and this status are stored in volatile memory '
        "(tmpfs) and are cleared on reboot.</p>"
    )
    return _page("Status", body, csrf_token=csrf_token)


def not_found() -> str:
    """Render the 404 page."""
    return _page(
        "Not found",
        "<h1>Not found</h1><p>The requested page does not exist. "
        '<a href="/">Back to Now Playing</a>.</p>',
    )


def method_not_allowed() -> str:
    """Render the 405 page (the request method is not allowed for this path)."""
    return _page(
        "Method not allowed",
        "<h1>Method not allowed</h1><p>That method is not allowed for this "
        'page. <a href="/">Back to Now Playing</a>.</p>',
    )


def forbidden() -> str:
    """Render the 403 page (failed CSRF / auth check)."""
    return _page(
        "Forbidden",
        "<h1>Forbidden</h1><p>The request could not be verified. "
        '<a href="/">Back to Now Playing</a>.</p>',
    )
