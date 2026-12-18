"""Deterministic, hardware-free binary fixtures and both-panel scene export."""

from dataclasses import replace
from datetime import datetime, timezone

import numpy as np
import pytest
from display.layout import Rect, compute_layout
from display.motion import Motion
from display.remote_assets import AssetEncoder
from display.scene import Overlays, Row, Scene, WallClock
from display.theme import Theme
from PIL import Image, ImageDraw

from radio_web import scene_protocol as protocol


def recording(shape="rect", *, text="Station title", revision=1, now=100.0):
    height = 240 if shape == "round" else 280
    layout = compute_layout(240, height, shape=shape)
    theme = Theme()
    rows = tuple(
        Row(
            role,
            text,
            role + "-identity",
            Rect(20, height - 70 + index * 32, 200, 32),
            180,
            size,
            5,
            name,
            size,
            (255, 255, 255),
            120 if shape == "round" else 0,
            Motion(now, 16, 0),
        )
        for index, (role, name, size) in enumerate(
            [
                ("title", "Roboto-Condensed-Bold.ttf", 30),
                ("name", "Roboto-Condensed-Regular.ttf", 22),
            ]
        )
    )
    scene = Scene(
        "player-test",
        1,
        revision,
        revision,
        "layout-test",
        "theme-test",
        layout,
        theme,
        Rect(50, 60, 140, 120),
        "art",
        rows,
        "mpd",
        "Radio",
        True,
        True,
        0,
        "now_playing",
        now + 30,
        Overlays(25, now, now + 1.5, "Preset", now, now + 1.6),
        WallClock(now, datetime(2026, 10, 21, 12, 30, tzinfo=timezone.utc).isoformat(), "UTC", 0),
        120 if shape == "round" else 0,
    )
    return scene, {"art": bytes((240, 160, 80)) * (240 * height)}


@pytest.mark.parametrize("shape", ["rect", "round"])
def test_export_both_panels_has_bounded_complete_assets_and_reuses_content(shape):
    encoder = AssetEncoder()
    scene, backgrounds = recording(shape)
    manifest, payloads = encoder.encode(scene, backgrounds)
    protocol.validate_scene(manifest)
    assert len(protocol.encode(manifest)) <= protocol.SCENE_LIMIT
    assert sum(map(len, payloads.values())) <= protocol.SCENE_ASSETS_LIMIT
    for identifier, raw in payloads.items():
        desc = manifest["assets"][identifier]
        assert protocol.descriptor(desc["format"], desc["width"], desc["height"], raw) == desc
    cached = list(encoder.cache.values())
    again, repeated = encoder.encode(replace(scene, control_revision=20), backgrounds)
    assert again["assets"] == manifest["assets"]
    assert repeated == payloads
    assert all(any(value is old for old in cached) for value in encoder.cache.values())
    assert again["overlays"] == manifest["overlays"]
    assert manifest["rows"][0]["circular_clip"] is (shape == "round")
    assert len(manifest["rows"][0]["layers"]) == (3 if shape == "round" else 2)


