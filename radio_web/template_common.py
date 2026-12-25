"""Server-rendered, HTML-escaped templates for the web administration UI.

Pages are built from Python strings without a template-engine dependency, with
:func:`html.escape` applied to **every** dynamic value. The shared stylesheet
and PiSonic logo assets are local, explicitly allowlisted assets; no page needs a CDN,
web font, or JavaScript to function.
"""

import html
import re
from typing import Any, Optional, Tuple

CSS_ASSET_VERSION = "25"
JS_ASSET_VERSION = "21"
LOGO_ASSET_VERSION = "3"

# Grouped navigation: (section_heading, tuple of (page_title, path, label)).
_NAV_GROUPS: Tuple[Tuple[str, Tuple[Tuple[str, str, str], ...]], ...] = (
    (
        "Playback",
        (
            ("Now playing", "/", "Now Playing"),
            ("Status", "/status", "Status"),
        ),
    ),
    (
        "Configuration",
        (
            ("Radio stations", "/stations", "Stations"),
            ("Music sources", "/sources", "Sources"),
            ("Audio", "/audio-hardware", "Audio"),
            ("Display", "/settings", "Display"),
            ("WiFi & network", "/network", "Network"),
            ("Device settings", "/device", "Device"),
            ("Maintenance", "/maintenance", "Maintenance"),
        ),
    ),
)

_NAV_ITEMS = tuple(item for _group, items in _NAV_GROUPS for item in items)

# Four compact bottom-tab destinations for narrow screens (< 900 px).
_TAB_BAR_ITEMS: Tuple[Tuple[str, str, str, str], ...] = (
    (
        "Now playing",
        "/",
        "Play",
        '<svg class="tab-icon" viewBox="0 0 24 24" aria-hidden="true">'
        '<path d="M8 5.5v13l11-6.5-11-6.5z" fill="currentColor"/></svg>',
    ),
    (
        "Radio stations",
        "/stations",
        "Stations",
        '<svg class="tab-icon" viewBox="0 0 24 24" aria-hidden="true">'
        '<rect x="3" y="7" width="18" height="12" rx="2.5" fill="none" stroke="currentColor" stroke-width="1.8"/>'
        '<path d="M7 7l8-3" stroke="currentColor" stroke-width="1.8" stroke-linecap="round"/>'
        '<circle cx="9" cy="13" r="2.2" fill="currentColor"/>'
        '<path d="M14 11.5h4M14 14.5h4" stroke="currentColor" stroke-width="1.8" stroke-linecap="round"/></svg>',
    ),
    (
        "Audio",
        "/audio-hardware",
        "Audio",
        '<svg class="tab-icon" viewBox="0 0 24 24" aria-hidden="true">'
        '<path d="M5 17V7M12 17V7M19 17V7" stroke="currentColor" stroke-width="1.8" stroke-linecap="round"/>'
        '<circle cx="5" cy="13" r="2.2" fill="currentColor"/>'
        '<circle cx="12" cy="9.5" r="2.2" fill="currentColor"/>'
        '<circle cx="19" cy="14" r="2.2" fill="currentColor"/></svg>',
    ),
    (
        "Status",
        "/status",
        "Status",
        '<svg class="tab-icon" viewBox="0 0 24 24" aria-hidden="true">'
        '<path d="M4 13h4l2.5-6 3.5 10 2.5-4H20" fill="none" stroke="currentColor" '
        'stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"/></svg>',
    ),
)

_PLAIN_HTTP_NOTICE = (
    '<p class="notice">This connection is not encrypted (plain HTTP). '
    "Only use it on your trusted home network.</p>"
)

_CONFIRM_DIALOG = (
    '<dialog id="confirm-dialog" class="maintenance-dialog" '
    'aria-labelledby="confirm-dialog-title" aria-describedby="confirm-dialog-body">'
    '<div class="wizard-shell"><div class="wizard-header">'
    '<h2 id="confirm-dialog-title">Confirm Action</h2>'
    '<button type="button" class="dialog-close btn-secondary" '
    'aria-label="Close confirmation">&times;</button></div>'
    '<p id="confirm-dialog-body"></p>'
    '<div class="btnrow">'
    '<button type="button" class="btn-secondary" id="confirm-dialog-cancel">Cancel</button>'
    '<button type="button" class="btn-danger-solid" id="confirm-dialog-accept">Confirm</button>'
    "</div></div></dialog>"
)


def _esc(value: Any) -> str:
    """HTML-escape any value, rendering ``None`` as an em dash placeholder."""
    if value is None:
        return "&mdash;"
    return html.escape(str(value))


def _fmt_uptime(seconds: Optional[float]) -> str:
    if seconds is None:
        return "&mdash;"
    total = int(seconds)
    days, rem = divmod(total, 86400)
    hours, rem = divmod(rem, 3600)
    minutes = rem // 60
    parts = []
    if days:
        parts.append(f"{days}d")
    if hours or days:
        parts.append(f"{hours}h")
    parts.append(f"{minutes}m")
    return _esc(" ".join(parts))


def _fmt_bytes(num: Optional[int]) -> str:
    if num is None:
        return "&mdash;"
    value = float(num)
    for unit in ("B", "KiB", "MiB", "GiB", "TiB"):
        if value < 1024 or unit == "TiB":
            return _esc(f"{value:.0f} {unit}" if unit == "B" else f"{value:.1f} {unit}")
        value /= 1024
    return _esc(num)


