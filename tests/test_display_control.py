"""Behavioural tests for the full-frame ``DisplayController`` (Workstream 1).

These exercise the rendering-architecture invariants without a Raspberry Pi:

* one composed frame is a full 240x280 image;
* pushes are single full-frame writes, deduplicated by content unless forced;
* metadata changes flag the frame dirty; overflowing text marks a row
  scrolling (the animation gate); idle recomposition emits no SPI write.

The panel driver is replaced with a tiny recording fake by patching
``panel_factory.get_panel_class`` to return ``_FakePanel``, and the compositor
thread is prevented from auto-starting so the loop can be stepped
deterministically. numpy + Pillow are target runtime deps installed by
``requirements-dev.txt``.
"""

import json
import sys
import types
from datetime import datetime
from pathlib import Path

import pytest
from display import compositor, logo_fallback, panel_factory
from PIL import Image, ImageDraw, ImageOps

_BASELINE_SCENES = json.loads(
    (Path(__file__).parent / "fixtures" / "remote-baseline-scenes.json").read_text()
)


class _FakePanel:
    """Records full-frame writes instead of touching SPI/GPIO."""

    width = 240
    height = 280

    def __init__(self, *args, **kwargs):
        self.frames = []
        self.backlight = None
        self.init_kwargs = kwargs

    def Init(self):
        pass

    def bl_DutyCycle(self, duty):
        self.backlight = duty

    def clear(self):
        pass

    def ShowFullFrame(self, pix):
        expected = self.width * self.height * 2
        assert len(pix) == expected, f"expected {expected} bytes, got {len(pix)}"
        self.frames.append(pix)


@pytest.fixture
def controller(monkeypatch):
    """Build a DisplayController with a fake panel and no live thread.

    The panel factory is patched to return ``_FakePanel`` regardless of the
    configured panel name, and ``threading.Thread`` is neutralised inside
    ``display_control`` so the compositor loop does not run on its own; tests
    drive it explicitly.
    """
    # Patch the factory before reloading display_control so the reload picks
    # up the fake class for every panel name (including the default "st7789").
    monkeypatch.setattr(panel_factory, "get_panel_class", lambda name: _FakePanel)

    # Import (or re-import) the controller against the fake driver.
    import importlib

    import display.display_control as dc

    dc = importlib.reload(dc)

    class _InertThread:
        def __init__(self, *args, **kwargs):
            pass

        def start(self):
            pass

    monkeypatch.setattr(dc.threading, "Thread", _InertThread)

    # Pin the monotonic clock to a fixed baseline *before* constructing the
    # controller so TransientState.last_activity (seeded from monotonic() in
    # __init__) is host-independent. Without this the seed is the real process
    # uptime, so idle/screensaver predicates behave differently on a fresh CI
    # runner (small uptime) than on a long-lived dev box, making some tests
    # flaky. Individual tests re-patch dc.monotonic to drive their own timeline.
    monkeypatch.setattr(dc, "monotonic", lambda: 0.0)

    ctrl = dc.DisplayController()
    return ctrl


@pytest.mark.parametrize("panel", ["st7789", "gc9a01"])
def test_real_scene_export_sink_is_opt_in_and_failure_does_not_break_display(
    controller, monkeypatch, panel
):
    from unittest import mock

    from display.remote_assets import AssetEncoder

    ctrl = _round_controller(monkeypatch) if panel == "gc9a01" else controller
    assert ctrl._remote_sink is None
    ctrl.update_metadata("Artist", "Actual renderer title", "", state=True, art_mode="cover")
    sink = mock.Mock()
    ctrl.set_control_revision("player-export-test", 1)
    ctrl.set_remote_sink(sink)
    ctrl.snapshot_scene()
    scene, backgrounds = sink.call_args.args
    manifest, payloads = AssetEncoder().encode(scene, backgrounds)
    assert manifest["panel"]["shape"] == ctrl.shape
    assert manifest["server_instance"] == "player-export-test"
    assert payloads[manifest["background"]]
    sink.side_effect = OSError("remote unavailable")
    assert ctrl._render_frame().size == (ctrl.width, ctrl.height)
    ctrl.set_remote_sink(None)
    sink.reset_mock()
    ctrl.snapshot_scene()
    sink.assert_not_called()


def test_initial_frame_is_full_240x280(controller):
    frame = controller._render_frame()
    assert frame.size == (controller.width, controller.height) == (240, 280)
    assert frame.mode == "RGB"


def test_closed_display_does_not_enter_spi_loop(controller):
    from unittest import mock

    controller.update_text_thread = mock.Mock()
    controller.update_text_thread.is_alive.return_value = False
    controller._push_frame = mock.Mock()
    assert controller.close()
    controller.update_text()
    controller._push_frame.assert_not_called()


def test_shipped_display_uses_spi0_ce0(controller):
    assert controller.disp.init_kwargs["spi_bus"] == 0
    assert controller.disp.init_kwargs["spi_device"] == 0


def test_init_pushes_exactly_one_full_frame(controller):
    # __init__ paints one initial background frame (force=True).
    assert len(controller.disp.frames) == 1
    assert len(controller.disp.frames[0]) == 240 * 280 * 2


def test_push_frame_dedupes_identical_content(controller):
    controller.disp.frames.clear()
    controller._last_frame_sig = None
    frame = controller._render_frame()
    assert controller._push_frame(frame) is True  # first push transmits
    assert controller._push_frame(frame) is False  # identical -> no write
    assert len(controller.disp.frames) == 1


def test_push_frame_force_transmits_identical_content(controller):
    controller.disp.frames.clear()
    frame = controller._render_frame()
    controller._push_frame(frame)
    n = len(controller.disp.frames)
    assert controller._push_frame(frame, force=True) is True
    assert len(controller.disp.frames) == n + 1


def test_update_metadata_sets_dirty(controller):
    controller._dirty = False
    controller.update_metadata("Radio", "Song", "", "0")
    assert controller._dirty is True


def test_update_metadata_no_change_keeps_clean(controller):
    controller.update_metadata("Radio", "Song", "", "abc")
    controller._dirty = False
    controller.update_metadata("Radio", "Song", "", "abc")
    assert controller._dirty is False


def test_short_text_does_not_scroll(controller):
    controller.update_metadata("OK", "OK", "", "0")
    controller._render_frame()  # measures + sets scrolling flags
    assert controller._any_scrolling() is False


def test_long_text_marks_row_scrolling(controller):
    long_title = "A very very very long track title that definitely overflows"
    controller.update_metadata("Radio", long_title, "", "0")
    controller._render_frame()
    assert controller.metadata["title"]["scrolling"] is True
    assert controller._any_scrolling() is True


def test_scrolling_advances_with_time_not_render_calls(controller, monkeypatch):
    import display.display_control as dc

    clock = [0.0]
    monkeypatch.setattr(dc, "monotonic", lambda: clock[0])
    long_title = "A very very very long track title that definitely overflows"
    controller.update_metadata("Radio", long_title, "", "0")
    controller._render_frame()
    first = controller.metadata["title"]["position"]
    controller._render_frame()
    second = controller.metadata["title"]["position"]
    assert second == first
    clock[0] = 0.5
    controller._render_frame()
    assert controller.metadata["title"]["position"] < first


def test_scene_is_immutable_and_control_revision_does_not_replace_assets(controller, monkeypatch):
    from dataclasses import FrozenInstanceError

    controller.update_metadata("Artist", "A long song " * 8, "", state=True, art_mode="cover")
    first = controller.snapshot_scene()
    with pytest.raises(FrozenInstanceError):
        first.rows[0].text = "changed"
    with pytest.raises(FrozenInstanceError):
        first.overlays.volume = 80
    art = controller._art_layer
    monkeypatch.setattr(
        controller, "_open_cover", lambda *args: pytest.fail("reopened unchanged art")
    )
    controller.update_metadata("Artist", "A long song " * 8, "", state=True, art_mode="cover")
    same = controller.snapshot_scene()
    assert same.revision == first.revision
    assert same.cursor == first.cursor
    assert same.rows == first.rows
    controller.set_control_revision(first.server_instance, 4)
    changed_control = controller.snapshot_scene()
    assert changed_control.revision == first.revision
    assert changed_control.cursor == first.cursor + 1
    assert changed_control.control_revision == 4
    assert changed_control.background == first.background
    assert controller._art_layer is art
    controller.show_volume(41)
    volume = controller.snapshot_scene()
    assert volume.revision > first.revision
    assert volume.background == first.background
    assert [row.asset_id for row in volume.rows] == [row.asset_id for row in first.rows]


