"""Pure, monotonic input filters. Thresholds are provisional host-tested defaults."""

from __future__ import annotations

import math
from typing import Optional


class DebouncedInput:
    """Unavailable samples break qualification, not the remembered stable state."""

    def __init__(self, delay: float = 0.05) -> None:
        self.delay = delay
        self.seeded = False
        self.value: Optional[int] = None
        self.candidate: Optional[int] = None
        self.since: Optional[float] = None

    def seed(self, value: Optional[int]) -> None:
        self.seeded = True
        self.value = self.candidate = value
        self.since = None

    def sample(self, value: Optional[int], now: float, *, valid: bool = True) -> bool:
        if not valid:
            self.since = None
            return False
        if not self.seeded:
            self.seed(value)
            return False
        if self.since is None or value != self.candidate:
            self.candidate, self.since = value, now
        if value != self.value and now - self.since >= self.delay:
            self.value = value
            return True
        return False


def qualified_crossing(previous: float, position: float, target: float) -> bool:
    """A fresh movement of >=1 point must cross or approach within one point."""
    return abs(position - previous) >= 1.0 and (
        min(previous, position) <= target <= max(previous, position)
        or abs(position - target) <= 1.0
    )


class KnobFilter:
    """EMA + movement anchor + Schmitt quantization; no hardware or ownership I/O."""

    def __init__(self) -> None:
        self.position: Optional[float] = None
        self.anchor: Optional[float] = None
        self.level: Optional[int] = None

    def seed(self, position: float) -> None:
        self.position = self.anchor = position
        self.level = int(round(position))

    def sample(self, raw: Optional[float]) -> Optional[float]:
        if raw is None or not math.isfinite(raw) or not 0 <= raw <= 100:
            self.position = self.anchor = None
            self.level = None
            return None
        if self.position is None:
            self.seed(raw)
        else:
            self.position += 0.35 * (raw - self.position)
        return self.position

    def pickup(self, target: float, ceiling: int) -> Optional[tuple[float, float]]:
        if self.position is None or self.anchor is None:
            return None
        # Physical movement remains qualified even on the capped plateau.
        if abs(self.position - self.anchor) < 1.0:
            return None
        previous, current = min(self.anchor, ceiling), min(self.position, ceiling)
        if qualified_crossing(previous, current, target):
            return previous, current
        # Keep the anchor for slow accumulated movement, but reset on reversal.
        if abs(current - target) > abs(previous - target):
            self.anchor = self.position
        return None

    def quantize(self, ceiling: int) -> Optional[int]:
        if self.position is None:
            return None
        value = min(self.position, ceiling)
        if self.level is None or abs(value - self.level) >= 1.0:
            self.level = min(ceiling, max(0, int(round(value))))
        return min(self.level, ceiling)