def _fmt_seconds_ago(seconds: Optional[float]) -> str:
    if seconds is None:
        return "&mdash;"
    return _esc(f"{seconds:.0f}s ago")


def _nav_sections(title: str, id_prefix: str = "nav") -> str:
    sections = []
    for index, (heading, items) in enumerate(_NAV_GROUPS):
        heading_id = _esc(f"{id_prefix}-group-{index}")
        links = []
        for item_title, path, label in items:
            current = ' aria-current="page"' if title == item_title else ""
            links.append(f'<a href="{path}"{current}>{_esc(label)}</a>')
        sections.append(
            f'<div class="nav-group" role="group" aria-labelledby="{heading_id}">'
            f'<p class="nav-group-label" id="{heading_id}">{_esc(heading)}</p>'
            f'<div class="nav-group-items">{"".join(links)}</div>'
            "</div>"
        )
    return "".join(sections)


def _auth_control(title: str, csrf_token: Optional[str]) -> str:
    if csrf_token:
        return (
            '<form class="logout-form" method="post" action="/logout">'
            f"{csrf_field(csrf_token)}"
            '<button type="submit" class="btn-secondary btn-signout">Sign Out</button>'
            "</form>"
        )
    if title in ("Sign in", "Set an admin password"):
        return ""
    return '<a class="button btn-secondary btn-signout" href="/login">Sign In</a>'


def _tab_bar(title: str) -> str:
    items = []
    for item_title, path, label, icon in _TAB_BAR_ITEMS:
        current = ' aria-current="page"' if title == item_title else ""
        items.append(
            f'<a class="tab-item" href="{path}"{current}>{icon}<span>{_esc(label)}</span></a>'
        )
    return f'<nav class="tab-bar" aria-label="Quick navigation">{"".join(items)}</nav>'


def _page(
    title: str,
    body: str,
    *,
    script: Optional[str] = f"/static/app.js?v={JS_ASSET_VERSION}",
    csrf_token: Optional[str] = None,
) -> str:
    """Wrap page ``body`` in the shared responsive application shell."""
    page_class = re.sub(r"[^a-z0-9]+", "-", title.lower()).strip("-")
    mobile_nav_markup = _nav_sections(title, "mobile-nav")
    primary_nav_markup = _nav_sections(title, "primary-nav")
    auth_markup = _auth_control(title, csrf_token)
    script_tag = f'<script src="{_esc(script)}" defer></script>' if script else ""
    return (
        "<!DOCTYPE html>\n"
        '<html lang="en"><head><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover">'
        '<meta name="theme-color" content="#f5f5f7" media="(prefers-color-scheme: light)">'
        '<meta name="theme-color" content="#0c0c0e" media="(prefers-color-scheme: dark)">'
        f"<title>{_esc(title)}</title>"
        f'<link rel="icon" href="/static/PiSonic-Logo.svg?v={LOGO_ASSET_VERSION}" type="image/svg+xml">'
        f'<link rel="stylesheet" href="/static/app.css?v={CSS_ASSET_VERSION}">'
        f"{script_tag}"
        '</head><body><a class="skip-link" href="#content">Skip to content</a>'
        '<div class="app-shell">'
        '<header class="site-header"><div class="header-inner">'
        '<div class="header-top">'
        '<a class="brand" href="/">'
        f'<img class="brand-logo" src="/static/PiSonic-Logo.svg?v={LOGO_ASSET_VERSION}" '
        'alt="PiSonic" width="128" height="36">'
        "</a>"
        f'<div class="header-actions">{auth_markup}'
        '<details class="mobile-menu">'
        '<summary class="button btn-secondary menu-toggle" aria-label="All sections">Menu</summary>'
        '<div class="mobile-menu-panel">'
        f'<nav class="mobile-nav" aria-label="All sections">{mobile_nav_markup}</nav>'
        f'<div class="mobile-menu-footer">{auth_markup}</div>'
        "</div></details></div></div>"
        f'<nav class="primary-nav" aria-label="Main navigation">{primary_nav_markup}</nav>'
        f'<div class="sidebar-footer">{auth_markup}</div>'
        "</div></header>"
        '<div class="app-content">'
        f'<main id="content" class="page page-{page_class}">{body}</main>'
        '<footer class="site-footer">PiSonic &middot; Local Control Panel</footer>'
        "</div></div>"
        f"{_tab_bar(title)}"
        f"{_CONFIRM_DIALOG}"
        "</body></html>"
    )


def csrf_field(token: str) -> str:
    """Return a hidden CSRF input for embedding in a state-changing form."""
    return f'<input type="hidden" name="csrf_token" value="{_esc(token)}">'


def _error_block(error: Optional[str]) -> str:
    if not error:
        return ""
    return f'<p class="warn" role="alert">{_esc(error)}</p>'


def _flash_block(message: Optional[str], error: Optional[str]) -> str:
    """Render an optional success message and/or error banner."""
    parts = []
    if message:
        parts.append(f'<p class="ok" role="status">{_esc(message)}</p>')
    if error:
        parts.append(f'<p class="warn" role="alert">{_esc(error)}</p>')
    return "".join(parts)