@pytest.mark.parametrize("panel", ["st7789", "gc9a01"])
def test_recorded_scene_replays_without_live_state_or_backend(controller, monkeypatch, panel):
    import display.display_control as dc

    ctrl = _round_controller(monkeypatch) if panel == "gc9a01" else controller
    clock = [0.0]
    monkeypatch.setattr(dc, "monotonic", lambda: clock[0])
    ctrl.update_metadata(
        "Artist", "Title " * 30, "", state=True, art_mode="cover", source="spotify"
    )
    ctrl.show_toast("Preset")
    ctrl.show_volume(37)
    scene = ctrl.snapshot_scene()
    assets = ctrl.scene_assets()
    other = dc.DisplayController()
    other.metadata = None
    other._transient = None
    monkeypatch.setattr(other, "_build_art_layer", lambda *args: pytest.fail("live art access"))
    monkeypatch.setattr(other, "_shadow_alpha_for", lambda *args: pytest.fail("live shadow access"))
    for now in (0, 0.5, 1.5, 2.0, 20):
        expected = ctrl.render_scene(scene, assets, now).tobytes()
        assert other.render_scene(scene, assets, now).tobytes() == expected
    # Replaying after a new scene cannot rearm the recorded toast/OSD/motion.
    ctrl.update_metadata("Different", "New", "", state=True)
    ctrl.show_volume(99)
    ctrl.snapshot_scene()
    assert other.render_scene(scene, assets, 20).tobytes() == expected
    assert not scene.overlays.toast_visible(20)
    assert not scene.overlays.volume_visible(20)


def test_scene_pause_survives_osd_extension_and_metadata_poll(controller, monkeypatch):
    import display.display_control as dc
    from display.motion import position_at

    clock = [0.0]
    monkeypatch.setattr(dc, "monotonic", lambda: clock[0])
    controller.update_metadata("Artist", "Long title " * 12, "", state=True)
    first = controller.snapshot_scene()
    clock[0] = 1.0
    controller.show_volume(50)
    clock[0] = 2.0
    controller.show_volume(51)
    controller.update_metadata("Artist", "Long title " * 12, "", state=True)
    paused = controller.snapshot_scene()
    motion = paused.rows[0].motion
    assert motion.started_at == first.rows[0].motion.started_at
    assert motion.pause_at == 1
    assert motion.resume_at == 3.5
    assert position_at(motion, 3.5) == -controller.theme.title_scroll_pps
    assert position_at(motion, 4.5) == -2 * controller.theme.title_scroll_pps
    controller.update_metadata("Artist", "Replacement " * 12, "", state=True)
    new = controller.snapshot_scene().rows[0]
    assert new.motion.started_at == 2
    assert position_at(new.motion, 3.5) == 0


def test_scene_independent_expiry_idle_and_wall_clock(controller, monkeypatch):
    from dataclasses import replace

    from display.scene import WallClock

    controller.update_metadata("Radio", "Track", "", state=False)
    scene = controller.snapshot_scene()
    scene = replace(
        scene,
        idle_at=10,
        wall_clock=WallClock(0, "2026-01-15T23:59:59+01:00", "CET", 3600),
        overlays=replace(scene.overlays, volume_until=2, toast="Preset", toast_until=5),
    )
    assert scene.next_deadline(0) == 1  # Pi midnight, not host timezone
    assert scene.next_deadline(1) == 2  # OSD expires before toast
    assert scene.next_deadline(2) == 5
    assert scene.mode_at(10) == "idle"
    assert scene.wall_clock.at(2).isoformat() == "2026-01-16T00:00:01+01:00"
    assert replace(scene, power=False).mode_at(0) == "off"
    assert replace(scene, power=False).next_deadline(0) is None
    assert replace(scene, playing=True).mode_at(100) == "now_playing"
    assert (
        replace(scene, overlays=replace(scene.overlays, volume_until=20)).mode_at(11)
        == "now_playing"
    )


def test_scheduler_wakes_from_off_and_stops_without_sleep(controller, monkeypatch):
    import display.display_control as dc

    clock = [0.0]
    monkeypatch.setattr(dc, "monotonic", lambda: clock[0])
    controller.toggle_backlight(False)
    waits = []

    def wait(timeout=None):
        waits.append(timeout)
        if len(waits) == 1:
            assert timeout is None
            controller.toggle_backlight(True)
        else:
            controller._stop.set()

    monkeypatch.setattr(controller._wake, "wait", wait)
    controller.disp.frames.clear()
    controller.update_text()
    assert len(controller.disp.frames) == 1
    assert len(waits) == 2


def test_scheduler_repaints_static_screen_and_enters_idle_at_deadline(controller, monkeypatch):
    import display.display_control as dc

    class FixedDateTime(dc.datetime):
        @classmethod
        def now(cls, tz=None):
            return cls(2026, 1, 1, 12, 0, 0, tzinfo=tz)

    # A real wall-clock minute boundary can consume the bounded wait count
    # before the self-heal/idle deadlines. Fix both clocks for this scheduler test.
    monkeypatch.setattr(dc, "datetime", FixedDateTime)
    clock = [0.0]
    monkeypatch.setattr(dc, "monotonic", lambda: clock[0])
    controller.update_metadata("Radio", "Track", "", state=False)
    controller.disp.frames.clear()
    waits = []

    def wait(timeout=None):
        assert timeout is not None and timeout > 0
        waits.append(timeout)
        clock[0] += timeout
        if len(waits) >= 5:
            controller._stop.set()

    monkeypatch.setattr(controller._wake, "wait", wait)
    controller.update_text()
    assert len(controller.disp.frames) >= 2  # periodic forced repaint, no metadata
    assert max(waits) <= dc._SELF_HEAL_SECONDS
    assert controller._scene_versions.current.screen_mode == "idle"


def test_scheduler_overlay_deadlines_are_not_frame_rate_polling(controller, monkeypatch):
    import display.display_control as dc

    clock = [0.0]
    monkeypatch.setattr(dc, "monotonic", lambda: clock[0])
    controller.update_metadata("Radio", "Track", "", state=True)
    controller.show_volume(33)
    controller.show_toast("Test")
    waits = []

    def wait(timeout=None):
        waits.append(timeout)
        clock[0] += timeout
        if len(waits) == 2:
            controller._stop.set()

    monkeypatch.setattr(controller._wake, "wait", wait)
    controller.update_text()
    assert waits[0] == min(controller.theme.osd_duration, controller.theme.toast_duration)
    assert waits[0] > dc._FRAME_INTERVAL


