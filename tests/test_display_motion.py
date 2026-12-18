"""Fake-time trajectories shared by local and future remote renderers."""

from dataclasses import replace

import pytest
from display.motion import Motion, fade_at, position_at


@pytest.mark.parametrize("fps", [10, 20, 30, 60])
def test_trajectory_is_independent_of_calls_and_frame_skipping(fps):
    motion = Motion(100.0, 16.0, 64)
    sampled = {}
    for frame in range(fps * 20 + 1):
        now = 100.0 + frame / fps
        position = position_at(motion, now)
        assert -64 <= position <= 0
        if frame % fps == 0:
            sampled[frame // fps] = position
    assert sampled == {second: position_at(motion, 100.0 + second) for second in range(21)}
    assert [sampled[second] for second in range(9)] == [0, -16, -32, -48, -64, -48, -32, -16, 0]
    assert position_at(motion, 1_000_100.0) == 0


def test_phase_dwell_and_static_overflow_rules():
    motion = Motion(0, 10, 20, dwell=1)
    assert [position_at(motion, second) for second in range(7)] == [0, 0, -10, -20, -20, -10, 0]
    assert position_at(replace(motion, phase=4), 1) == -10
    assert position_at(replace(motion, direction="right"), 0) == -20
    assert position_at(replace(motion, direction="right"), 2) == -10
    assert position_at(replace(motion, overflow=0), 10) == 0
    assert position_at(replace(motion, pixels_per_second=0), 10) == 0
    assert position_at(motion, -10) == 0


def test_pause_extension_and_completed_windows_do_not_depend_on_sampling():
    motion = Motion(0, 10, 100).pause(2, 4).pause(3, 5)
    assert motion.pause_at == 2
    assert motion.resume_at == 5
    assert [position_at(motion, time) for time in (2, 3, 4, 5, 6)] == [-20, -20, -20, -20, -30]
    again = motion.pause(7, 9)
    assert again.paused_seconds == 3
    assert position_at(again, 10) == -50
    assert again.pause(10, 10) is again


def test_new_text_during_osd_starts_at_zero_until_resume():
    motion = Motion(3, 10, 100).pause(3, 5)
    assert position_at(motion, 4) == 0
    assert position_at(motion, 6) == -10


@pytest.mark.parametrize(
    "change",
    [
        {"pixels_per_second": -1},
        {"overflow": -1},
        {"dwell": -1},
        {"phase": float("nan")},
        {"started_at": float("inf")},
        {"pause_at": 2, "resume_at": 1},
    ],
)
def test_invalid_motion_rejected(change):
    with pytest.raises(ValueError):
        replace(Motion(0, 10, 20), **change)


def test_fade_is_bounded_and_replay_does_not_restart_it():
    assert [fade_at(2, 4, now) for now in (0, 2, 3, 4, 100)] == [0, 0, 0.5, 1, 1]
    assert fade_at(2, 2, 2) == 1


def test_invalid_direction():
    with pytest.raises(ValueError):
        Motion(0, 10, 20, direction="down")
