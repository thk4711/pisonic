"""Worker-owned Pillow rasterization of the shared scene; never runs in HTTP.

The small byte-bounded LRU avoids re-encoding artwork or rasterizing unchanged
text. It owns its fonts, not the local renderer's mutable Pillow objects.
"""

from __future__ import annotations

from collections import OrderedDict
from dataclasses import asdict
from pathlib import Path
from typing import Any

import numpy as np
from display.compositor import pack_rgb565
from display.scene import Scene
from PIL import Image, ImageDraw, ImageFont

from radio_web import scene_protocol as protocol

FONTS = Path(__file__).parent / "fonts"


class AssetEncoder:
    def __init__(self) -> None:
        self.cache: OrderedDict[tuple, tuple[dict, bytes]] = OrderedDict()
        self.cache_bytes = 0
        self.fonts: OrderedDict[tuple, Any] = OrderedDict()

    def _font(self, name: str, size: int) -> Any:
        if name not in {"Roboto-Condensed-Bold.ttf", "Roboto-Condensed-Regular.ttf"}:
            raise ValueError("unsupported font")
        if type(size) is not int or not 1 <= size <= 96:
            raise ValueError("font size limit")
        key = (name, size)
        if key not in self.fonts:
            self.fonts[key] = ImageFont.truetype(str(FONTS / name), size)
        self.fonts.move_to_end(key)
        while len(self.fonts) > 8:
            self.fonts.popitem(last=False)
        return self.fonts[key]

    def _cached(self, key: tuple, build: Any) -> tuple[dict, bytes]:
        if key in self.cache:
            self.cache.move_to_end(key)
            return self.cache[key]
        value = build()
        self.cache[key] = value
        self.cache_bytes += len(value[1])
        while (
            self.cache_bytes > protocol.SCENE_ASSETS_LIMIT or len(self.cache) > protocol.ASSET_COUNT
        ):
            _, discarded = self.cache.popitem(last=False)
            self.cache_bytes -= len(discarded[1])
        return value

    def encode(self, scene: Scene, backgrounds: dict[str, bytes]) -> tuple[dict, dict[str, bytes]]:
        width, height, shape = scene.layout.frame.w, scene.layout.frame.h, scene.layout.shape
        if (width, height, shape) not in protocol.GEOMETRIES:
            raise ValueError("unsupported panel")
        assets: dict[str, dict] = {}
        payloads: dict[str, bytes] = {}

        def add(value: tuple[dict, bytes]) -> str:
            desc, raw = value
            assets[desc["id"]] = desc
            payloads[desc["id"]] = raw
            if sum(len(data) for data in payloads.values()) > protocol.SCENE_ASSETS_LIMIT:
                raise ValueError("scene asset budget")
            return desc["id"]

        def background(identifier: str) -> str:
            def build() -> tuple[dict, bytes]:
                raw = backgrounds[identifier]
                if len(raw) != width * height * 3:
                    raise ValueError("invalid RGB background")
                arr = np.frombuffer(raw, dtype=np.uint8).reshape((height, width, 3))
                packed = pack_rgb565(arr)
                return protocol.descriptor("rgb565be", width, height, packed), packed

            return add(self._cached(("background", identifier, width, height), build))

        def text(value: str, name: str, size: int, color: tuple, shadow: int = -1) -> dict:
            font = self._font(name, size)
            # Bound before Pillow measures/rasterizes. Truncation is deterministic
            # and advertised; it never creates an unlimited offscreen strip.
            safe = "".join(c for c in value[: protocol.TEXT_CHARS] if c.isprintable())
            truncated = safe != value
            while safe and font.getbbox(safe)[2] - font.getbbox(safe)[0] + 4 > protocol.TEXT_WIDTH:
                safe = safe[:-1]
                truncated = True
            left, top, right, bottom = font.getbbox(safe or " ")
            w, h = max(1, right - left + 4), max(1, bottom - top + 4)
            protocol.dimensions("a8", w, h)

            def mask(outline: bool) -> tuple[dict, bytes]:
                image = Image.new("L", (w, h))
                draw = ImageDraw.Draw(image)
                offsets = (
                    [(-1, -1), (0, -1), (1, -1), (-1, 0), (1, 0), (-1, 1), (0, 1), (1, 1)]
                    if outline
                    else [(0, 0)]
                )
                for dx, dy in offsets:
                    draw.text((2 - left + dx, 2 - top + dy), safe, font=font, fill=255)
                raw = image.tobytes()
                return protocol.descriptor("a8", w, h, raw), raw

            key = ("text", safe, name, size)
            asset = add(self._cached(key, lambda: mask(False)))
            layers = []

            def layer(identifier: str, rgb: tuple, opacity: int, dx: int = 0, dy: int = 0) -> dict:
                return {
                    "asset": identifier,
                    "color": list(rgb),
                    "opacity": opacity,
                    "offset": [left - 2 + dx, top - 2 + dy],
                }

            if shadow >= 0:
                layers.append(layer(asset, scene.theme.shadow_color, 255, 1, 1))
            if shadow > 0:
                outline = add(self._cached((*key, "outline"), lambda: mask(True)))
                layers.append(layer(outline, scene.theme.shadow_color, shadow))
            layers.append(layer(asset, color, 255))
            return {
                "text": safe,
                "truncated": truncated,
                "bounds": [left, top, right, bottom],
                "advance": float(font.getlength(safe)),
                "layers": layers,
            }

        bold, regular = "Roboto-Condensed-Bold.ttf", "Roboto-Condensed-Regular.ttf"
        theme = scene.theme
        rows = []
        for row in scene.rows:
            item = text(row.text, row.font_name, row.font_size, row.color, row.shadow_alpha)
            motion = asdict(row.motion)
            motion["overflow"] = max(0, item["bounds"][2] - item["bounds"][0] - row.viewport.w)
            item.update(
                role=row.role,
                viewport=list(row.viewport),
                motion=motion,
                edge_fade_px=theme.edge_fade_px,
                circular_clip=shape == "round",
            )
            rows.append(item)
        labels = {
            "source": text(
                scene.source_label,
                bold,
                theme.clock_size if shape == "round" else theme.small_size,
                theme.text_color if shape == "round" else (20, 20, 20),
                scene.top_shadow_alpha if shape == "round" else -1,
            ),
            "idle_source": text(scene.source_label, bold, theme.small_size, theme.subtext_color),
            "toast": text(scene.overlays.toast, regular, theme.artist_size, theme.toast_text_color),
            "date": text(
                scene.wall_clock.at(scene.wall_clock.sampled_at).strftime("%a %d %b"),
                regular,
                theme.date_size,
                theme.subtext_color,
            ),
            "volume_tag": text("VOL", bold, theme.small_size, theme.text_color),
        }
        digits = {}
        # Fixed-cell atlases retain each glyph's bearing/advance. No font engine
        # is needed on the receiver; only HH:MM and integer percentages are built.
        for role, size in (
            ("small", theme.small_size),
            ("title", theme.title_size),
            ("status", theme.clock_size),
            ("idle", theme.clock_large_size),
        ):
            font = self._font(bold, size)
            chars = "0123456789:%"
            cell_w = max(font.getbbox(c)[2] - font.getbbox(c)[0] for c in chars) + 4
            cell_h = max(font.getbbox(c)[3] for c in chars) + 4
            protocol.dimensions("a8", cell_w * len(chars), cell_h)

            def atlas(font=font, cell_w=cell_w, cell_h=cell_h, chars=chars) -> tuple[dict, bytes]:
                image = Image.new("L", (cell_w * len(chars), cell_h))
                draw = ImageDraw.Draw(image)
                for i, char in enumerate(chars):
                    draw.text((i * cell_w + 2, 2), char, font=font, fill=255)
                raw = image.tobytes()
                return protocol.descriptor("a8", image.width, image.height, raw), raw

            identifier = add(self._cached(("digits", size), atlas))
            digits[role] = {
                "layers": [
                    {
                        "asset": identifier,
                        "color": list(theme.text_color),
                        "opacity": 255,
                        "offset": [0, 0],
                    }
                ],
                "cell": [cell_w, cell_h],
                "glyphs": {
                    c: {
                        "index": i,
                        "bounds": list(font.getbbox(c)),
                        "advance": float(font.getlength(c)),
                    }
                    for i, c in enumerate(chars)
                },
            }
        overlays = asdict(scene.overlays)
        overlays["fade_from"] = (
            background(scene.overlays.fade_from)
            if scene.overlays.fade_from and scene.overlays.fade_until > scene.wall_clock.sampled_at
            else ""
        )
        manifest = {
            "format": protocol.FORMAT,
            "server_instance": scene.server_instance,
            "revision": scene.revision,
            "cursor": scene.cursor,
            "control_revision": scene.control_revision,
            "layout_revision": scene.layout_revision,
            "theme_revision": scene.theme_revision,
            "panel": {"width": width, "height": height, "shape": shape},
            "layout": dict(scene.layout._asdict()),
            "theme": dict(theme._asdict()),
            "logo_box": list(scene.logo_box),
            "background": background(scene.background),
            "rows": rows,
            "labels": labels,
            "digits": digits,
            "source": scene.source
            if scene.source in {"mpd", "airplay", "spotify", "bluetooth", "usb"}
            else "",
            "source_label": scene.source_label[:80],
            "playing": scene.playing,
            "power": scene.power,
            "rotation": scene.rotation,
            "screen_mode": scene.screen_mode,
            "idle_at": scene.idle_at,
            "overlays": overlays,
            "wall_clock": asdict(scene.wall_clock),
            "assets": assets,
        }
        # Do not accidentally expose an unbounded original toast alongside its
        # bounded rasterized version.
        overlays["toast"] = labels["toast"]["text"]
        protocol.validate_scene(manifest)
        return manifest, payloads