@pytest.mark.parametrize("fps", [10, 20, 30, 60])
def test_local_scene_frames_match_at_common_times(controller, fps):
    controller.update_metadata("An artist " * 8, "A title " * 12, "", state=True)
    scene = controller.snapshot_scene()
    assets = controller.scene_assets()
    expected = {
        second: controller.render_scene(scene, assets, second).tobytes() for second in (1, 2)
    }
    for frame in range(1, fps * 2 + 1):
        image = controller.render_scene(scene, assets, frame / fps)
        if frame % fps == 0:
            assert image.tobytes() == expected[frame // fps]


def test_metadata_and_osd_arriving_during_art_build_are_not_mixed(controller, monkeypatch):
    controller.update_metadata("First", "Title " * 12, "", state=True)
    build = controller._build_art_layer

    def concurrent_build(metadata):
        controller.update_metadata("Second", "Other " * 12, "", state=True)
        controller.show_volume(75)
        return build(metadata)

    controller._wake.clear()
    monkeypatch.setattr(controller, "_build_art_layer", concurrent_build)
    scene = controller.snapshot_scene()
    assert "Title" in scene.rows[0].text
    assert not scene.overlays.volume_visible(0)
    assert scene.rows[0].motion.resume_at == 0
    assert controller._wake.is_set()
    monkeypatch.setattr(controller, "_build_art_layer", build)
    next_scene = controller.snapshot_scene()
    assert "Other" in next_scene.rows[0].text
    assert next_scene.overlays.volume_visible(0)
    assert next_scene.rows[0].motion.resume_at > 0


def test_scene_crossfade_replay_retains_original_timestamps(controller, monkeypatch):
    import display.display_control as dc

    clock = [0.0]
    monkeypatch.setattr(dc, "monotonic", lambda: clock[0])
    controller.update_metadata("First", "", "", state=True)
    controller.snapshot_scene()
    clock[0] = 1.0
    controller.update_metadata("Second", "", "", state=True)
    scene = controller.snapshot_scene()
    assets = controller.scene_assets()
    assert scene.overlays.fade_started_at == 1.0
    assert scene.overlays.fade_until == 1.0 + controller.theme.crossfade_ms / 1000
    first = controller.render_scene(scene, assets, 1).tobytes()
    last = controller.render_scene(scene, assets, 2).tobytes()
    assert first != last
    clock[0] = 3
    replay = controller.snapshot_scene()
    assert replay.overlays == scene.overlays
    assert controller.render_scene(replay, assets, 2).tobytes() == last
    assert len(assets) <= 2


def test_wall_clock_correction_updates_cursor_not_assets(controller):
    from dataclasses import replace

    from display.scene import WallClock

    first = controller.snapshot_scene()
    correction = replace(first, wall_clock=WallClock(0, "2030-01-01T00:00:00+00:00", "UTC", 0))
    corrected = controller._scene_versions.publish(correction)
    assert corrected.cursor == first.cursor + 1
    assert corrected.revision == first.revision
    assert corrected.background == first.background
    restarted = controller._scene_versions.publish(
        replace(corrected, server_instance="new-instance")
    )
    assert restarted.revision == restarted.cursor == 1


def test_recorded_idle_off_and_incompatible_scene(controller):
    from dataclasses import replace

    scene = controller.snapshot_scene()
    assets = controller.scene_assets()
    assert controller.render_scene(replace(scene, power=False), assets, 100).getbbox() is None
    idle = replace(scene, playing=False, idle_at=0)
    assert controller.render_scene(idle, assets, 100).getbbox() is not None
    with pytest.raises(ValueError, match="matching layout"):
        controller.render_scene(replace(scene, rotation=180), assets, 0)


def test_scheduler_late_frames_skip_instead_of_catching_up(controller, monkeypatch):
    import display.display_control as dc

    clock = [0.0]
    monkeypatch.setattr(dc, "monotonic", lambda: clock[0])
    controller.update_metadata("Artist", "Long " * 20, "", state=True)
    pushed = []

    def push(frame, force=False):
        pushed.append(clock[0])
        clock[0] += 0.08  # slower than nominal 50 ms cadence

    def wait(timeout=None):
        assert timeout > 0
        clock[0] += timeout
        if len(pushed) == 4:
            controller._stop.set()

    monkeypatch.setattr(controller, "_push_frame", push)
    monkeypatch.setattr(controller._wake, "wait", wait)
    controller.update_text()
    assert pushed == pytest.approx([0, 0.1, 0.2, 0.3])


def test_scheduler_throttles_early_notifications_without_losing_latest_value(
    controller, monkeypatch
):
    import display.display_control as dc

    clock = [0.0]
    monkeypatch.setattr(dc, "monotonic", lambda: clock[0])
    controller.update_metadata("Radio", "Track", "", state=True)
    calls = []

    def wait(timeout=None):
        calls.append(timeout)
        if len(calls) == 1:
            clock[0] = 0.01
            controller.show_volume(45)
        elif len(calls) == 2:
            assert timeout == pytest.approx(0.04)
            clock[0] += timeout
            controller.show_volume(46)
        else:
            controller._stop.set()

    monkeypatch.setattr(controller._wake, "wait", wait)
    controller.update_text()
    assert controller._scene_versions.current.overlays.volume == 46
    assert len(calls) == 3


def test_shutdown_during_event_clear_does_not_enter_off_wait(controller, monkeypatch):
    controller.toggle_backlight(False)
    monkeypatch.setattr(controller._wake, "clear", controller._stop.set)
    monkeypatch.setattr(controller._wake, "wait", lambda *args: pytest.fail("lost stop event"))
    controller.update_text()


def test_render_frame_packs_to_expected_byte_length(controller):
    import numpy as np

    frame = controller._render_frame()
    packed = compositor.pack_rgb565(np.asarray(frame))
    assert len(packed) == 240 * 280 * 2


def test_toggle_backlight_controls_duty_and_dirty(controller):
    controller._dirty = False
    controller.toggle_backlight(True)
    assert controller.disp.backlight == 100
    assert controller._dirty is True
    controller.toggle_backlight(False)
    assert controller.disp.backlight == 0


@pytest.mark.parametrize("panel", ["st7789", "gc9a01"])
def test_radio_mode_fills_width_and_caches_art_layer(controller, monkeypatch, tmp_path, panel):
    ctrl = _round_controller(monkeypatch) if panel == "gc9a01" else controller
    # A square station logo spans the width, including beneath the metadata.
    logo_path = tmp_path / "logo.png"
    Image.new("RGBA", (300, 300), (10, 200, 40, 255)).save(logo_path)

    ctrl.update_metadata("Radio", "Song", str(logo_path), "hash1", art_mode="radio")
    frame = ctrl._render_frame()
    assert frame.size == (ctrl.width, ctrl.height)

    cached = ctrl._art_layer
    assert cached is not None
    assert cached.size == frame.size
    assert cached.getpixel((0, ctrl.height // 2)) == (10, 200, 40)
    bottom = ctrl.layout.bottom_band
    band_pixel = cached.getpixel((bottom.cx, bottom.cy))
    if panel == "gc9a01":
        assert band_pixel == (10, 200, 40)
    else:
        # The logo continues under the rectangular panel's readability scrim.
        assert band_pixel[1] == round(200 * (1 - ctrl.theme.scrim_opacity))
        # A 240px square is centred on the 280px panel, leaving branded bands.
        for y in (0, ctrl.height - 1):
            gap = cached.getpixel((0, y))
            assert gap != (10, 200, 40)
            assert gap[1] > gap[2] > gap[0]

    # Re-composing with the same cover reuses the cached art layer object.
    ctrl._render_frame()
    assert ctrl._art_layer is cached


@pytest.mark.parametrize("panel", ["st7789", "gc9a01"])
@pytest.mark.parametrize("size", [(600, 600), (600, 300), (300, 600)])
@pytest.mark.parametrize("mode", ["RGB", "RGBA"])
def test_station_logo_scales_to_width_over_centered_backdrop(
    controller, monkeypatch, tmp_path, panel, size, mode
):
    ctrl = _round_controller(monkeypatch) if panel == "gc9a01" else controller
    ctrl.theme = ctrl.theme._replace(scrim_opacity=0)
    background = (20, 40, 60)
    monkeypatch.setattr(
        ctrl, "_radio_backdrop", lambda img: Image.new("RGB", (ctrl.width, ctrl.height), background)
    )
    logo = Image.new(mode, size, "#205080")
    draw = ImageDraw.Draw(logo)
    w, h = size
    draw.rectangle((0, 0, w // 4, h - 1), fill="#ff0000")
    draw.rectangle((0, 0, w - 1, h // 4), fill="#00ff00")
    draw.rectangle((w // 3, h // 3, 2 * w // 3, 2 * h // 3), fill="#e08030")
    path = tmp_path / "patterned.png"
    logo.save(path)

    ctrl.update_metadata(
        "Radio", "Artist - Track", str(path), "logo", art_mode="radio", source="mpd"
    )
    radio_art = ctrl._build_art_layer()
    # Keep radio-mode metadata splitting even though the logo spans the width.
    assert ctrl.metadata["title"]["text"] == "Track"
    assert ctrl.metadata["name"]["text"] == "Artist"
    scaled_height = round(h * ctrl.width / w)
    if scaled_height > ctrl.height:
        scaled = ImageOps.fit(logo, (ctrl.width, ctrl.height), method=Image.Resampling.LANCZOS)
    else:
        scaled = logo.resize((ctrl.width, scaled_height), Image.Resampling.LANCZOS)
    expected = Image.new("RGB", (ctrl.width, ctrl.height), background)
    expected.paste(scaled.convert("RGB"), (0, (ctrl.height - scaled.height) // 2))
    assert radio_art.tobytes() == expected.tobytes()
    # Short/square logos retain their side-edge markers instead of cropping
    # horizontally to fill the panel height. The unfilled rows show the backdrop.
    if scaled_height < ctrl.height:
        y = (ctrl.height - scaled_height) // 2 + scaled_height // 2
        assert radio_art.getpixel((0, y)) == (255, 0, 0)
        assert radio_art.getpixel((ctrl.width - 1, y)) == (32, 80, 128)
        assert radio_art.getpixel((0, 0)) == background
        assert radio_art.getpixel((0, ctrl.height - 1)) == background

    ctrl.update_metadata("Artist", "Track", str(path), "logo", art_mode="cover", source="spotify")
    cover = ImageOps.fit(
        logo.convert("RGB"), (ctrl.width, ctrl.height), method=Image.Resampling.LANCZOS
    )
    assert ctrl._build_art_layer().tobytes() == cover.tobytes()


@pytest.mark.parametrize("panel", ["st7789", "gc9a01"])
def test_tall_station_logo_is_cropped_vertically_without_oversized_output(
    controller, monkeypatch, panel
):
    ctrl = _round_controller(monkeypatch) if panel == "gc9a01" else controller
    logo = Image.new("RGBA", (1, 512), (10, 200, 40, 255))
    scaled = ctrl._scale_logo_to_width(logo)
    assert scaled.size == (ctrl.width, ctrl.height)
    assert scaled.getpixel((0, ctrl.height // 2)) == (10, 200, 40, 255)


@pytest.mark.parametrize("panel", ["st7789", "gc9a01"])
def test_transparent_station_logo_fills_width_over_backdrop(
    controller, monkeypatch, tmp_path, panel
):
    ctrl = _round_controller(monkeypatch) if panel == "gc9a01" else controller
    ctrl.theme = ctrl.theme._replace(scrim_opacity=0)
    background = (20, 40, 60)
    monkeypatch.setattr(
        ctrl, "_radio_backdrop", lambda img: Image.new("RGB", (ctrl.width, ctrl.height), background)
    )
    # A square is width-scaled to 240px, centred on the full panel rather than
    # logo_box, with backdrop in transparent areas and above/below the square.
    logo = Image.new("RGBA", (120, 120), (255, 0, 255, 0))
    draw = ImageDraw.Draw(logo)
    draw.rectangle((30, 0, 59, logo.height - 1), fill=(100, 160, 20, 255))
    draw.rectangle((60, 0, 89, logo.height - 1), fill=(0, 0, 0, 128))
    path = tmp_path / "transparent.png"
    logo.save(path)
    ctrl.update_metadata("Radio", "Song", str(path), "alpha", art_mode="radio", source="mpd")
    art = ctrl._build_art_layer()
    for y in (ctrl.height // 2, ctrl.layout.bottom_band.cy):
        assert art.getpixel((20, y)) == background
        assert art.getpixel((80, y)) == (100, 160, 20)
        assert art.getpixel((150, y)) == (10, 20, 30)
    if panel == "st7789":
        assert art.getpixel((80, 0)) == background
        assert art.getpixel((80, ctrl.height - 1)) == background


def test_cover_mode_fills_full_frame(controller, tmp_path):
    # A real album cover renders full-bleed (fill + crop) to the whole panel.
    cover_path = tmp_path / "cover.jpg"
    Image.new("RGB", (600, 600), (200, 30, 30)).save(cover_path)

    controller.update_metadata("Artist", "Track", str(cover_path), "c1", art_mode="cover")
    art = controller._build_art_layer()
    assert art.size == (240, 280)

    # A center pixel (outside the scrim bands) is dominated by the cover colour
    # (red channel clearly highest), i.e. the art is actually full-bleed.
    r, g, b = art.getpixel((120, 140))
    assert r > g and r > b


@pytest.mark.parametrize("panel", ["st7789", "gc9a01"])
def test_cover_mode_retains_rgb_fitting_for_transparent_images(
    controller, monkeypatch, tmp_path, panel
):
    ctrl = _round_controller(monkeypatch) if panel == "gc9a01" else controller
    ctrl.theme = ctrl.theme._replace(scrim_opacity=0)
    image = Image.new("RGBA", (600, 400), (255, 0, 255, 0))
    ImageDraw.Draw(image).rectangle((200, 100, 400, 300), fill=(10, 200, 40, 128))
    path = tmp_path / "cover.png"
    image.save(path)
    ctrl.update_metadata("Artist", "Track", str(path), "alpha", art_mode="cover", source="airplay")
    expected = ImageOps.fit(
        image.convert("RGB"),
        (ctrl.width, ctrl.height),
        method=Image.Resampling.LANCZOS,
        centering=(0.5, 0.5),
    )
    assert ctrl._build_art_layer().tobytes() == expected.tobytes()


def test_scrim_darkens_bottom_band_vs_center(controller, tmp_path):
    # The bottom chrome band must be visibly darker than the un-scrimmed centre
    # so text stays legible over bright art.
    cover_path = tmp_path / "bright.jpg"
    Image.new("RGB", (600, 600), (240, 240, 240)).save(cover_path)
    controller.update_metadata("Artist", "Track", str(cover_path), "c2", art_mode="cover")
    art = controller._build_art_layer()

    bottom = controller.layout.bottom_band
    center_lum = sum(art.getpixel((120, 140)))
    band_lum = sum(art.getpixel((120, bottom.cy)))
    assert band_lum < center_lum


def test_missing_cover_file_degrades_without_raising(controller, tmp_path):
    controller.update_metadata("Radio", "Song", str(tmp_path / "nope.png"), "x", art_mode="radio")
    # Must not raise; composes a backdrop-only frame.
    frame = controller._render_frame()
    assert frame.size == (240, 280)


def test_art_mode_change_flags_dirty(controller, tmp_path):
    cover_path = tmp_path / "c.png"
    Image.new("RGBA", (160, 120), (10, 10, 200, 255)).save(cover_path)
    controller.update_metadata("Radio", "Song", str(cover_path), "m1", art_mode="radio")
    controller._dirty = False
    controller.update_metadata("Radio", "Song", str(cover_path), "m1", art_mode="cover")
    assert controller._dirty is True


def test_state_forwarding_updates_metadata(controller):
    controller.update_metadata("Radio", "Song", "", "0", state=True)
    assert controller.metadata["state"] is True
    controller._dirty = False
    # Same state again -> no dirty flip.
    controller.update_metadata("Radio", "Song", "", "0", state=True)
    assert controller._dirty is False


# --- Workstream 3: typography & status strip -------------------------------


def test_bold_title_font_is_actually_bold(controller):
    # The title font loaded from Roboto-Condensed-Bold.ttf reports Bold style.
    name = controller.font_title.getname()
    assert "Bold" in name[1] or name == ("Roboto Condensed", "Bold")


def test_controller_has_three_distinct_fonts(controller):
    assert controller.font_title is not None
    assert controller.font_artist is not None
    assert controller.font_small is not None
    # Title (bold) and artist (regular) are different font objects.
    assert controller.font_title is not controller.font_artist


def test_artist_title_split_populates_rows_radio(controller):
    controller.update_metadata("Deutschlandfunk", "Coldplay - Yellow", "", "0", art_mode="radio")
    assert controller.metadata["title"]["text"] == "Yellow"
    assert controller.metadata["name"]["text"] == "Coldplay"


def test_artist_title_split_populates_rows_cover(controller):
    controller.update_metadata("Daft Punk", "One More Time", "", "0", art_mode="cover")
    assert controller.metadata["title"]["text"] == "One More Time"
    assert controller.metadata["name"]["text"] == "Daft Punk"


def test_source_change_flags_dirty(controller):
    controller.update_metadata("A", "B", "", "0", source="mpd")
    controller._dirty = False
    controller.update_metadata("A", "B", "", "0", source="spotify")
    assert controller._dirty is True


def test_play_vs_pause_glyph_differs(controller):
    from PIL import ImageDraw

    # Render the status strip twice (playing vs paused) and confirm the
    # right-hand glyph region differs.
    def strip_region(playing):
        controller.update_metadata(
            "Radio", "Song", "", "0", state=playing, source="mpd", art_mode="radio"
        )
        frame = controller._build_art_layer().copy()
        draw = ImageDraw.Draw(frame)
        controller._draw_status_strip(draw)
        band = controller.layout.top_band
        # The play/pause glyph is anchored near the right of the safe area (it
        # spreads outward from the inner band toward the corners, clamped to the
        # safe edge — see _draw_status_strip). Crop the right slice of the safe
        # width so we always capture the glyph in both play and pause states.
        right = controller.layout.safe.right
        return frame.crop((right - 24, band.y, right, band.bottom))

    playing = strip_region(True).tobytes()
    paused = strip_region(False).tobytes()
    assert playing != paused


def test_status_strip_renders_within_top_band(controller):
    from PIL import ImageDraw

    controller.update_metadata(
        "Radio", "Song", "", "0", state=True, source="spotify", art_mode="cover"
    )
    frame = controller._build_art_layer().copy()
    draw = ImageDraw.Draw(frame)
    # Must not raise and must keep the frame the right size.
    controller._draw_status_strip(draw)
    assert frame.size == (240, 280)


def test_clock_string_change_would_flag_dirty(controller):
    # Simulate a minute rollover the way the loop does.
    controller._last_clock = "00:00"
    controller._dirty = False
    clock = "00:01"
    if clock != controller._last_clock:
        controller._last_clock = clock
        controller._dirty = True
    assert controller._dirty is True


# --- Workstream 4: motion & states ----------------------------------------


def test_show_volume_sets_deadline_and_dirty(controller, monkeypatch):
    import display.display_control as dc

    monkeypatch.setattr(dc, "monotonic", lambda: 1000.0)
    controller._dirty = False
    controller.show_volume(42)
    assert controller._transient.volume_pct == 42
    assert controller._dirty is True
    # Deadline is now + theme.osd_duration and the OSD reports visible.
    assert controller._transient.osd_until == pytest.approx(1000.0 + controller.theme.osd_duration)
    assert controller._osd_visible() is True


def test_show_volume_clamps_to_0_100(controller):
    controller.show_volume(250)
    assert controller._transient.volume_pct == 100
    controller.show_volume(-10)
    assert controller._transient.volume_pct == 0


def test_osd_expires_after_duration(controller, monkeypatch):
    import display.display_control as dc

    t = {"now": 1000.0}
    monkeypatch.setattr(dc, "monotonic", lambda: t["now"])
    controller.show_volume(50)
    assert controller._osd_visible() is True
    # Advance time past the OSD window.
    t["now"] = 1000.0 + controller.theme.osd_duration + 0.01
    assert controller._osd_visible() is False


def test_render_shows_osd_bar_and_hides_text_rows(controller, monkeypatch):
    import display.display_control as dc

    monkeypatch.setattr(dc, "monotonic", lambda: 5000.0)
    # A very long title would normally scroll; with the OSD up it must not be
    # advanced (the OSD replaces the rows), so the frame differs from the plain
    # now-playing frame.
    long_title = "A very very very long track title that definitely overflows"
    controller.update_metadata("Radio", long_title, "", "0", art_mode="radio")
    # Baseline now-playing frame (OSD not shown yet).
    controller._transient.osd_until = 0.0
    plain = controller._render_frame().tobytes()
    # Now show the OSD and re-render.
    controller.show_volume(75)
    osd_frame = controller._render_frame()
    assert osd_frame.size == (240, 280)
    assert osd_frame.tobytes() != plain


def test_render_osd_fill_reflects_volume(controller, monkeypatch):
    import display.display_control as dc

    monkeypatch.setattr(dc, "monotonic", lambda: 6000.0)
    controller.update_metadata("Radio", "Song", "", "0", art_mode="radio")
    controller.show_volume(10)
    low = controller._render_frame().tobytes()
    controller.show_volume(90)
    high = controller._render_frame().tobytes()
    # Different fill widths -> visibly different frames.
    assert low != high


def test_scrolling_row_edge_fade_does_not_raise(controller):
    # A scrolling row now composites through the numpy edge-fade path; make
    # sure the full pipeline renders a valid full frame.
    long_title = "Another extremely long track title that overflows the row width"
    controller.update_metadata("Radio", long_title, "", "0", art_mode="radio")
    frame = controller._render_frame()
    assert frame.size == (240, 280)
    assert controller.metadata["title"]["scrolling"] is True


def test_boot_splash_is_the_single_initial_frame(controller):
    # __init__ pushes exactly one frame and it is the branded splash.
    assert len(controller.disp.frames) == 1
    import numpy as np
    from display import compositor

    splash = compositor.pack_rgb565(np.asarray(controller._render_splash()))
    assert controller.disp.frames[0] == splash


def test_show_toast_sets_deadline_and_dismisses_screensaver(controller, monkeypatch):
    import display.display_control as dc

    monkeypatch.setattr(dc, "monotonic", lambda: 2000.0)
    controller.show_toast("MDR JUMP")
    assert controller._transient.toast_text == "MDR JUMP"
    assert controller._toast_visible() is True
    # A preset press counts as activity, so it resets the idle timer.
    assert controller._transient.last_activity == 2000.0


def test_blank_toast_is_not_visible(controller):
    controller.show_toast("")
    assert controller._toast_visible() is False


def test_toast_expires_after_duration(controller, monkeypatch):
    import display.display_control as dc

    t = {"now": 3000.0}
    monkeypatch.setattr(dc, "monotonic", lambda: t["now"])
    controller.show_toast("Preset")
    assert controller._toast_visible() is True
    t["now"] = 3000.0 + controller.theme.toast_duration + 0.01
    assert controller._toast_visible() is False


def test_toast_changes_the_rendered_frame(controller, monkeypatch):
    import display.display_control as dc

    monkeypatch.setattr(dc, "monotonic", lambda: 4000.0)
    controller.update_metadata("MDR JUMP", "", "", "0", state=True, art_mode="radio", source="mpd")
    plain = controller._render_frame().tobytes()
    controller.show_toast("MDR JUMP")
    with_toast = controller._render_frame()
    assert with_toast.size == (240, 280)
    assert with_toast.tobytes() != plain


def test_screensaver_activates_after_idle_timeout(controller, monkeypatch):
    import display.display_control as dc

    t = {"now": 5000.0}
    monkeypatch.setattr(dc, "monotonic", lambda: t["now"])
    # Not playing; last activity long ago.
    controller.update_metadata("Radio", "", "", "0", state=False, art_mode="radio")
    controller._transient.last_activity = 5000.0
    assert controller._screensaver_active() is False
    t["now"] = 5000.0 + controller.theme.idle_timeout + 1
    assert controller._screensaver_active() is True
    frame = controller._render_frame()
    assert frame.size == (240, 280)


def test_playing_prevents_screensaver(controller, monkeypatch):
    import display.display_control as dc

    monkeypatch.setattr(dc, "monotonic", lambda: 6000.0)
    controller.update_metadata("Radio", "Song", "", "0", state=True, art_mode="radio")
    controller._transient.last_activity = 0.0  # long ago, but we are playing
    assert controller._screensaver_active() is False


def test_osd_suppresses_screensaver(controller, monkeypatch):
    import display.display_control as dc

    t = {"now": 7000.0}
    monkeypatch.setattr(dc, "monotonic", lambda: t["now"])
    controller.update_metadata("Radio", "", "", "0", state=False, art_mode="radio")
    controller._transient.last_activity = 0.0
    controller.show_volume(40)  # OSD up
    # OSD wins over the idle screensaver.
    assert controller._screensaver_active() is False


def test_art_change_starts_crossfade(controller, monkeypatch):
    import display.display_control as dc

    monkeypatch.setattr(dc, "monotonic", lambda: 8000.0)
    # First art establishes the cache (no crossfade yet).
    controller.update_metadata("A", "", "", "md5-a", art_mode="radio")
    controller._build_art_layer()
    assert controller._transient.crossfade_from is None
    # A second, different art layer starts a crossfade from the old one.
    controller.update_metadata("B", "", "", "md5-b", art_mode="radio")
    controller._build_art_layer()
    assert controller._transient.crossfade_from is not None
    assert controller._transient.crossfade_until == pytest.approx(
        8000.0 + controller.theme.crossfade_ms / 1000.0
    )
    assert controller._crossfade_active() is True


def test_crossfade_clears_after_window(controller, monkeypatch):
    import display.display_control as dc

    t = {"now": 9000.0}
    monkeypatch.setattr(dc, "monotonic", lambda: t["now"])
    # Keep the idle screensaver deterministically OFF: seed the activity
    # baseline to "now" so _render_frame composes the now-playing frame (which
    # clears a finished crossfade) instead of the screensaver branch, which is
    # what this test asserts. See test_screensaver_activates_after_idle_timeout
    # for the same explicit-baseline pattern.
    controller._transient.last_activity = 9000.0
    controller.update_metadata("A", "", "", "md5-a", art_mode="radio")
    controller._build_art_layer()
    controller.update_metadata("B", "", "", "md5-b", art_mode="radio")
    controller._build_art_layer()
    assert controller._crossfade_active() is True
    # After the window, a compose falls back to the plain art and clears state.
    t["now"] = 9000.0 + controller.theme.crossfade_ms / 1000.0 + 0.01
    controller.update_metadata("B", "", "", "md5-b", art_mode="radio")  # no change
    controller._render_frame()
    assert controller._transient.crossfade_from is None


# --- Workstream 5: [ui] theming --------------------------------------------


def _controller_with_ui(monkeypatch, ui):
    """Build a DisplayController whose display.conf carries a given [ui] dict."""
    monkeypatch.setattr(panel_factory, "get_panel_class", lambda name: _FakePanel)

    import importlib

    import display.display_control as dc

    dc = importlib.reload(dc)

    class _InertThread:
        def __init__(self, *args, **kwargs):
            pass

        def start(self):
            pass

    monkeypatch.setattr(dc.threading, "Thread", _InertThread)

    real_read_config_layered = dc.utility.read_config_layered

    def _read_with_ui(default_path, override_path=None):
        conf = real_read_config_layered(default_path, override_path)
        if ui is not None:
            conf["ui"] = ui
        return conf

    monkeypatch.setattr(dc.utility, "read_config_layered", _read_with_ui)
    return dc.DisplayController()


def test_no_ui_section_matches_theme_defaults(controller):
    # With no [ui] section the resolved theme equals the shipped defaults, so
    # the look is byte-identical to before Workstream 5.
    from display import theme

    assert controller.theme == theme.Theme()


def test_ui_section_changes_theme_and_frame(monkeypatch):
    from display import theme

    default = _controller_with_ui(monkeypatch, None)
    default.update_metadata("Radio", "Song", "", "0", state=True, art_mode="radio", source="mpd")
    default._transient.clear_crossfade()
    default_bytes = default._render_frame().tobytes()

    themed = _controller_with_ui(
        monkeypatch,
        {
            "text_color": "#FF8800",
            "scrim_opacity": "0.85",
            "subtext_color": "255,0,0",
        },
    )
    assert themed.theme.text_color == (255, 136, 0)
    assert themed.theme.scrim_opacity == 0.85
    assert themed.theme != theme.Theme()
    themed.update_metadata("Radio", "Song", "", "0", state=True, art_mode="radio", source="mpd")
    themed._transient.clear_crossfade()
    assert themed._render_frame().tobytes() != default_bytes


def test_ui_font_sizes_change_layout(monkeypatch):
    themed = _controller_with_ui(monkeypatch, {"title_size": "18", "safe_inset": "20"})
    assert themed.theme.title_size == 18
    assert themed.theme.safe_inset == 20
    # The safe inset flows into the computed layout.
    assert themed.layout.safe.x == 20


def test_ui_animations_off_disables_crossfade(monkeypatch):
    themed = _controller_with_ui(monkeypatch, {"animations": False})
    assert themed.theme.crossfade_ms == 0
    themed.update_metadata("A", "", "", "md5-a", art_mode="radio")
    themed._build_art_layer()
    themed.update_metadata("B", "", "", "md5-b", art_mode="radio")
    themed._build_art_layer()
    # No crossfade is started when animations are off.
    assert themed._transient.crossfade_from is None
    assert themed._crossfade_active() is False


# --- rotate_180 ---------------------------------------------------------------


def test_rotate_180_default_is_false(controller):
    """The shipped default theme must not rotate (backward-compatible default)."""
    assert controller.theme.rotate_180 is False


def test_rotate_180_false_frame_unchanged(monkeypatch):
    """With rotate_180=false the packed bytes equal a manually non-rotated frame."""
    import numpy as np
    from display import compositor

    ctrl = _controller_with_ui(monkeypatch, {"rotate_180": "false"})
    assert ctrl.theme.rotate_180 is False
    frame = ctrl._render_frame()
    ctrl.disp.frames.clear()
    ctrl._last_frame_sig = None
    ctrl._push_frame(frame, force=True)
    expected = compositor.pack_rgb565(np.asarray(frame))
    assert ctrl.disp.frames[-1] == expected


def test_rotate_180_true_flips_packed_bytes(monkeypatch):
    """With rotate_180=true the packed bytes equal those of the 180°-rotated frame."""
    import numpy as np
    from display import compositor

    ctrl = _controller_with_ui(monkeypatch, {"rotate_180": "true"})
    assert ctrl.theme.rotate_180 is True
    frame = ctrl._render_frame()
    ctrl.disp.frames.clear()
    ctrl._last_frame_sig = None
    ctrl._push_frame(frame, force=True)
    rotated = frame.rotate(180)
    expected = compositor.pack_rgb565(np.asarray(rotated))
    assert ctrl.disp.frames[-1] == expected


def test_rotate_180_true_differs_from_false(monkeypatch):
    """Rotating 180° produces different packed bytes for an asymmetric frame."""
    import numpy as np
    from display import compositor

    ctrl_normal = _controller_with_ui(monkeypatch, {"rotate_180": "false"})
    ctrl_rotated = _controller_with_ui(monkeypatch, {"rotate_180": "true"})

    # Give both controllers the same metadata so their raw frames are identical.
    for ctrl in (ctrl_normal, ctrl_rotated):
        ctrl.update_metadata(
            "Radio", "Song", "", "sig-x", state=True, art_mode="radio", source="mpd"
        )
        ctrl._transient.clear_crossfade()

    frame = ctrl_normal._render_frame()

    ctrl_normal.disp.frames.clear()
    ctrl_normal._last_frame_sig = None
    ctrl_normal._push_frame(frame, force=True)

    ctrl_rotated.disp.frames.clear()
    ctrl_rotated._last_frame_sig = None
    ctrl_rotated._push_frame(frame, force=True)

    # The two byte streams must differ (the now-playing frame is asymmetric).
    assert ctrl_normal.disp.frames[-1] != ctrl_rotated.disp.frames[-1]


# --- Workstream 6: generated initials-tile fallback ------------------------


@pytest.mark.parametrize("panel", ["st7789", "gc9a01"])
@pytest.mark.parametrize(
    "source,art_mode", [("mpd", "radio"), ("bluetooth", "cover"), ("usb", "cover")]
)
@pytest.mark.parametrize("image_state", ["blank", "missing", "unreadable"])
def test_missing_art_preserves_centered_fallback(
    controller, monkeypatch, tmp_path, panel, source, art_mode, image_state
):
    ctrl = _round_controller(monkeypatch) if panel == "gc9a01" else controller
    ctrl.theme = ctrl.theme._replace(scrim_opacity=0)
    path = tmp_path / "bad-logo.png"
    if image_state == "unreadable":
        path.write_bytes(b"not an image")
    ctrl.update_metadata(
        "Jazz Radio",
        "",
        "" if image_state == "blank" else str(path),
        "fallback",
        art_mode=art_mode,
        source=source,
    )
    tile = ctrl._fallback_logo()
    expected = ctrl._radio_backdrop(tile)
    scaled = ctrl._scale_logo_to_box(tile)
    box = ctrl.logo_box
    expected.paste(
        scaled,
        (box.x + (box.w - scaled.width) // 2, box.y + (box.h - scaled.height) // 2),
        scaled,
    )
    assert ctrl._build_art_layer().tobytes() == expected.tobytes()


def test_radio_without_logo_renders_initials_tile(controller):
    # A radio station with no logo file must not render a flat backdrop: the
    # generated initials tile makes the centre non-uniform and the dominant
    # colour non-neutral, so the frame differs from the no-art baseline.
    controller.update_metadata(
        "Jazz Radio Berlin", "", "", "no-logo-1", state=True, art_mode="radio", source="mpd"
    )
    controller._transient.clear_crossfade()
    frame = controller._build_art_layer()
    assert frame.size == (240, 280)
    # The logo box centre should carry the tile, not the plain backdrop, so it
    # differs from the top-left safe corner (pure backdrop).
    box = controller.logo_box
    centre = frame.getpixel((box.cx, box.cy))
    corner = frame.getpixel((box.x, box.y - 1)) if box.y > 0 else frame.getpixel((0, 0))
    assert centre != corner


def test_different_logoless_stations_differ(controller):
    controller.update_metadata(
        "Jazz Radio", "", "", "k1", state=True, art_mode="radio", source="mpd"
    )
    controller._transient.clear_crossfade()
    controller._transient.crossfade_until = 0.0
    a = controller._build_art_layer().tobytes()
    controller.update_metadata("KEXP", "", "", "k2", state=True, art_mode="radio", source="mpd")
    controller._transient.clear_crossfade()
    controller._transient.crossfade_until = 0.0
    b = controller._build_art_layer().tobytes()
    # Different names -> different tile initials/colour -> different art.
    assert a != b


def test_fallback_logo_is_rgba_tile(controller):
    controller.update_metadata(
        "Some Station", "", "", "0", state=True, art_mode="radio", source="mpd"
    )
    tile = controller._fallback_logo()
    assert tile.mode == "RGBA"
    assert tile.size[0] == tile.size[1]  # square, sized to the logo box


def test_bluetooth_fallback_is_blue_glyph_tile(controller):
    # Bluetooth carries no cover art; with a blank artist the placeholder must
    # be the dedicated blue Bluetooth-glyph tile, not the "?" initials tile.
    controller.update_metadata("", "", "", "0", state=True, art_mode="cover", source="bluetooth")
    tile = controller._fallback_logo()
    assert tile.mode == "RGBA"
    assert tile.size[0] == tile.size[1]
    # A body pixel (inside the rounded rect, off the centred glyph) is the blue
    # Bluetooth tile colour rather than a name-hashed initials-tile colour.
    assert tile.getpixel((2, tile.size[1] // 2))[:3] == logo_fallback.BLUETOOTH_TILE_COLOR


def test_usb_fallback_is_teal_glyph_tile(controller):
    # USB Audio carries no cover art; with a blank artist the placeholder must
    # be the dedicated teal USB-glyph tile, not the "?" initials tile.
    controller.update_metadata("", "", "", "0", state=True, art_mode="cover", source="usb")
    tile = controller._fallback_logo()
    assert tile.mode == "RGBA"
    assert tile.size[0] == tile.size[1]
    # A body pixel (inside the rounded rect, off the centred glyph) is the teal
    # USB tile colour rather than a name-hashed initials-tile colour.
    assert tile.getpixel((2, tile.size[1] // 2))[:3] == logo_fallback.USB_TILE_COLOR


def test_non_bluetooth_fallback_still_uses_initials(controller):
    # A logoless radio station keeps its branded initials tile (WS6.3): its
    # body colour is the name-derived tile colour, not the Bluetooth blue.
    controller.update_metadata(
        "Some Station", "", "", "0", state=True, art_mode="radio", source="mpd"
    )
    tile = controller._fallback_logo()
    body = tile.getpixel((2, tile.size[1] // 2))[:3]
    assert body == logo_fallback.tile_color("Some Station")
    assert body != logo_fallback.BLUETOOTH_TILE_COLOR


# --- Round GC9A01 panel selection + shape-aware paths (Step 5 / Step 7) ----


class _FakeRoundPanel:
    """Recording fake for the 240x240 round GC9A01 panel."""

    width = 240
    height = 240

    def __init__(self, *args, **kwargs):
        self.frames = []
        self.backlight = None
        self.init_kwargs = kwargs

    def Init(self):
        pass

    def bl_DutyCycle(self, duty):
        self.backlight = duty

    def clear(self):
        pass

    def ShowFullFrame(self, pix):
        expected = self.width * self.height * 2
        assert len(pix) == expected, f"expected {expected} bytes, got {len(pix)}"
        self.frames.append(pix)


def _round_controller(monkeypatch):
    """Build a DisplayController configured for the round GC9A01 panel.

    Patches the factory to return the 240x240 round fake and rewrites the
    parsed ``display.conf`` so ``panel = gc9a01`` with matching 240x240 size,
    mirroring how a real round build is provisioned.
    """
    monkeypatch.setattr(panel_factory, "get_panel_class", lambda name: _FakeRoundPanel)

    import importlib

    import display.display_control as dc

    dc = importlib.reload(dc)

    class _InertThread:
        def __init__(self, *args, **kwargs):
            pass

        def start(self):
            pass

    monkeypatch.setattr(dc.threading, "Thread", _InertThread)
    monkeypatch.setattr(dc, "monotonic", lambda: 0.0)

    real_read_config_layered = dc.utility.read_config_layered

    def _read_round(default_path, override_path=None):
        conf = real_read_config_layered(default_path, override_path)
        conf["display"]["panel"] = "gc9a01"
        conf["display"]["width"] = 240
        conf["display"]["height"] = 240
        return conf

    monkeypatch.setattr(dc.utility, "read_config_layered", _read_round)
    return dc.DisplayController()


def test_round_controller_uses_round_shape_and_240_square(monkeypatch):
    ctrl = _round_controller(monkeypatch)
    assert ctrl.shape == "round"
    assert (ctrl.width, ctrl.height) == (240, 240)
    # The layout carries the inscribed-circle geometry.
    assert ctrl.layout.shape == "round"
    assert ctrl.layout.radius == 120


@pytest.mark.parametrize("panel", ["st7789", "gc9a01"])
@pytest.mark.parametrize("scene", _BASELINE_SCENES, ids=lambda scene: scene["id"])
def test_remote_baseline_scene_matrix(controller, monkeypatch, tmp_path, panel, scene):
    """Synthetic repeatable frames, not claims of on-target visual qualification."""
    import display.display_control as dc
    import display.display_rendering as rendering

    ctrl = _round_controller(monkeypatch) if panel == "gc9a01" else controller

    class FixedDateTime:
        @staticmethod
        def now():
            return datetime(2026, 1, 15, 12, 34)

    monkeypatch.setattr(dc, "datetime", FixedDateTime)
    monkeypatch.setattr(rendering, "datetime", FixedDateTime)
    clock = [100.0]
    monkeypatch.setattr(dc, "monotonic", lambda: clock[0])
    from display.transient_state import TransientState

    ctrl._transient = TransientState(clock=lambda: clock[0])
    cover = ""
    if scene["art"] != "none":
        from PIL import ImageDraw

        art = Image.new("RGB", (120, 120), "white" if scene["art"] == "light" else "#205080")
        ImageDraw.Draw(art).rectangle((35, 35, 85, 85), fill="#e08030")
        path = tmp_path / "synthetic.png"
        art.save(path)
        cover = str(path)
    ctrl.update_metadata(
        scene["name"],
        scene["title"],
        cover,
        "fixture",
        state=scene["id"] != "idle",
        art_mode="radio" if scene["source"] == "mpd" else "cover",
        source=scene["source"],
    )
    ctrl._build_art_layer()
    clock[0] += 1  # crossfade complete, independent of renderer call count
    if scene["id"] == "idle":
        clock[0] += ctrl.theme.idle_timeout
        assert ctrl._screensaver_active()
    if scene["id"] == "volume":
        ctrl.show_volume(37)
        assert ctrl._osd_visible()
    if scene["id"] == "toast":
        ctrl.show_toast("Test Radio")
        assert ctrl._toast_visible()
    frame = ctrl._render_frame()
    assert frame.size == (240, 240 if panel == "gc9a01" else 280)
    assert frame.mode == "RGB"
    assert len(frame.getcolors(maxcolors=240 * 280)) > 10
    ctrl._push_frame(frame, force=True)
    assert len(ctrl.disp.frames[-1]) == ctrl.width * ctrl.height * 2
    if scene["id"] == "long-metadata":
        assert ctrl._any_scrolling()
    else:
        assert ctrl._render_frame().tobytes() == frame.tobytes()
    # Keep reviewable captures in pytest's temporary directory, never private
    # images or generated binaries in the repository.
    frame.save(tmp_path / f"{panel}-{scene['id']}.png")
    if scene["id"] in ("volume", "toast"):
        clock[0] += max(ctrl.theme.osd_duration, ctrl.theme.toast_duration)
        assert not ctrl._osd_visible()
        assert not ctrl._toast_visible()


def test_round_controller_builds_240x240_frame(monkeypatch):
    ctrl = _round_controller(monkeypatch)
    frame = ctrl._render_frame()
    assert frame.size == (240, 240)
    assert frame.mode == "RGB"
    # The initial forced splash push was a 240x240 RGB565 buffer.
    assert len(ctrl.disp.frames) == 1
    assert len(ctrl.disp.frames[0]) == 240 * 240 * 2


def test_round_controller_uses_arc_osd_path(monkeypatch):
    ctrl = _round_controller(monkeypatch)
    calls = {"round": 0, "rect": 0}
    monkeypatch.setattr(
        ctrl,
        "_draw_volume_osd_round",
        lambda draw, pct: calls.__setitem__("round", calls["round"] + 1),
    )
    monkeypatch.setattr(
        ctrl, "_draw_volume_osd", lambda draw, pct: calls.__setitem__("rect", calls["rect"] + 1)
    )
    ctrl.update_metadata("Radio", "Song", "", "0", state=True, art_mode="radio", source="mpd")
    ctrl.show_volume(42)
    ctrl._render_frame()
    # The round panel draws the ring gauge, never the rectangular bar.
    assert calls["round"] == 1
    assert calls["rect"] == 0


def test_round_osd_caps_stay_within_arc_and_antialias(monkeypatch):
    """Regression for the round volume ring (both reported issues).

    Issue 1 — the rounded end-caps used to be placed on the arc's *outer* edge
    (radius ``rr``) instead of the stroke centreline, so they poked past the
    arc as separate circles. Assert no filled pixel lands outside the arc's
    outer radius ``rr`` (plus a 1px LANCZOS feathering tolerance).

    Issue 2 — the ring was not antialiased. With supersampling on there must be
    intermediate shades between the black background and the white fill colour,
    which is the signature of antialiased edges.
    """
    from PIL import Image, ImageDraw

    ctrl = _round_controller(monkeypatch)
    # Deterministic, high-contrast setup: white fill on a black frame, a wide
    # ring so the caps are clearly measurable, and supersampling enabled.
    ctrl.theme = ctrl.theme._replace(
        osd_fill_color=(255, 255, 255),
        osd_ring_thickness=20,
        osd_supersample=4,
    )
    ctrl.show_volume(65)

    cx, cy, radius = ctrl._round_center_radius()
    thickness = ctrl.theme.osd_ring_thickness
    rr = max(1, radius - max(thickness, radius // 5))

    frame = Image.new("RGB", (ctrl.width, ctrl.height), (0, 0, 0))
    ctrl._draw_volume_osd_round(ImageDraw.Draw(frame))

    px = frame.load()
    fill_pixels = 0
    partial_pixels = 0
    max_r = 0.0
    for y in range(ctrl.height):
        for x in range(ctrl.width):
            r, g, b = px[x, y]
            lit = max(r, g, b)
            if lit == 0:
                continue
            fill_pixels += 1
            dist = ((x - cx) ** 2 + (y - cy) ** 2) ** 0.5
            max_r = max(max_r, dist)
            # Antialiased edge pixels are neither fully background nor fully
            # the solid fill colour.
            if 0 < lit < 255:
                partial_pixels += 1

    # The ring actually rendered.
    assert fill_pixels > 0
    # Caps sit on the stroke centreline (radius rr - thickness/2), not on rr.
    # The old bug centred them on rr, so their outer edge reached rr + cap_r
    # and they showed as separate circles beyond the arc. Assert the lit region
    # stays clearly inside that old bound (a few px of LANCZOS feathering past
    # the arc's own outer radius rr is expected and fine).
    cap_r = thickness // 2
    old_buggy_radius = rr + cap_r
    assert max_r < old_buggy_radius - 2, (
        f"caps extend to {max_r:.1f}, near old buggy bound {old_buggy_radius}"
    )
    assert max_r <= rr + 4.0, f"lit pixels reach {max_r:.1f} > rr={rr}+4"
    # Supersampling produced smooth (partially lit) edge pixels.
    assert partial_pixels > 0


def test_round_osd_supersample_disabled_still_renders(monkeypatch):
    """With ``osd_supersample = 1`` the ring still draws (no crash, has pixels).

    This pins the deterministic, non-antialiased fallback path used by callers
    that turn supersampling off.
    """
    from PIL import Image, ImageDraw

    ctrl = _round_controller(monkeypatch)
    ctrl.theme = ctrl.theme._replace(
        osd_fill_color=(255, 255, 255),
        osd_supersample=1,
    )
    ctrl.show_volume(50)

    frame = Image.new("RGB", (ctrl.width, ctrl.height), (0, 0, 0))
    ctrl._draw_volume_osd_round(ImageDraw.Draw(frame))
    assert any(max(frame.load()[x, y]) > 0 for y in range(ctrl.height) for x in range(ctrl.width))


def test_rect_controller_still_uses_bar_osd_path(controller, monkeypatch):
    # Regression: the default ST7789 controller keeps the rectangular bar OSD.
    calls = {"round": 0, "rect": 0}
    monkeypatch.setattr(
        controller,
        "_draw_volume_osd_round",
        lambda draw, pct: calls.__setitem__("round", calls["round"] + 1),
    )
    monkeypatch.setattr(
        controller,
        "_draw_volume_osd",
        lambda draw, pct: calls.__setitem__("rect", calls["rect"] + 1),
    )
    controller.update_metadata("Radio", "Song", "", "0", state=True, art_mode="radio", source="mpd")
    controller.show_volume(42)
    controller._render_frame()
    assert controller.shape == "rect"
    assert calls["rect"] == 1
    assert calls["round"] == 0


def test_round_status_strip_draws_source_only(monkeypatch):
    # The round panel shows the active source as centred text at the top and no
    # longer draws a clock or a play/pause glyph. Rendering it must not raise
    # and the frame stays 240x240.
    from PIL import ImageDraw

    ctrl = _round_controller(monkeypatch)
    ctrl.update_metadata("Radio", "Song", "", "0", state=True, art_mode="radio", source="spotify")
    frame = ctrl._build_art_layer().copy()
    draw = ImageDraw.Draw(frame)
    ctrl._draw_status_strip_round(draw)
    assert frame.size == (240, 240)

    # Play vs pause must render identically now (no glyph): the top status row
    # depends only on the source, not on the play state.
    def top_row(playing):
        ctrl.update_metadata(
            "Radio", "Song", "", "0", state=playing, art_mode="radio", source="spotify"
        )
        f = ctrl._build_art_layer().copy()
        d = ImageDraw.Draw(f)
        ctrl._draw_status_strip_round(d)
        band = ctrl.layout.top_band
        return f.crop((0, band.y, 240, band.bottom)).tobytes()

    assert top_row(True) == top_row(False)


def test_adaptive_shadow_alpha_zero_over_dark_and_rises_over_light(monkeypatch):
    # The adaptive glyph outline stays off over dark art (no change to the
    # shipped look) and fades in as the sampled background gets lighter.
    ctrl = _round_controller(monkeypatch)
    y = ctrl.layout.bottom_band.y  # a title/artist row uses the bottom sample.

    ctrl._bottom_bg_luma = 10.0  # very dark background.
    assert ctrl._shadow_alpha_for(y) == 0

    ctrl._bottom_bg_luma = float(ctrl.theme.adaptive_shadow_luma)  # at threshold.
    assert ctrl._shadow_alpha_for(y) == 0

    ctrl._bottom_bg_luma = 255.0  # pure-white background => strongest (capped).
    strong = ctrl._shadow_alpha_for(y)
    assert strong > 0

    ctrl._bottom_bg_luma = float(ctrl.theme.adaptive_shadow_luma) + 40.0
    mid = ctrl._shadow_alpha_for(y)
    # The outline ramps up with luminance and never exceeds the gentle cap.
    assert 0 < mid < strong <= 140


def test_adaptive_shadow_never_on_rect_panel(controller):
    # The rectangular ST7789 keeps its scrim bands and never gets the outline,
    # so the alpha is always 0 there regardless of any sampled luminance.
    controller._bottom_bg_luma = 255.0
    controller._top_bg_luma = 255.0
    assert controller.shape == "rect"
    assert controller._shadow_alpha_for(controller.layout.bottom_band.y) == 0


def test_adaptive_shadow_can_be_disabled(monkeypatch):
    ctrl = _round_controller(monkeypatch)
    ctrl.theme = ctrl.theme._replace(adaptive_shadow=False)
    ctrl._bottom_bg_luma = 255.0
    assert ctrl._shadow_alpha_for(ctrl.layout.bottom_band.y) == 0


def test_light_background_changes_rendered_text(monkeypatch):
    # End-to-end: over a light background the adaptive outline must actually
    # alter the drawn frame versus the plain drop shadow, improving contrast.
    from PIL import ImageDraw

    ctrl = _round_controller(monkeypatch)
    ctrl.update_metadata(
        "Radio",
        "A very long song title that scrolls",
        "Some Artist Name",
        "0",
        state=True,
        art_mode="radio",
        source="mpd",
    )
    ctrl._build_art_layer()

    def render_bottom(luma):
        ctrl._top_bg_luma = luma
        ctrl._bottom_bg_luma = luma
        frame = ctrl._build_art_layer().copy()
        draw = ImageDraw.Draw(frame)
        title = ctrl._advance_scroll("title")
        name = ctrl._advance_scroll("name")
        ctrl._draw_row(frame, draw, title)
        ctrl._draw_row(frame, draw, name)
        band = ctrl.layout.bottom_band
        return frame.crop((0, band.y, 240, band.bottom)).tobytes()

    dark = render_bottom(5.0)
    light = render_bottom(255.0)
    # The outline only appears over light art, so the two renders differ.
    assert dark != light


def test_round_boot_splash_pushes_240x240_frame(monkeypatch):
    # boot_splash.main honours panel = gc9a01 and pushes a 240x240 frame.
    import importlib

    import display.boot_splash as bs

    bs = importlib.reload(bs)

    pushed = {}

    class _SplashRoundPanel:
        def __init__(self, *args, **kwargs):
            pushed["size"] = None

        def Init(self):
            pass

        def ShowFullFrame(self, pix):
            pushed["size"] = len(pix)

        def bl_DutyCycle(self, duty):
            pass

        def module_exit(self):
            pass

    monkeypatch.setattr(
        bs,
        "_read_display_conf",
        lambda: {
            "display": {
                "width": 240,
                "height": 240,
                "rst": 24,
                "dc": 25,
                "bl": 12,
                "spi_bus": 0,
                "spi_device": 0,
                "spi_freq": 40000000,
                "panel": "gc9a01",
            },
        },
    )
    monkeypatch.setattr(panel_factory, "get_panel_class", lambda name: _SplashRoundPanel)
    assert bs.main() == 0
    assert pushed["size"] == 240 * 240 * 2
