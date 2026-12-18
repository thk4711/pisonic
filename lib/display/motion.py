"""Elapsed-time motion in the publisher's monotonic epoch; no render counters."""

from __future__ import annotations

import math
from dataclasses import dataclass, replace


@dataclass(frozen=True)
class Motion:
    """Bounce between 0 and -overflow, with optional dwell at each endpoint.

    ``phase`` is seconds into the cycle at ``started_at``. Left is the initial
    direction; ``right`` starts at the opposite endpoint. Pause windows use
    publisher timestamps, not receiver uptime.
    Completed windows are folded into ``paused_seconds`` so storage is bounded.
    """

    started_at: float
    pixels_per_second: float
    overflow: int
    phase: float = 0.0
    dwell: float = 0.0
    paused_seconds: float = 0.0
    pause_at: float = 0.0
    resume_at: float = 0.0
    direction: str = "left"

    def __post_init__(self) -> None:
        values = (
            self.started_at,
            self.pixels_per_second,
            self.phase,
            self.dwell,
            self.paused_seconds,
            self.pause_at,
            self.resume_at,
        )
        if not all(math.isfinite(value) for value in values):
            raise ValueError("Motion times and speed must be finite")
        if min(self.pixels_per_second, self.overflow, self.dwell, self.paused_seconds) < 0:
            raise ValueError("Motion distances, speed and durations must be nonnegative")
        if self.resume_at < self.pause_at:
            raise ValueError("Resume must not precede pause")
        if self.direction not in ("left", "right"):
            raise ValueError("Direction must be left or right")

    def elapsed(self, now: float) -> float:
        stopped = max(0.0, min(now, self.resume_at) - max(self.started_at, self.pause_at))
        return max(0.0, now - self.started_at - self.paused_seconds - stopped)

    def pause(self, now: float, until: float) -> Motion:
        """Extend an active pause or retain its elapsed duration before a new one."""
        if until <= now:
            return self
        if self.pause_at <= now < self.resume_at:
            return replace(self, resume_at=max(self.resume_at, until))
        completed = max(0.0, self.resume_at - max(self.started_at, self.pause_at))
        return replace(
            self,
            paused_seconds=self.paused_seconds + completed,
            pause_at=now,
            resume_at=until,
        )


def position_at(motion: Motion, now: float) -> float:
    """Pure continuous position, bounded even after arbitrarily skipped frames."""
    if motion.overflow == 0 or motion.pixels_per_second == 0:
        return 0.0
    travel = motion.overflow / motion.pixels_per_second
    leg = travel + motion.dwell
    phase = motion.elapsed(now) + motion.phase
    if motion.direction == "right":
        phase += leg
    phase %= 2.0 * leg
    if phase <= motion.dwell:
        return 0.0
    if phase < leg:
        return -(phase - motion.dwell) * motion.pixels_per_second
    if phase <= leg + motion.dwell:
        return -float(motion.overflow)
    return min(0.0, -motion.overflow + (phase - leg - motion.dwell) * motion.pixels_per_second)


def fade_at(started_at: float, until: float, now: float) -> float:
    """Replay never rearms a fade; zero duration means the destination is ready."""
    if until <= started_at:
        return 1.0
    return max(0.0, min(1.0, (now - started_at) / (until - started_at)))
