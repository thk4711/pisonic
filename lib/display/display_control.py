# display_control.py
"""SPI display controller for the PiSonic now-playing UI.

Rendering architecture: a single background thread captures an immutable scene,
composes one full frame, and pushes it with a single SPI write. Elapsed-time
motion is independent of composition count. An event/deadline scheduler wakes
for changes, animations and a periodic self-healing repaint; other identical
frames are deduplicated. Pushes are throttled to ~20 fps.

The active panel is selected by the ``[display] panel`` key in
``display.conf``: ``st7789`` (default, 240×280) or ``gc9a01`` (240×240 round).
The factory in ``panel_factory`` maps the name to the right driver class so
this module never needs to know which panels exist.

Concurrency model (unchanged): exactly one thread (the compositor loop) writes
to the serial SPI panel; the radio/ADC/metadata threads only mutate shared
state guarded by ``self._state_lock`` and flip the dirty flag. The public API
consumed by ``radio.py`` — :meth:`DisplayController.update_metadata` and
:meth:`DisplayController.toggle_backlight` — is preserved.

The heavy pixel math (RGB565 packing, gradients, scrims, dominant colour)
lives in ``compositor.py`` as GIL-releasing numpy helpers; the safe-area
rectangle geometry lives in ``layout.py``. Workstream 2 layers the frame as
full-bleed art (real cover, or a dominant-colour radio backdrop with a crisp
centred logo) plus darkened top/bottom chrome bands that keep text legible.

The round GC9A01 panel drops those chrome bands entirely: the active source
(e.g. ``RADIO`` / ``SPOTIFY``) is shown as plain centred text at the very top
of the circle — there is no clock and no play/pause glyph — and the two
metadata rows sit close together near the bottom of the circle, all drawn
straight onto the artwork (no scrim), which frees the whole centre of the
circle for the station logo / cover art. The rectangular ST7789 layout is
unchanged.
"""

import logging
import os
import threading
from dataclasses import replace
from datetime import datetime
from time import monotonic
from typing import Mapping, Optional, Tuple, TypedDict, Union
from uuid import uuid4

import numpy as np
from appliance_watchdog import WorkerProgress
from display import compositor, panel_factory, textformat
from display import layout as layout_mod
from display import theme as theme_mod
from display.display_rendering import DisplayRenderingMixin
from display.motion import Motion, fade_at, position_at
from display.scene import Overlays, Row, Scene, SceneVersions, WallClock, content_id
from display.transient_state import TransientState
from PIL import Image, ImageDraw, ImageFont
from utilities import MANAGED_CONFIG_DIR, UtilityLibrary

utility = UtilityLibrary()
logger = logging.getLogger(__name__)

# Target frame cadence for pushes while animating (~20 fps). Idle frames never
# transmit at all, so this only bounds the busy (scrolling) case.
_FRAME_INTERVAL = 0.05
# Force a full self-healing repaint by elapsed time, including static screens.
_SELF_HEAL_SECONDS = 30.0
_PROVISION_STATUS_FILE = os.environ.get(
    "RADIO_PROVISIONING_STATUS_FILE", "/data/radio/provisioning-status"
)

Font = Union[ImageFont.FreeTypeFont, ImageFont.ImageFont]
Color = Tuple[int, int, int]


class TextRow(TypedDict):
    text: str
    position: int
    direction: str
    scrolling: bool
    y: int
    row_h: int
    font: Font
    color: Color
    motion: Motion


class DisplayMetadata(TypedDict):
    title: TextRow
    name: TextRow
    raw_name: str
    raw_title: str
    cover: str
    md5: str
    art_mode: str
    state: bool
    source: str


class RowSnapshot(TypedDict):
    text: str
    position: int
    text_width: int
    text_height: int
    text_top: int
    font: Font
    color: Color
    y: int
    row_h: int
    scrolling: bool
    viewport: layout_mod.Rect
    shadow_alpha: int


# All display constants (safe-area geometry, typography, colours, motion
# timings) live in ``theme.py`` as the shipped ``Theme`` defaults and are read
# from the resolved theme at construction time (``self.theme.*``).  There are
# no module-level constant duplicates here.


