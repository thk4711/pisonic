"""Hardware-independent intents and confirmed state for the player dispatcher.

The player's bounded dispatcher serializes these intents. This is an internal
contract, not the remote wire protocol. Command identity, sessions, retry caches,
and start deadlines are implemented separately in control_dispatcher.
"""

from dataclasses import dataclass, field, replace
from typing import Optional, Tuple, Union
from uuid import uuid4


@dataclass(frozen=True)
class VolumeIntent:
    level: int


@dataclass(frozen=True)
class AcquireVolumeIntent:
    owner: Tuple[str, str]
    generation: int
    previous: float
    position: float


@dataclass(frozen=True)
class OwnedVolumeIntent:
    owner: Tuple[str, str]
    token: str = field(repr=False)
    level: int


@dataclass(frozen=True)
class PowerIntent:
    on: bool


@dataclass(frozen=True)
class PresetIntent:
    index: int
    config_revision: Optional[str] = None


@dataclass(frozen=True)
class PlaybackIntent:
    action: str


@dataclass(frozen=True)
class SourceObservation:
    source_generation: int
    power_generation: int
    states: Tuple[Tuple[str, bool], ...]


ControlIntent = Union[
    VolumeIntent,
    AcquireVolumeIntent,
    OwnedVolumeIntent,
    PowerIntent,
    PresetIntent,
    PlaybackIntent,
    SourceObservation,
]


@dataclass(frozen=True)
class ControlResult:
    """Keep the existing v1 result projection independent of internal state."""

    ok: bool
    code: str
    message: str
    source: str = ""
    state: Optional["ControlState"] = None
    ownership_token: str = field(default="", repr=False)
    observed_source: Optional[str] = None
    observed_playing: Optional[bool] = None


@dataclass(frozen=True)
class ControlState:
    """Confirmed logical settings; observed playback remains a separate model.

    Volume is the capped logical setpoint, including in standby where the mixer
    is muted. Generations are scoped to one process instance. Successful explicit
    playback/selection invalidates observations even for a same-preset restart.
    """

    server_instance: str = field(default_factory=lambda: str(uuid4()))
    revision: int = 0
    volume_generation: int = 0
    power_generation: int = 0
    source_generation: int = 0
    volume: Optional[int] = None
    power: bool = False
    preset: Optional[int] = None
    volume_owner: Optional[Tuple[str, str]] = None
    volume_token: str = field(default="", repr=False)

    def with_owner(self, owner: Optional[Tuple[str, str]]) -> "ControlState":
        if owner == self.volume_owner:
            return self
        return replace(
            self,
            volume_owner=owner,
            volume_token=str(uuid4()) if owner else "",
            revision=self.revision + 1,
            volume_generation=self.volume_generation + 1,
        )

    def with_volume(self, level: int) -> "ControlState":
        if level == self.volume:
            return self
        return replace(
            self,
            volume=level,
            revision=self.revision + 1,
            volume_generation=self.volume_generation + 1,
        )

    def with_power(self, on: bool) -> "ControlState":
        if on == self.power:
            return self
        return replace(
            self,
            power=on,
            revision=self.revision + 1,
            power_generation=self.power_generation + 1,
        )

    def with_selection(self, preset: Optional[int] = None) -> "ControlState":
        return replace(
            self,
            preset=preset,
            revision=self.revision + 1,
            source_generation=self.source_generation + 1,
        )