def test_rgb565_bytes_are_big_endian_and_background_excludes_overlays():
    scene, backgrounds = recording()
    colors = bytes((255, 0, 0, 0, 255, 0, 0, 0, 255))
    backgrounds["art"] = colors * (240 * 280 // 3)
    manifest, assets = AssetEncoder().encode(scene, backgrounds)
    assert assets[manifest["background"]] == b"\xf8\x00\x07\xe0\x00\x1f" * (240 * 280 // 3)
    changed, new_assets = AssetEncoder().encode(replace(scene, overlays=Overlays()), backgrounds)
    assert new_assets[changed["background"]] == assets[manifest["background"]]


def test_text_coverage_preserves_pillow_bearings_and_has_no_edge_fade_baked_in():
    scene, backgrounds = recording(text="A long metadata row " * 10)
    encoder = AssetEncoder()
    manifest, assets = encoder.encode(scene, backgrounds)
    row = manifest["rows"][0]
    desc = manifest["assets"][row["layers"][-1]["asset"]]
    left, top, _, _ = row["bounds"]
    expected = Image.new("L", (desc["width"], desc["height"]))
    ImageDraw.Draw(expected).text(
        (2 - left, 2 - top), row["text"], font=encoder._font(scene.rows[0].font_name, 30), fill=255
    )
    assert assets[desc["id"]] == expected.tobytes()
    assert row["layers"][-1]["offset"] == [left - 2, top - 2]
    assert row["edge_fade_px"] == scene.theme.edge_fade_px
    assert row["motion"]["overflow"] > 0
    assert max(assets[desc["id"]]) == 255


@pytest.mark.parametrize("text", ["", "é café 日本語", "X" * 100000, "x\n\t\x00y"])
def test_empty_unicode_and_pathological_text_is_bounded(text):
    scene, backgrounds = recording(text=text)
    manifest, _ = AssetEncoder().encode(scene, backgrounds)
    for row in manifest["rows"]:
        assert len(row["text"]) <= protocol.TEXT_CHARS
        assert all(c.isprintable() for c in row["text"])
        if len(text) > protocol.TEXT_CHARS:
            assert row["truncated"]
    assert all(d["width"] <= protocol.TEXT_WIDTH for d in manifest["assets"].values())


def test_asset_identity_covers_format_dimensions_and_bytes():
    raw = b"\x00" * 8
    identifiers = {
        protocol.descriptor("a8", 4, 2, raw)["id"],
        protocol.descriptor("a8", 2, 4, raw)["id"],
        protocol.descriptor("rgb565be", 2, 2, raw)["id"],
        protocol.descriptor("a8", 4, 2, b"\x01" * 8)["id"],
    }
    assert len(identifiers) == 4


@pytest.mark.parametrize(
    "fmt,w,h",
    [
        ("jpeg", 1, 1),
        ("a8", True, 2),
        ("a8", 0, 2),
        ("a8", 2**63, 2**63),
        ("a8", 1, 129),
        ("rgb565be", 281, 1),
    ],
)
def test_invalid_dimensions_rejected_before_allocation(fmt, w, h):
    with pytest.raises(ValueError):
        protocol.dimensions(fmt, w, h)


def test_unsupported_geometry_and_bad_background_rejected():
    scene, backgrounds = recording()
    with pytest.raises(ValueError):
        AssetEncoder().encode(
            replace(scene, layout=scene.layout._replace(frame=Rect(0, 0, 300, 300))), backgrounds
        )
    with pytest.raises(ValueError):
        AssetEncoder().encode(scene, {"art": b"bad"})


def test_binary_file_validation_rejects_symlinks_oversize_checksum_and_bad_descriptors(tmp_path):
    desc = protocol.descriptor("a8", 2, 2, b"abcd")
    path = tmp_path / desc["id"]
    path.write_bytes(b"abcd")
    assert protocol.read_asset(tmp_path, desc) == b"abcd"
    path.write_bytes(b"abce")
    with pytest.raises(ValueError):
        protocol.read_asset(tmp_path, desc)
    path.write_bytes(b"abcde")
    with pytest.raises(ValueError):
        protocol.read_asset(tmp_path, desc)
    path.unlink()
    path.symlink_to(tmp_path / "target")
    (tmp_path / "target").write_bytes(b"abcd")
    with pytest.raises(OSError):
        protocol.read_asset(tmp_path, desc)
    for changes in ({"id": "../target"}, {"stride": True}, {"version": True}, {"length": 2**63}):
        with pytest.raises(ValueError):
            protocol.validate_descriptor(desc | changes)


def test_masks_colors_use_existing_round_to_nearest_blend_contract():
    from display.compositor import alpha_blend

    base = np.array([[[20, 100, 200]]], dtype=np.uint8)
    foreground = np.array([[[255, 0, 75]]], dtype=np.uint8)
    for alpha in range(256):
        result = alpha_blend(base, foreground, np.array([[alpha]], dtype=np.uint8))
        expected = [
            (int(b) * (255 - alpha) + int(f) * alpha + 127) // 255
            for b, f in zip(base[0, 0], foreground[0, 0], strict=True)
        ]
        assert result[0, 0].tolist() == expected


@pytest.mark.parametrize(
    "key,value",
    [
        ("format", True),
        ("rotation", 90),
        ("power", 1),
        ("rows", []),
        ("labels", []),
        ("digits", {}),
        ("background", "0" * 64),
        ("wall_clock", {}),
        ("overlays", {}),
        ("theme", {"secret": "not numeric"}),
        ("idle_at", float("nan")),
    ],
)
def test_malformed_manifests_fail_closed(key, value):
    manifest, _ = AssetEncoder().encode(*recording())
    with pytest.raises(ValueError):
        protocol.validate_scene(manifest | {key: value})


def test_crossfade_and_adaptive_shadow_references_are_complete():
    scene, backgrounds = recording("round")
    backgrounds["previous"] = bytes((0, 0, 0)) * (240 * 240)
    scene = replace(
        scene,
        overlays=replace(
            scene.overlays, fade_from="previous", fade_started_at=100, fade_until=100.15
        ),
    )
    manifest, assets = AssetEncoder().encode(scene, backgrounds)
    assert manifest["overlays"]["fade_from"] in assets
    assert manifest["overlays"]["fade_from"] != manifest["background"]
    assert manifest["rows"][0]["layers"][1]["opacity"] == 120


def test_rasterization_happens_once_per_content_style(monkeypatch):
    encoder = AssetEncoder()
    scene, backgrounds = recording()
    encoder.encode(scene, backgrounds)
    monkeypatch.setattr(
        ImageDraw.ImageDraw, "text", lambda *args, **kwargs: pytest.fail("rasterized twice")
    )
    encoder.encode(replace(scene, control_revision=20), backgrounds)


def test_expired_crossfade_does_not_require_outgoing_pixels():
    scene, backgrounds = recording(now=100)
    scene = replace(
        scene,
        overlays=replace(scene.overlays, fade_from="evicted", fade_started_at=1, fade_until=2),
    )
    manifest, _ = AssetEncoder().encode(scene, backgrounds)
    assert manifest["overlays"]["fade_from"] == ""
    assert manifest["overlays"]["fade_until"] == 2


def test_huge_numeric_field_is_rejected_without_float_overflow():
    manifest, _ = AssetEncoder().encode(*recording())
    with pytest.raises(ValueError):
        protocol.validate_scene(manifest | {"idle_at": 10**400})
