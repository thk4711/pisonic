"""Bounded presentation wire/storage primitives shared by player and web.

No Pillow, hardware, or backend imports. All paths are publisher-controlled;
HTTP supplies only a digest which must also be present in a validated manifest.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
import stat
from datetime import datetime
from pathlib import Path
from typing import Any

from . import remote_protocol as wire

ROOT = Path("/run/pisonic-remote")
FORMAT = 1
SCENE_LIMIT = 32 * 1024
SNAPSHOT_LIMIT = 40 * 1024
ASSET_LIMIT = 512 * 1024
SCENE_ASSETS_LIMIT = 448 * 1024
STORE_LIMIT = 4 * 1024 * 1024
ASSET_COUNT = 64
STORE_COUNT = 256
TEXT_WIDTH = 1024
TEXT_HEIGHT = 128
TEXT_CHARS = 256
WAIT_SECONDS = 10
WATCH_SECONDS = 0.05
STALE_SECONDS = 10
GRACE_SECONDS = 15
DIGEST = re.compile(r"[0-9a-f]{64}\Z")
GEOMETRIES = {(240, 280, "rect"), (240, 240, "round")}
LIMITS = {
    "scene_bytes": SCENE_LIMIT,
    "asset_bytes": ASSET_LIMIT,
    "scene_asset_bytes": SCENE_ASSETS_LIMIT,
    "scene_assets": ASSET_COUNT,
    "text_width": TEXT_WIDTH,
    "text_height": TEXT_HEIGHT,
    "text_chars": TEXT_CHARS,
    "wait_ms": WAIT_SECONDS * 1000,
    "waiters": 4,
    "downloads": 2,
}


def encode(value: Any, limit: int = SCENE_LIMIT) -> bytes:
    raw = json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()
    if len(raw) > limit:
        raise ValueError("presentation size limit")
    return raw


def dimensions(fmt: str, width: int, height: int) -> int:
    if fmt not in ("rgb565be", "a8"):
        raise ValueError("unsupported asset format")
    maximum = 280 if fmt == "rgb565be" else TEXT_WIDTH
    max_height = 280 if fmt == "rgb565be" else TEXT_HEIGHT
    if type(width) is not int or type(height) is not int:
        raise ValueError("invalid dimensions")
    if not 1 <= width <= maximum or not 1 <= height <= max_height:
        raise ValueError("invalid dimensions")
    stride = width * (2 if fmt == "rgb565be" else 1)
    if height > ASSET_LIMIT // stride:
        raise ValueError("asset size limit")
    return stride


def asset_id(fmt: str, width: int, height: int, payload: bytes) -> str:
    header = encode([FORMAT, fmt, width, height]) + b"\n"
    return hashlib.sha256(header + payload).hexdigest()


def descriptor(fmt: str, width: int, height: int, payload: bytes) -> dict:
    stride = dimensions(fmt, width, height)
    if len(payload) != stride * height:
        raise ValueError("asset length mismatch")
    return {
        "id": asset_id(fmt, width, height, payload),
        "version": FORMAT,
        "format": fmt,
        "width": width,
        "height": height,
        "stride": stride,
        "length": len(payload),
        "sha256": hashlib.sha256(payload).hexdigest(),
    }


def validate_descriptor(value: Any) -> None:
    wire.fields(value, {"id", "version", "format", "width", "height", "stride", "length", "sha256"})
    if type(value["version"]) is not int or value["version"] != FORMAT:
        raise ValueError("unsupported asset version")
    for key in ("id", "sha256"):
        if not isinstance(value[key], str) or not DIGEST.fullmatch(value[key]):
            raise ValueError("invalid asset hash")
    stride = dimensions(value["format"], value["width"], value["height"])
    for key, expected in (("stride", stride), ("length", stride * value["height"])):
        if type(value[key]) is not int or value[key] != expected:
            raise ValueError("invalid asset length")


def read_regular(path: Path, limit: int) -> bytes:
    """No symlink following or blocking on a FIFO; bound before and during read."""
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_size > limit:
            raise ValueError("invalid publication file")
        raw = stream.read(limit + 1)
    if len(raw) > limit:
        raise ValueError("publication size limit")
    return raw


def read_asset(root: Path, desc: dict) -> bytes:
    validate_descriptor(desc)
    raw = read_regular(root / desc["id"], desc["length"])
    if descriptor(desc["format"], desc["width"], desc["height"], raw) != desc:
        raise ValueError("asset checksum mismatch")
    return raw


def _number(value: Any, low: float = 0, high: float = 2**53 - 1) -> None:
    if type(value) not in (int, float) or not low <= value <= high or not math.isfinite(value):
        raise ValueError("invalid presentation number")


def _text(value: Any, limit: int = TEXT_CHARS) -> None:
    if not isinstance(value, str) or len(value) > limit or any(not c.isprintable() for c in value):
        raise ValueError("invalid presentation text")


def _vector(value: Any, size: int, low: int, high: int) -> None:
    if not isinstance(value, (list, tuple)) or len(value) != size:
        raise ValueError("invalid presentation vector")
    for component in value:
        wire.integer(component, low, high)


def _layers(item: Any, assets: dict) -> None:
    if (
        not isinstance(item, dict)
        or not isinstance(item.get("layers"), list)
        or not 1 <= len(item["layers"]) <= 3
    ):
        raise ValueError("invalid layers")
    for layer in item["layers"]:
        wire.fields(layer, {"asset", "color", "opacity", "offset"})
        _text(layer["asset"], 64)
        if layer["asset"] not in assets or assets[layer["asset"]]["format"] != "a8":
            raise ValueError("missing text asset")
        _vector(layer["color"], 3, 0, 255)
        wire.integer(layer["opacity"], 0, 255)
        _vector(layer["offset"], 2, -TEXT_WIDTH, TEXT_WIDTH)


def _text_item(item: Any, assets: dict, row: bool = False) -> None:
    required = {"text", "truncated", "bounds", "advance", "layers"}
    if row:
        required |= {"role", "viewport", "motion", "edge_fade_px", "circular_clip"}
    wire.fields(item, required)
    _text(item["text"])
    if type(item["truncated"]) is not bool:
        raise ValueError("invalid truncation")
    _vector(item["bounds"], 4, -TEXT_WIDTH, TEXT_WIDTH)
    _number(item["advance"], 0, TEXT_WIDTH)
    _layers(item, assets)
    if row:
        if item["role"] not in ("title", "name") or type(item["circular_clip"]) is not bool:
            raise ValueError("invalid row")
        _vector(item["viewport"], 4, 0, 280)
        wire.integer(item["edge_fade_px"], 0, 280)
        motion = item["motion"]
        wire.fields(
            motion,
            {
                "started_at",
                "pixels_per_second",
                "overflow",
                "phase",
                "dwell",
                "paused_seconds",
                "pause_at",
                "resume_at",
                "direction",
            },
        )
        for key in motion.keys() - {"direction"}:
            _number(motion[key])
        if motion["direction"] not in ("left", "right") or motion["resume_at"] < motion["pause_at"]:
            raise ValueError("invalid motion")
        wire.integer(motion["overflow"], 0, TEXT_WIDTH)
        _number(motion["pixels_per_second"], 0, 100)


def validate_scene(scene: Any) -> None:
    wire.fields(
        scene,
        {
            "format",
            "server_instance",
            "revision",
            "cursor",
            "control_revision",
            "layout_revision",
            "theme_revision",
            "panel",
            "layout",
            "theme",
            "logo_box",
            "background",
            "rows",
            "labels",
            "digits",
            "source",
            "source_label",
            "playing",
            "power",
            "rotation",
            "screen_mode",
            "idle_at",
            "overlays",
            "wall_clock",
            "assets",
        },
    )
    if type(scene["format"]) is not int or scene["format"] != FORMAT:
        raise ValueError("unsupported scene format")
    wire.identifier(scene["server_instance"])
    for key in ("revision", "cursor", "control_revision"):
        wire.integer(scene[key], 0)
    for key in ("layout_revision", "theme_revision"):
        wire.identifier(scene[key])
    for key in ("playing", "power"):
        if type(scene[key]) is not bool:
            raise ValueError("invalid scene state")
    if scene["source"] not in ("", "mpd", "airplay", "spotify", "bluetooth", "usb"):
        raise ValueError("invalid scene source")
    _text(scene["source_label"], 80)
    if scene["screen_mode"] not in ("off", "idle", "now_playing"):
        raise ValueError("invalid screen mode")
    if type(scene["rotation"]) is not int or scene["rotation"] not in (0, 180):
        raise ValueError("invalid rotation")
    _number(scene["idle_at"])
    panel = scene["panel"]
    wire.fields(panel, {"width", "height", "shape"})
    wire.integer(panel["width"], 1, 280)
    wire.integer(panel["height"], 1, 280)
    _text(panel["shape"], 8)
    if (panel["width"], panel["height"], panel["shape"]) not in GEOMETRIES:
        raise ValueError("unsupported geometry")
    assets = scene["assets"]
    if not isinstance(assets, dict) or not 1 <= len(assets) <= ASSET_COUNT:
        raise ValueError("asset count limit")
    for key, desc in assets.items():
        validate_descriptor(desc)
        if key != desc["id"]:
            raise ValueError("asset identity mismatch")
    if sum(desc["length"] for desc in assets.values()) > SCENE_ASSETS_LIMIT:
        raise ValueError("scene asset budget")
    _vector(scene["logo_box"], 4, 0, 280)
    layout = scene["layout"]
    wire.fields(
        layout,
        {
            "frame",
            "safe",
            "top_band",
            "bottom_band",
            "top_inner",
            "bottom_inner",
            "shape",
            "center",
            "radius",
        },
    )
    for key in ("frame", "safe", "top_band", "bottom_band", "top_inner", "bottom_inner"):
        _vector(layout[key], 4, 0, 280)
    if layout["shape"] != panel["shape"] or list(layout["frame"]) != [
        0,
        0,
        panel["width"],
        panel["height"],
    ]:
        raise ValueError("mixed layout geometry")
    if layout["center"] is not None:
        _vector(layout["center"], 4, 0, 280)
    if layout["radius"] is not None:
        wire.integer(layout["radius"], 1, 140)
    # Theme fields are a versioned, flat set of bounded numeric values/colors.
    theme = scene["theme"]
    if not isinstance(theme, dict) or len(theme) > 64:
        raise ValueError("invalid theme")
    for key, value in theme.items():
        _text(key, 40)
        if isinstance(value, (list, tuple)):
            _vector(value, 3, 0, 255)
        elif type(value) is not bool:
            _number(value, 0, 86400)
    overlays = scene["overlays"]
    wire.fields(
        overlays,
        {
            "volume",
            "volume_started_at",
            "volume_until",
            "toast",
            "toast_started_at",
            "toast_until",
            "fade_from",
            "fade_started_at",
            "fade_until",
        },
    )
    wire.integer(overlays["volume"], 0, 100)
    _text(overlays["toast"])
    for key in (
        "volume_started_at",
        "volume_until",
        "toast_started_at",
        "toast_until",
        "fade_started_at",
        "fade_until",
    ):
        _number(overlays[key])
    clock = scene["wall_clock"]
    wire.fields(clock, {"sampled_at", "local_iso", "timezone", "utc_offset_seconds"})
    _number(clock["sampled_at"])
    _text(clock["local_iso"], 80)
    _text(clock["timezone"], 80)
    wire.integer(clock["utc_offset_seconds"], -86400, 86400)
    if datetime.fromisoformat(clock["local_iso"]).utcoffset() is None:
        raise ValueError("missing wall timezone")
    fade = scene["overlays"]["fade_from"]
    for identifier in (scene["background"], fade):
        _text(identifier, 64)
        if identifier or identifier == scene["background"]:
            if identifier not in assets:
                raise ValueError("missing background")
            desc = assets[identifier]
            if (desc["format"], desc["width"], desc["height"]) != (
                "rgb565be",
                panel["width"],
                panel["height"],
            ):
                raise ValueError("invalid background format")
    if not isinstance(scene["rows"], list) or len(scene["rows"]) != 2:
        raise ValueError("invalid rows")
    for item in scene["rows"]:
        _text_item(item, assets, row=True)
    wire.fields(scene["labels"], {"source", "idle_source", "toast", "date", "volume_tag"})
    for item in scene["labels"].values():
        _text_item(item, assets)
    wire.fields(scene["digits"], {"small", "title", "status", "idle"})
    for item in scene["digits"].values():
        wire.fields(item, {"layers", "cell", "glyphs"})
        _layers(item, assets)
        _vector(item["cell"], 2, 1, TEXT_HEIGHT)
        wire.fields(item["glyphs"], set("0123456789:%"))
        for glyph in item["glyphs"].values():
            wire.fields(glyph, {"index", "bounds", "advance"})
            wire.integer(glyph["index"], 0, 11)
            _vector(glyph["bounds"], 4, -TEXT_HEIGHT, TEXT_HEIGHT)
            _number(glyph["advance"], 0, TEXT_HEIGHT)
    encode(scene)


def validate_snapshot(value: Any) -> None:
    wire.fields(
        value,
        {"version", "enabled", "server_instance", "state", "scene", "heartbeat", "published_at"},
    )
    if (
        type(value["enabled"]) is not bool
        or type(value["version"]) is not int
        or value["version"] != FORMAT
    ):
        raise ValueError("invalid snapshot")
    wire.validate_state(value["state"])
    if value["server_instance"] != value["state"]["server_instance"]:
        raise ValueError("mixed instance")
    for key in ("heartbeat", "published_at"):
        if type(value[key]) not in (int, float) or not 0 <= value[key] < 2**53:
            raise ValueError("invalid publication time")
    if value["scene"] is not None:
        validate_scene(value["scene"])
        if value["scene"]["server_instance"] != value["server_instance"]:
            raise ValueError("mixed scene instance")
    encode(value, SNAPSHOT_LIMIT)
