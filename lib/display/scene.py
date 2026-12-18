"""Immutable Pi presentation contract, independent of controls, Pillow and SPI.

This is an internal scene model, not the Step 6 HTTP/asset wire format. IDs are
content hashes; revisions and cursors are instance-scoped counters. A control
revision alone advances the cursor, not the scene revision or asset identities.
All animation timestamps belong to ``server_instance``'s monotonic epoch.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from typing import Optional, Tuple

from display.layout import Layout, Rect
from display.motion import Motion
from display.theme import Theme


def content_id(kind: str, value: object) -> str:
    payload = json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return kind + ":" + hashlib.sha256(payload.encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class WallClock:
    sampled_at: float
    local_iso: str
    timezone: str
    utc_offset_seconds: int

    def at(self, now: float) -> datetime:
        """Use Pi wall time, never the renderer's timezone or monotonic epoch."""
        return datetime.fromisoformat(self.local_iso) + timedelta(seconds=now - self.sampled_at)


@dataclass(frozen=True)
class Row:
    role: str
    text: str
    asset_id: str
    viewport: Rect
    text_width: int
    text_height: int
    text_top: int
    font_name: str
    font_size: int
    color: Tuple[int, int, int]
    shadow_alpha: int
    motion: Motion


@dataclass(frozen=True)
class Overlays:
    volume: int = 0
    volume_started_at: float = 0.0
    volume_until: float = 0.0
    toast: str = ""
    toast_started_at: float = 0.0
    toast_until: float = 0.0
    fade_from: str = ""
    fade_started_at: float = 0.0
    fade_until: float = 0.0

    def volume_visible(self, now: float) -> bool:
        return self.volume_started_at <= now < self.volume_until

    def toast_visible(self, now: float) -> bool:
        return bool(self.toast) and self.toast_started_at <= now < self.toast_until


@dataclass(frozen=True)
class Scene:
    server_instance: str
    control_revision: int
    revision: int
    cursor: int
    layout_revision: str
    theme_revision: str
    layout: Layout
    theme: Theme
    logo_box: Rect
    background: str
    rows: Tuple[Row, ...]
    source: str
    source_label: str
    playing: bool
    power: bool
    rotation: int
    screen_mode: str
    idle_at: float
    overlays: Overlays
    wall_clock: WallClock
    top_shadow_alpha: int = 0

    def mode_at(self, now: float) -> str:
        if not self.power:
            return "off"
        if not self.playing and now >= self.idle_at and not self.overlays.volume_visible(now):
            return "idle"
        return "now_playing"

    def animating_at(self, now: float) -> bool:
        if self.mode_at(now) != "now_playing":
            return False
        fade = self.overlays
        if fade.fade_from and fade.fade_started_at <= now < fade.fade_until:
            return True
        return not fade.volume_visible(now) and any(
            row.motion.overflow > 0 and row.motion.pixels_per_second > 0 for row in self.rows
        )

    def next_deadline(self, now: float) -> Optional[float]:
        """Independent expirations: a toast must not keep an expired OSD visible."""
        if not self.power:
            return None
        events = [self.overlays.volume_until, self.overlays.toast_until, self.overlays.fade_until]
        if not self.playing:
            events.append(self.idle_at)
        wall = self.wall_clock.at(now)
        events.append(now + 60 - wall.second - wall.microsecond / 1_000_000)
        return min(event for event in events if event > now)


class SceneVersions:
    """Publisher-owned versions; sampling/animation calls do not change identity."""

    def __init__(self) -> None:
        self.current: Optional[Scene] = None

    def publish(self, candidate: Scene) -> Scene:
        previous = self.current
        if previous is None or previous.server_instance != candidate.server_instance:
            self.current = replace(candidate, revision=1, cursor=1)
            return self.current
        # Wall-clock re-correlation is updated without reissuing content/events.
        comparable = replace(
            candidate,
            control_revision=previous.control_revision,
            revision=previous.revision,
            cursor=previous.cursor,
            wall_clock=previous.wall_clock,
        )
        changed = comparable != previous
        control_changed = candidate.control_revision != previous.control_revision
        clock = candidate.wall_clock
        prior_clock = previous.wall_clock
        drift = abs((clock.at(clock.sampled_at) - prior_clock.at(clock.sampled_at)).total_seconds())
        clock_changed = (
            drift > 0.5
            or clock.timezone != prior_clock.timezone
            or clock.utc_offset_seconds != prior_clock.utc_offset_seconds
        )
        self.current = replace(
            candidate,
            revision=previous.revision + int(changed),
            cursor=previous.cursor + int(changed or control_changed or clock_changed),
        )
        return self.current
