"""Pure confirmed-state transitions, independent of hardware and transport."""

from dataclasses import FrozenInstanceError

import pytest
from control_state import ControlState


def test_state_is_immutable_and_instance_scoped():
    state = ControlState()
    assert state.server_instance != ControlState().server_instance
    with pytest.raises(FrozenInstanceError):
        state.power = True


def test_volume_changes_do_not_invalidate_source_or_power_generations():
    state = ControlState()
    changed = state.with_volume(30)
    assert changed.volume == 30
    assert changed.volume_generation == changed.revision == 1
    assert changed.source_generation == changed.power_generation == 0
    assert changed.with_volume(30) is changed
    assert state.volume is None


def test_power_and_selection_leave_volume_generation_intact():
    state = ControlState().with_volume(25).with_power(True).with_selection(3)
    assert (state.revision, state.volume_generation, state.power_generation) == (3, 1, 1)
    assert state.with_power(True) is state
    restarted = state.with_selection(3)
    assert restarted.preset == 3
    assert restarted.source_generation == 2
    assert restarted.volume_generation == 1
    assert restarted.server_instance == state.server_instance