class DisplayController(DisplayRenderingMixin):
    """Owns the SPI panel and composes one full frame from shared state."""

    def __init__(self) -> None:
        """Initialise the display, layout, render buffers and update thread."""
        self.module_location = os.path.dirname(os.path.abspath(__file__))
        conf = utility.read_config_layered(
            f"{self.module_location}/display.conf",
            os.path.join(MANAGED_CONFIG_DIR, "display.ini"),
        )

        # Resolve the [ui] theme (Workstream 5). Absent section -> shipped
        # defaults (byte-identical to the pre-theme look); malformed values fall
        # back per key and never block boot. Every draw site below reads these
        # instance attributes so the whole UI is themeable from one section.
        self.theme = theme_mod.build_theme(conf.get("ui"))
        t = self.theme

        # Display settings
        self.width = conf["display"]["width"]
        self.height = conf["display"]["height"]
        panel_name = conf["display"].get("panel", "st7789")
        # Shape drives the whole layout/OSD/idle geometry. The round GC9A01 gets
        # a circle-aware layout (centred text, top-arc symbols, ring gauge);
        # every other panel keeps the rectangular ST7789 layout byte-identical.
        self.shape = "round" if str(panel_name).strip().lower() == "gc9a01" else "rect"
        PanelClass = panel_factory.get_panel_class(panel_name)
        self.disp = PanelClass(
            rst=conf["display"]["rst"],
            dc=conf["display"]["dc"],
            bl=conf["display"]["bl"],
            spi_bus=conf["display"].get("spi_bus", 0),
            spi_device=conf["display"].get("spi_device", 0),
            spi_freq=conf["display"].get("spi_freq", 40000000),
        )
        self.disp.Init()
        self.disp.bl_DutyCycle(0)
        # NOTE: deliberately NOT calling self.disp.clear() here. clear() fills
        # the panel white, which would briefly flash over the early boot splash
        # during the handoff. Init() already leaves the panel's GRAM undefined,
        # and the branded splash frame pushed at the end of __init__ overwrites
        # the whole panel before the backlight is turned on (radio.py calls
        # toggle_backlight(True) only later), so nothing garbage is ever visible.
        # Font hierarchy (Workstream 3): bold title, regular artist, small badge.
        # Sizes come from the resolved theme (Workstream 5).
        fonts_dir = f"{self.module_location}/fonts"
        self.font_title = self._load_font(
            f"{fonts_dir}/Roboto-Condensed-Bold.ttf",
            f"{fonts_dir}/Roboto-Condensed-Regular.ttf",
            t.title_size,
        )
        self.font_artist = self._load_font(
            f"{fonts_dir}/Roboto-Condensed-Regular.ttf",
            f"{fonts_dir}/Roboto-Condensed-Regular.ttf",
            t.artist_size,
        )
        self.font_small = self._load_font(
            f"{fonts_dir}/Roboto-Condensed-Bold.ttf",
            f"{fonts_dir}/Roboto-Condensed-Regular.ttf",
            t.small_size,
        )
        # Dedicated clock font for the top status strip: a little larger than
        # font_small so the time reads clearly, without enlarging the source
        # badge or the volume OSD (which stay on font_small).
        self.font_clock_status = self._load_font(
            f"{fonts_dir}/Roboto-Condensed-Bold.ttf",
            f"{fonts_dir}/Roboto-Condensed-Regular.ttf",
            t.clock_size,
        )
        # Large fonts for the idle clock screensaver (Workstream 4.4).
        self.font_clock = self._load_font(
            f"{fonts_dir}/Roboto-Condensed-Bold.ttf",
            f"{fonts_dir}/Roboto-Condensed-Regular.ttf",
            t.clock_large_size,
        )
        self.font_date = self._load_font(
            f"{fonts_dir}/Roboto-Condensed-Regular.ttf",
            f"{fonts_dir}/Roboto-Condensed-Regular.ttf",
            t.date_size,
        )
        self.background_color = t.background_color
        self.font_color = t.text_color
        # Neutral backdrop colour used when radio mode has no logo to sample.
        self.no_art_color = t.no_art_color
        self.is_on = False

        # Shared display state is mutated by the radio/ADC/metadata threads and
        # consumed by the single compositor thread. ``_dirty`` marks that the
        # composed frame content changed and must be re-pushed; scrolling rows
        # additionally keep the loop animating (see ``_any_scrolling``).
        self._state_lock = threading.RLock()
        self._dirty = True
        self._wake = threading.Event()
        self._scene_versions = SceneVersions()
        self._remote_sink = None
        self._server_instance = str(uuid4())
        self._control_revision = 0
        self._background_id = ""
        self._fade_from_id = ""
        self._prepared_assets: dict[str, bytes] = {}
        self._row_cache: dict[str, Row] = {}

        # Safe-area layout: a full-bleed art layer with darkened top/bottom
        # chrome bands, everything inset from the rounded corners. The two text
        # rows live in the bottom band; the top band holds the status strip
        # (source badge + clock + play/pause glyph).
        self.layout = layout_mod.compute_layout(
            self.width,
            self.height,
            inset=t.safe_inset,
            band_height=t.top_band_height,
            bottom_band_height=t.bottom_band_height,
            shape=self.shape,
        )
        # Bottom band stacks the primary (track) row above the secondary
        # (artist/station) row. Give the bold title the larger share.
        band = self.layout.bottom_band
        self.title_row_h = int(band.h * 0.55)
        self.artist_row_h = band.h - self.title_row_h
        self.title_y = band.y
        self.name_y = band.y + self.title_row_h
        # Fallback tiles fit inside the safe area between the bands (never
        # under the chrome); real station logos span the width and covers fill
        # the panel.
        self.logo_box = layout_mod.Rect(
            self.layout.safe.x,
            self.layout.top_band.bottom,
            self.layout.safe.w,
            self.layout.bottom_band.y - self.layout.top_band.bottom,
        )

        # Motion is measured in pixels/second, independent of composition calls.
        #
        # The two rows are populated from split_artist_title(): ``title`` holds
        # the primary (track) line and ``name`` the secondary (artist/station).
        # ``art_mode`` selects the art layer, ``state`` the play/pause flag, and
        # ``source`` the backend name for the status-strip badge.
        self.metadata: DisplayMetadata = {
            "title": {
                "text": " ",
                "position": 0,
                "motion": Motion(monotonic(), t.title_scroll_pps, 0),
                "direction": "left",
                "scrolling": False,
                "y": self.title_y,
                "row_h": self.title_row_h,
                "font": self.font_title,
                "color": self.font_color,
            },
            "name": {
                "text": " ",
                "position": 0,
                "motion": Motion(monotonic(), t.artist_scroll_pps, 0),
                "direction": "left",
                "scrolling": False,
                "y": self.name_y,
                "row_h": self.artist_row_h,
                "font": self.font_artist,
                "color": t.subtext_color,
            },
            "raw_name": "",
            "raw_title": "",
            "cover": "",
            "md5": "0",
            "art_mode": "radio",
            "state": False,
            "source": "",
        }
        # Last clock string pushed (HH:MM); a change flags the frame dirty so the
        # clock updates about once a minute without any other SPI traffic.
        self._last_clock = ""

        # Transient overlay state (Workstream 4). ``monotonic()`` deadlines in
        # the future keep the compositor loop animating and are re-checked in
        # ``_transient_active``; when a deadline lapses the loop repaints once
        # more (a "timed dirty") so the overlay clears itself with no lingering
        # SPI traffic. Mutated under ``_state_lock`` like all shared state.
        # All time-based overlays (volume OSD, preset toast, art crossfade and
        # the idle-activity timestamp) live in this dependency-free state
        # machine. DisplayController still owns ``_state_lock`` and calls into
        # it while holding the lock, so the concurrency model is unchanged.
        self._transient = TransientState(clock=lambda: monotonic())

        # Cache of the composed static art layer (background + logo/cover +
        # scrims). Its key also includes fallback inputs (source/name), while
        # animating frames redraw text over a copy of this cached layer instead
        # of re-fitting art / recomputing the dominant colour.
        self._art_cache_key: Tuple[
            Optional[str], Optional[str], Optional[str], Optional[str], Optional[str]
        ] = (None, None, None, None, None)
        self._art_layer: Optional[Image.Image] = None

        # Adaptive-shadow bookkeeping (round panel only). The round layout draws
        # white text straight onto the artwork (no scrim bars). To keep it
        # readable over a light background without changing the text colour, the
        # background luminance under each text zone is sampled once per art layer
        # (keyed by ``_art_cache_key``) and used to fade in a soft glyph outline.
        # ``None`` means "not sampled yet / dark art" and yields the historical
        # 1px drop shadow, so the shipped look is unchanged over dark art.
        self._top_bg_luma: Optional[float] = None
        self._bottom_bg_luma: Optional[float] = None

        # Reusable draw scratch for measuring text without allocating per call.
        self._measure_img = Image.new("RGB", (self.width, self.layout.bottom_band.h))
        self._measure_draw = ImageDraw.Draw(self._measure_img)

        # Signature of the last frame actually pushed to the panel, used to
        # suppress a redundant SPI transmit when a recompose yields an identical
        # frame (e.g. a metadata poll that changed nothing on screen).
        self._last_frame_sig: Optional[bytes] = None

        # Re-paint the branded PiSonic-logo splash so the display continues to
        # show the exact same frame the early boot splash already drew, seamlessly
        # bridging the panel re-init above until the first real metadata frame
        # arrives (Workstream 4.6). It is a normal composed full frame, so it
        # counts as the single initial push.
        self._push_frame(self._render_splash(), force=True)

        # The early boot splash left the backlight on, but constructing the panel
        # above drives it to 0% (see lcdconfig.RaspberryPi.__init__). Now that the
        # branded splash frame is in GRAM, turn the backlight back on immediately
        # so the logo stays lit continuously across the handoff instead of going
        # black for the ~1 s until radio.py reads the power switch. radio.py's
        # toggle_backlight() remains the authority afterwards and will blank the
        # panel a moment later if the power switch is off.
        self.disp.bl_DutyCycle(100)
        with self._state_lock:
            self.is_on = True

        # Start the single compositor/writer thread.
        self.progress = WorkerProgress()
        self.update_text_thread = threading.Thread(target=self.update_text, daemon=True)
        self._stop = threading.Event()
        self.update_text_thread.start()

    def close(self, timeout: float = 2.0) -> bool:
        """Stop the single SPI writer before the controller releases GPIO."""
        self._stop.set()
        self._wake.set()
        self.update_text_thread.join(timeout)
        return not self.update_text_thread.is_alive()

    @staticmethod
    def _load_font(primary_path: str, fallback_path: str, size: int) -> ImageFont.FreeTypeFont:
        """Load ``primary_path`` at ``size``, falling back to ``fallback_path``.

        Keeps the app running if the bold weight is somehow missing (e.g. a
        partial deploy): the regular weight is used instead of crashing.
        """
        try:
            return ImageFont.truetype(primary_path, size)
        except Exception as e:  # pragma: no cover - defensive
            logger.warning(f"Font '{primary_path}' unavailable ({e}); using fallback")
            return ImageFont.truetype(fallback_path, size)

    def toggle_backlight(self, status: bool) -> None:
        """Turn the backlight on/off and flag a repaint when turning on.

        Args:
            status (bool): True to power the panel on, False to blank it.
        """
        with self._state_lock:
            self.is_on = status
            if status:
                self._dirty = True
            self._wake.set()
        if status:
            self.disp.bl_DutyCycle(100)
        else:
            self.disp.bl_DutyCycle(0)

    def show_volume(self, pct: int) -> None:
        """Show the auto-hiding volume OSD at ``pct`` (0..100).

        Called from the ADC/volume thread (via ``radio.py``) whenever the knob
        moves. Records the level and a fresh ``monotonic()`` deadline so the
        bottom band shows a progress bar for ``theme.osd_duration`` seconds, then
        auto-restores the title/artist rows. Only flips shared state + the dirty
        flag; the single compositor thread does the drawing.

        Args:
            pct (int): The new volume level, clamped to 0..100.
        """
        pct = max(0, min(100, int(pct)))
        with self._state_lock:
            self._transient.show_volume(pct, self.theme.osd_duration)
            for key in ("title", "name"):
                row = self.metadata["title"] if key == "title" else self.metadata["name"]
                row["motion"] = row["motion"].pause(
                    self._transient.osd_started_at, self._transient.osd_until
                )
            self._dirty = True
            self._wake.set()

    def show_toast(self, text: str) -> None:
        """Show a brief centred preset toast naming the selected station.

        Called from the button thread (via ``radio.py``) when a preset is
        pressed. Records the text and a fresh ``monotonic()`` deadline; the
        compositor thread draws a centred pill over the current frame for
        ``theme.toast_duration`` seconds, then repaints once to clear it. Pressing a
        preset also counts as activity, so it dismisses the idle screensaver.

        Args:
            text (str): Station name to display (blank clears any pending toast).
        """
        text = (text or "").strip()
        with self._state_lock:
            self._transient.show_toast(text, self.theme.toast_duration)
            self._dirty = True
            self._wake.set()

    def set_control_revision(self, server_instance: str, revision: int) -> None:
        """Cheap control correlation only; no artwork/backend work on this path."""
        with self._state_lock:
            if server_instance == self._server_instance and revision <= self._control_revision:
                return
            self._server_instance = server_instance
            self._control_revision = revision
            self._wake.set()

    def update_metadata(
        self,
        name: str,
        title: str,
        cover: str,
        md5: str = "0",
        state: Optional[bool] = None,
        art_mode: Optional[str] = None,
        source: Optional[str] = None,
    ) -> None:
        """Update the shared metadata that the compositor thread renders.

        The raw ``name``/``title`` are split into the two bottom-band rows by
        :func:`textformat.split_artist_title`: the primary (track) line goes to
        the ``title`` row, the secondary (artist/station) line to the ``name``
        row. A row's scroll position only resets when its displayed text
        actually changes.

        Args:
            name (str): Source ``name`` field (artist for Spotify/AirPlay, or
                station for MPD).
            title (str): Source ``title`` field (track, or radio stream title).
            cover (str): Path to the cover-art/logo image (or "" for none).
            md5 (str): Hash of the cover; used to skip redundant redraws.
            state (bool, optional): Play/pause state; drives the status glyph.
                ``None`` leaves the previous value unchanged.
            art_mode (str, optional): ``"radio"`` or ``"cover"``; ``None``
                leaves the previous mode unchanged.
            source (str, optional): Active backend name (``"mpd"``/``"spotify"``
                /``"airplay"``) for the status-strip badge. ``None`` leaves it
                unchanged.
        """
        with self._state_lock:
            if art_mode is not None and art_mode != self.metadata["art_mode"]:
                self.metadata["art_mode"] = art_mode
                self._dirty = True
            if source is not None and source != self.metadata["source"]:
                self.metadata["source"] = source
                self._dirty = True
            if cover != self.metadata["cover"] or md5 != self.metadata["md5"]:
                self.metadata["cover"] = cover
                self.metadata["md5"] = md5
                self._dirty = True
            if state is not None and state != self.metadata["state"]:
                self.metadata["state"] = state
                self._transient.mark_activity()
                self._dirty = True

            # Idle-screensaver bookkeeping (4.4): any *playback* keeps the radio
            # "active" and resets the idle timer, so the clock only appears after
            # a stretch of not playing. A fresh metadata push while playing also
            # counts as activity.
            # A playing scene cannot idle. Start its idle deadline on transition
            # to stopped, not on every identical three-second backend poll.

            # Recompute the primary/secondary rows whenever the raw inputs or
            # the mode changed (the mode affects the split for radio vs cover).
            if (
                name != self.metadata["raw_name"]
                or title != self.metadata["raw_title"]
                or art_mode is not None
            ):
                self.metadata["raw_name"] = name
                self.metadata["raw_title"] = title
                primary, secondary = textformat.split_artist_title(
                    name, title, self.metadata["art_mode"]
                )
                if primary != self.metadata["title"]["text"]:
                    self.metadata["title"].update(
                        {"text": primary, "position": 0, "direction": "left"}
                    )
                    self._dirty = True
                    self._reset_motion("title")
                if secondary != self.metadata["name"]["text"]:
                    self.metadata["name"].update(
                        {"text": secondary, "position": 0, "direction": "left"}
                    )
                    self._dirty = True
                    self._reset_motion("name")
            if self._dirty:
                self._wake.set()

    def _reset_motion(self, key: str) -> None:
        row = self.metadata["title"] if key == "title" else self.metadata["name"]
        now = monotonic()
        row["motion"] = Motion(now, row["motion"].pixels_per_second, 0).pause(
            now, self._transient.osd_until
        )
        self._row_cache.pop(key, None)

    def _round_center_radius(self) -> Tuple[int, int, int]:
        """Return the round-panel inscribed-circle ``(cx, cy, radius)``.

        Reads the geometry ``compute_layout`` stored on the round ``Layout``;
        falls back to the panel centre / half-min-dimension if (defensively) the
        round fields are missing, so a draw site never crashes.
        """
        center = self.layout.center
        radius = self.layout.radius
        if center is not None and radius is not None:
            return center.x, center.y, radius
        return self.width // 2, self.height // 2, min(self.width, self.height) // 2

    def _chord_at(self, y: int) -> int:
        """Return the inscribed-circle chord width at row ``y`` (round mode).

        In rectangular mode there is no circle to clamp to, so the full frame
        width is returned. Round mode clamps to :func:`layout.chord_width` so no
        element crosses the circular edge.
        """
        if self.shape != "round":
            return self.width
        cx, cy, radius = self._round_center_radius()
        return layout_mod.chord_width(y, radius, cy)

    def _sample_band_luma(self, arr: np.ndarray, top: int, bottom: int) -> Optional[float]:
        """Return the mean luminance of the art rows a text zone covers.

        Samples ``arr`` (the composed art RGB buffer) over rows ``[top, bottom)``
        clamped to the inscribed circle's chord at the band centre so the
        transparent/black corners outside the circle are not averaged in. Returns
        ``None`` when the region is empty, in which case callers keep the plain
        drop shadow (dark-art behaviour).

        Args:
            arr: ``HxWx3`` ``uint8`` art buffer.
            top: First row of the text zone (inclusive).
            bottom: Row just past the zone (exclusive).
        """
        height, width = arr.shape[:2]
        top = max(0, min(int(top), height))
        bottom = max(0, min(int(bottom), height))
        if bottom <= top:
            return None
        chord = max(1, self._chord_at((top + bottom) // 2))
        x0 = max(0, (width - chord) // 2)
        x1 = min(width, x0 + chord)
        if x1 <= x0:
            return None
        region = arr[top:bottom, x0:x1]
        return compositor.relative_luminance(compositor.dominant_color(region))

    def _shadow_alpha_for(self, y: int) -> int:
        """Return the glyph-outline alpha (0..255) for text drawn at row ``y``.

        Zero means "no adaptive outline — use the plain 1px drop shadow" (the
        shipped look). Above the theme's ``adaptive_shadow_luma`` threshold the
        outline fades in linearly with the sampled background luminance, capped
        at a deliberately gentle maximum so the effect only *improves
        readability* over light art rather than looking like a hard outline.
        Always 0 on the rectangular panel or when the feature is disabled.
        """
        if self.shape != "round" or not self.theme.adaptive_shadow:
            return 0
        # Pick the zone whose luminance we sampled: the bottom text band covers
        # the title/artist rows; anything higher up (the top source label) uses
        # the top sample.
        luma = self._top_bg_luma
        if y >= self.layout.bottom_band.y:
            luma = self._bottom_bg_luma
        if luma is None:
            return 0
        threshold = float(self.theme.adaptive_shadow_luma)
        span = max(1.0, 255.0 - threshold)
        # 0 at the threshold, 1 as the background approaches pure white.
        frac = max(0.0, min(1.0, (luma - threshold) / span))
        # Gentle cap: even fully white art only gets a soft ~55% outline so the
        # white text keeps its character instead of gaining a hard black edge.
        return int(round(frac * 140))

    def _draw_text_with_shadow(
        self,
        draw: ImageDraw.ImageDraw,
        pos: Tuple[int, int],
        text: str,
        font: Font,
        fill: Color,
        shadow_alpha: Optional[int] = None,
    ) -> None:
        """Draw ``text`` with a shadow whose strength adapts to the background.

        Over dark art (or on the rectangular panel) this is byte-identical to the
        historical single 1px drop shadow. Over light art on the round panel it
        additionally lays down a soft, semi-transparent dark outline around the
        glyphs — faded in with the background luminance (see
        :meth:`_shadow_alpha_for`) — so white text keeps a readable edge without
        changing colour.
        """
        x, y = pos
        # Historical 1px drop shadow (kept in all cases as the base layer).
        draw.text((x + 1, y + 1), text, font=font, fill=self.theme.shadow_color)

        alpha = self._shadow_alpha_for(y) if shadow_alpha is None else shadow_alpha
        if alpha > 0:
            # Soft 8-way outline in the shadow colour at the computed alpha. The
            # outline is composited via an RGBA overlay so it stays translucent
            # (a plain draw.text would be fully opaque). One overlay covers the
            # whole frame the caller is drawing into.
            base = self._draw_image(draw)
            if base is not None:
                sc = self.theme.shadow_color
                overlay = Image.new("RGBA", base.size, (0, 0, 0, 0))
                odraw = ImageDraw.Draw(overlay)
                for dx, dy in (
                    (-1, -1),
                    (0, -1),
                    (1, -1),
                    (-1, 0),
                    (1, 0),
                    (-1, 1),
                    (0, 1),
                    (1, 1),
                ):
                    odraw.text((x + dx, y + dy), text, font=font, fill=(sc[0], sc[1], sc[2], alpha))
                base.paste(overlay, (0, 0), overlay)

        draw.text((x, y), text, font=font, fill=fill)

    def _measure(self, text: str, font: Font) -> Tuple[int, int, int]:
        """Return ``(width, height, top)`` of ``text`` in ``font``.

        ``top`` is the bbox's top offset (``bbox[1]``); subtracting it when
        drawing makes vertical centring exact instead of biased downward by the
        font's internal top bearing.
        """
        bbox = self._measure_draw.textbbox((0, 0), text, font=font)
        return int(bbox[2] - bbox[0]), int(bbox[3] - bbox[1]), int(bbox[1])

    def _scene_row(self, key: str, row: Optional[TextRow] = None) -> Row:
        """Measure only changed content; motion samples never invalidate assets."""
        if row is None:
            row = self.metadata["name"] if key == "name" else self.metadata["title"]
        cached = self._row_cache.get(key)
        alpha = self._shadow_alpha_for(row["y"])
        if (
            cached is not None
            and cached.shadow_alpha == alpha
            and cached.text == (f" {row['text']} " if cached.motion.overflow else row["text"])
            and cached.color == row["color"]
        ):
            return replace(cached, motion=replace(row["motion"], overflow=cached.motion.overflow))
        font = row["font"]
        text = row["text"]
        text_width, text_height, text_top = self._measure(text, font)
        if self.shape == "round":
            row_mid = row["y"] + row["row_h"] // 2
            safe_w = max(1, self._chord_at(row_mid))
        else:
            safe_w = self.layout.safe.w
        overflow = text_width > safe_w
        if overflow:
            text = f" {text} "
            text_width, text_height, text_top = self._measure(text, font)
        row["scrolling"] = overflow
        viewport = layout_mod.Rect((self.width - safe_w) // 2, row["y"], safe_w, row["row_h"])
        font_name = (
            "Roboto-Condensed-Bold.ttf" if key == "title" else "Roboto-Condensed-Regular.ttf"
        )
        size = self.theme.title_size if key == "title" else self.theme.artist_size
        motion = replace(row["motion"], overflow=max(0, text_width - safe_w))
        result = Row(
            key,
            text,
            content_id(
                "row",
                (
                    text,
                    font_name,
                    size,
                    row["color"],
                    self.theme.shadow_color,
                    alpha,
                    text_width,
                    text_height,
                    text_top,
                ),
            ),
            viewport,
            text_width,
            text_height,
            text_top,
            font_name,
            size,
            row["color"],
            alpha,
            motion,
        )
        self._row_cache[key] = result
        return result

    def _advance_scroll(self, key: str) -> RowSnapshot:
        """Compatibility diagnostic: sample motion without advancing its phase."""
        row = self._scene_row(key)
        snap = self._row_snapshot(row, monotonic())
        target = self.metadata["name"] if key == "name" else self.metadata["title"]
        target["position"] = snap["position"]
        return snap

    def _row_snapshot(self, row: Row, now: float) -> RowSnapshot:
        return {
            "text": row.text,
            "position": int(round(position_at(row.motion, now))),
            "text_width": row.text_width,
            "text_height": row.text_height,
            "text_top": row.text_top,
            "font": self.font_title if row.role == "title" else self.font_artist,
            "color": row.color,
            "y": row.viewport.y,
            "row_h": row.viewport.h,
            "scrolling": row.motion.overflow > 0,
            "viewport": row.viewport,
            "shadow_alpha": row.shadow_alpha,
        }

    def _draw_row(self, frame: Image.Image, draw: ImageDraw.ImageDraw, snap: RowSnapshot) -> None:
        """Draw one text row onto the full-frame canvas.

        Rows are anchored inside the safe-area bottom band; a scrolling row
        clamps its horizontal travel to the safe-area width so text never
        drifts into the rounded corners. A scrolling row additionally gets a
        soft ``theme.edge_fade_px`` fade at each end (Workstream 4.3) so text
        dissolves into the background instead of hard-clipping at the safe-area
        edge.

        Args:
            frame: The full 240x280 RGB frame (needed to sample the background
                under a scrolling row for the edge fade).
            draw: Draw context bound to ``frame``.
            snap: Row snapshot from :meth:`_advance_scroll` (carries its own
                font, colour, top ``y`` and row height).
        """
        text = snap["text"]
        text_width = snap["text_width"]
        text_height = snap["text_height"]
        text_top = snap["text_top"]
        font = snap["font"]
        # Centre within the row and undo the font's top bearing (``text_top``)
        # so descenders are not clipped by the tight row.
        text_y = snap["y"] + (snap["row_h"] - text_height) // 2 - text_top

        if not snap["scrolling"]:
            text_x = (self.width - text_width) // 2
            # Subtle shadow keeps text legible over the scrim/art. On the round
            # panel the shadow strength additionally adapts to the background
            # luminance so white text stays readable over light artwork.
            self._draw_text_with_shadow(
                draw, (text_x, text_y), text, font, snap["color"], snap["shadow_alpha"]
            )
            return

        # Scrolling row: render the text (with shadow) onto a copy of the
        # safe-area-wide band region, then composite it back with faded left/
        # right edges so glyphs entering/leaving dissolve rather than clip.
        # On the round panel the window is clamped to the inscribed circle's
        # chord at this row (centred on the panel) instead of the full square
        # safe area, so scrolling text never crosses the circular edge.
        rx0, rx1 = snap["viewport"].x, snap["viewport"].right
        ry0 = snap["y"]
        ry1 = snap["y"] + snap["row_h"]
        base_region = frame.crop((rx0, ry0, rx1, ry1))
        text_layer = base_region.copy()
        tdraw = ImageDraw.Draw(text_layer)
        text_x = snap["position"]  # relative to the region's left (safe.x)
        tdraw.text((text_x + 1, text_y - ry0 + 1), text, font=font, fill=self.theme.shadow_color)
        # Adaptive outline (round panel, light art): a soft semi-transparent
        # dark rim around the glyphs, faded in with the background luminance,
        # rendered into the region so it moves with the scrolling text.
        alpha = snap["shadow_alpha"]
        if alpha > 0:
            sc = self.theme.shadow_color
            overlay = Image.new("RGBA", text_layer.size, (0, 0, 0, 0))
            odraw = ImageDraw.Draw(overlay)
            for dx, dy in ((-1, -1), (0, -1), (1, -1), (-1, 0), (1, 0), (-1, 1), (0, 1), (1, 1)):
                odraw.text(
                    (text_x + dx, text_y - ry0 + dy),
                    text,
                    font=font,
                    fill=(sc[0], sc[1], sc[2], alpha),
                )
            text_layer = text_layer.convert("RGBA")
            text_layer.paste(overlay, (0, 0), overlay)
            text_layer = text_layer.convert("RGB")
            tdraw = ImageDraw.Draw(text_layer)
        tdraw.text((text_x, text_y - ry0), text, font=font, fill=snap["color"])

        fade = self.theme.edge_fade_px
        blended = compositor.horizontal_edge_fade(
            np.asarray(base_region),
            np.asarray(text_layer),
            fade,
            fade,
        )
        frame.paste(Image.fromarray(blended, "RGB"), (rx0, ry0))

    def _render_frame(self) -> Image.Image:
        """Compose the full 240x280 frame from the current shared state.

        Priority of what fills the frame:

        1. Idle clock screensaver (4.4) — when the radio is on but has not been
           playing for ``_IDLE_TIMEOUT``: a large clock, the date, and the last
           source, over a dark gradient.
        2. Otherwise the now-playing layout: the cached static art layer (with a
           brief crossfade from the previous art, 4.1), the top-band status
           strip, then either the volume OSD (4.2) or the two text rows.

        The preset toast (4.5) is drawn last, on top of everything.
        """
        scene = self.snapshot_scene()
        now = monotonic()
        frame = self.render_scene(scene, self._prepared_assets, now)
        with self._state_lock:
            for row in scene.rows:
                target = self.metadata["title"] if row.role == "title" else self.metadata["name"]
                target["position"] = int(round(position_at(row.motion, now)))
                target["scrolling"] = row.motion.overflow > 0
        return frame

    def snapshot_scene(self) -> Scene:
        """Prepare on the display worker, then publish an immutable presentation.

        This method is not called from the audio-control worker or HTTP. An
        optional sink enqueues immutable data for the bounded remote publisher.
        """
        with self._state_lock:
            metadata = self.metadata.copy()
            metadata["title"] = self.metadata["title"].copy()
            metadata["name"] = self.metadata["name"].copy()
            transient = self._transient
            overlays = Overlays(
                volume=transient.volume_pct,
                volume_started_at=transient.osd_started_at,
                volume_until=transient.osd_until,
                toast=transient.toast_text,
                toast_started_at=transient.toast_started_at,
                toast_until=transient.toast_until,
            )
            power = self.is_on
            idle_at = transient.last_activity + self.theme.idle_timeout
            instance, control_revision = self._server_instance, self._control_revision
        self._build_art_layer(metadata)
        now = monotonic()
        wall = datetime.now().astimezone()
        offset = wall.utcoffset()
        with self._state_lock:
            transient = self._transient
            if not transient.crossfade_active():
                transient.clear_crossfade()
            overlays = replace(
                overlays,
                fade_from=self._fade_from_id,
                fade_started_at=transient.crossfade_started_at,
                fade_until=transient.crossfade_until,
            )
            mode = "off" if not power else "now_playing"
            scene = Scene(
                instance,
                control_revision,
                0,
                0,
                content_id("layout", self.layout),
                content_id("theme", self.theme),
                self.layout,
                self.theme,
                self.logo_box,
                self._background_id,
                (
                    self._scene_row("title", metadata["title"]),
                    self._scene_row("name", metadata["name"]),
                ),
                metadata["source"],
                textformat.source_label(metadata["source"], metadata["art_mode"]),
                metadata["state"],
                power,
                180 if self.theme.rotate_180 else 0,
                mode,
                idle_at,
                overlays,
                WallClock(
                    now,
                    wall.isoformat(),
                    wall.tzname() or "",
                    int(offset.total_seconds()) if offset else 0,
                ),
                self._shadow_alpha_for(self.layout.top_band.y),
            )
            published = self._scene_versions.publish(replace(scene, screen_mode=scene.mode_at(now)))
            sink = self._remote_sink
        if sink is not None:
            try:
                sink(published, self.scene_assets())
            except Exception:
                logger.exception("Unable to enqueue remote scene")
        return published

    def set_remote_sink(self, sink) -> None:
        """Install an optional bounded enqueue callback, never an encoder."""
        with self._state_lock:
            self._remote_sink = sink
            self._wake.set()

    def scene_assets(self) -> Mapping[str, bytes]:
        """Immutable RGB bytes for replay and the separate remote asset encoder."""
        return dict(self._prepared_assets)

    def render_scene(self, scene: Scene, assets: Mapping[str, bytes], now: float) -> Image.Image:
        """Replay from a scene + prepared assets only, without backend/metadata I/O.

        ``now`` must be mapped to the Pi epoch using the protocol time exchange.
        A renderer is configured for one layout/theme, including its loaded fonts.
        Rotation is applied only at the final panel push, as before.
        """
        if (
            scene.layout != self.layout
            or scene.theme != self.theme
            or scene.logo_box != self.logo_box
            or scene.rotation != (180 if self.theme.rotate_180 else 0)
        ):
            raise ValueError("Scene requires a renderer with matching layout and theme")
        mode = scene.mode_at(now)
        if mode == "off":
            return Image.new("RGB", (self.width, self.height), "black")
        if mode == "idle":
            frame = self._render_screensaver(scene, now)
        else:
            frame = Image.frombytes("RGB", (self.width, self.height), assets[scene.background])
            overlay = scene.overlays
            progress = fade_at(overlay.fade_started_at, overlay.fade_until, now)
            if overlay.fade_from and progress < 1:
                old = Image.frombytes("RGB", frame.size, assets[overlay.fade_from])
                frame = Image.blend(old, frame, progress)
            draw = ImageDraw.Draw(frame)
            self._draw_status_strip(draw, scene, now)
            if overlay.volume_visible(now):
                if self.shape == "round":
                    self._draw_volume_osd_round(draw, overlay.volume)
                else:
                    self._draw_volume_osd(draw, overlay.volume)
            else:
                for row in scene.rows:
                    self._draw_row(frame, draw, self._row_snapshot(row, now))
        if scene.overlays.toast_visible(now):
            self._draw_toast(ImageDraw.Draw(frame), scene.overlays.toast)
        return frame

    def _compose_now_playing(self) -> Image.Image:
        """Compatibility entry point; all composition uses the scene contract."""
        return self._render_frame()

    def _crossfade_active(self) -> bool:
        """Return True while an art-layer crossfade is still in progress."""
        with self._state_lock:
            return self._transient.crossfade_active()

    def _toast_visible(self) -> bool:
        """Return True while the preset toast is within its display window."""
        with self._state_lock:
            return self._transient.toast_visible()

    def _screensaver_active(self) -> bool:
        """Return True when the idle clock screensaver should be shown.

        Active when the panel is on, nothing is playing, and there has been no
        playback activity for ``theme.idle_timeout`` — but never while the volume OSD
        is up, so adjusting volume wakes the now-playing view.
        """
        with self._state_lock:
            if not self.metadata["state"] and not self._transient.osd_visible():
                return self._transient.idle_elapsed(self.theme.idle_timeout)
            return False

    def _render_screensaver(self, scene: Optional[Scene] = None, at: float = 0.0) -> Image.Image:
        """Render the idle screensaver: big clock, date and last-source line."""
        arr = compositor.vertical_gradient(
            self.width, self.height, self.theme.idle_bg_top, self.theme.idle_bg_bottom
        )
        frame = Image.fromarray(arr, "RGB")
        draw = ImageDraw.Draw(frame)

        now = datetime.now() if scene is None else scene.wall_clock.at(at)
        clock = now.strftime("%H:%M")
        date = now.strftime("%a %d %b")
        if scene is None:
            with self._state_lock:
                source = textformat.source_label(self.metadata["source"], self.metadata["art_mode"])
        else:
            source = scene.source_label

        cw, chh, ctop = self._measure(clock, self.font_clock)
        dw, dh, dtop = self._measure(date, self.font_date)
        sw, sh, stop = self._measure(source, self.font_small)
        block_h = chh + 8 + dh + 10 + sh
        y = (self.height - block_h) // 2

        draw.text(
            ((self.width - cw) // 2, y - ctop),
            clock,
            font=self.font_clock,
            fill=self.theme.text_color,
        )
        y += chh + 8
        draw.text(
            ((self.width - dw) // 2, y - dtop),
            date,
            font=self.font_date,
            fill=self.theme.subtext_color,
        )
        y += dh + 10
        draw.text(
            ((self.width - sw) // 2, y - stop),
            source,
            font=self.font_small,
            fill=self.theme.subtext_color,
        )
        return frame

    def _draw_toast(self, draw: ImageDraw.ImageDraw, text: Optional[str] = None) -> None:
        """Draw the centred preset toast pill over the current frame (4.5)."""
        if text is None:
            with self._state_lock:
                text = self._transient.toast_text
        if not text:
            return
        tw, th, ttop = self._measure(text, self.font_artist)
        safe = self.layout.safe
        pad_x, pad_y = 16, 10
        cx = self.width // 2
        cy = self.logo_box.cy if self.logo_box.h > 0 else self.height // 2
        # Cap the pill to the safe-area width on the rectangular panel, or to the
        # inscribed circle's chord at the toast's row on the round panel, so the
        # pill never crosses the circular edge.
        max_w = self._chord_at(cy) if self.shape == "round" else safe.w
        pill_w = min(max_w, tw + 2 * pad_x)
        pill_h = th + 2 * pad_y
        x0 = cx - pill_w // 2
        y0 = cy - pill_h // 2
        x1 = x0 + pill_w
        y1 = y0 + pill_h

        # Blend a dark rounded pill over the art so the label stays legible.
        region = np.asarray(draw._image.crop((x0, y0, x1, y1)).convert("RGB"))
        scrimmed = compositor.apply_scrim(
            region, 0, region.shape[0], self.theme.toast_bg_color, self.theme.toast_opacity
        )
        draw._image.paste(Image.fromarray(scrimmed, "RGB"), (x0, y0))
        draw.rounded_rectangle(
            (x0, y0, x1 - 1, y1 - 1), radius=pill_h // 2, outline=(90, 90, 96), width=1
        )
        draw.text(
            (cx - tw // 2, cy - th // 2 - ttop),
            text,
            font=self.font_artist,
            fill=self.theme.toast_text_color,
        )

    def _render_splash(self) -> Image.Image:
        """Render the branded splash shown before the first metadata (4.6).

        This paints the **same** branded PiSonic-logo frame the early boot splash
        (``lib/display/boot_splash.py``) already drew at power-on, so re-initing
        the panel here (which clears its GRAM) hands the display back to a frame
        that looks identical to what was on screen — no separate "RADIO
        starting…" screen and no visible break. The boot splash and this in-app
        splash therefore stay pixel-compatible by construction.

        Delegating to ``boot_splash.render_splash_frame`` keeps a single source
        of truth for the splash look; that renderer needs only numpy + Pillow
        (its hardware imports are deferred into ``boot_splash.main``), so it is
        safe to import here. It also degrades gracefully to a legible
        version/setup line if the logo asset is ever missing.
        """
        from display import boot_splash  # noqa: PLC0415

        subtitle = (
            "SETUP REQUIRED" if os.path.isfile(_PROVISION_STATUS_FILE) else boot_splash._SUBTITLE
        )
        return boot_splash.render_splash_frame(self.width, self.height, self.theme, subtitle)

    def _push_frame(self, frame: Image.Image, force: bool = False) -> bool:
        """Pack ``frame`` to RGB565 and push it to the panel in one write.

        Suppresses the SPI transmit when the packed bytes are identical to the
        last frame pushed (unless ``force`` is set for the self-healing
        refresh), so a recompose that changes nothing costs no bus traffic.

        Args:
            frame: The composed 240x280 RGB image.
            force: Push even if identical to the last frame (self-heal / init).

        Returns:
            bool: ``True`` if the frame was transmitted to the panel.
        """
        if self.theme.rotate_180:
            frame = frame.rotate(180)
        pix = compositor.pack_rgb565(np.asarray(frame))
        if not force and pix == self._last_frame_sig:
            return False
        self.disp.ShowFullFrame(pix)
        self._last_frame_sig = pix
        return True

    def _any_scrolling(self) -> bool:
        """Return True if either text row is currently overflow-scrolling."""
        with self._state_lock:
            return any(row.motion.overflow > 0 for row in self._row_cache.values())

    def update_text(self) -> None:
        """One SPI writer, event wakeups and absolute animation/deadline waits.

        Clear wake under the state lock before sampling. A producer that arrives
        during composition sets it again, so no metadata or shutdown wake is lost.
        Missed animation frames are skipped, never replayed to catch up.
        """
        frame_due = monotonic()
        heal_due = frame_due + _SELF_HEAL_SECONDS
        next_allowed = frame_due
        while not self._stop.is_set():
            self.progress.working()
            with self._state_lock:
                self._wake.clear()
                is_on = self.is_on
                self._dirty = False
            if self._stop.is_set():
                break
            if not is_on:
                self.snapshot_scene()
                self.progress.waiting()
                self._wake.wait()
                continue
            if monotonic() < next_allowed:
                self._wake.wait(next_allowed - monotonic())
                continue
            scene = self.snapshot_scene()
            now = monotonic()
            frame = self.render_scene(scene, self._prepared_assets, now)
            force = now >= heal_due
            self._push_frame(frame, force=force)
            next_allowed = now + _FRAME_INTERVAL
            if force:
                heal_due = now + _SELF_HEAL_SECONDS
            after = monotonic()
            deadlines = [heal_due]
            event_due = scene.next_deadline(now)
            if event_due is not None:
                deadlines.append(event_due)
            if scene.animating_at(now):
                # Advance the absolute cadence past work already spent rendering.
                missed = max(1, int((after - frame_due) / _FRAME_INTERVAL) + 1)
                frame_due += missed * _FRAME_INTERVAL
                deadlines.append(frame_due)
            else:
                frame_due = after
            self.progress.waiting()
            self._wake.wait(max(0.0, min(deadlines) - after))
