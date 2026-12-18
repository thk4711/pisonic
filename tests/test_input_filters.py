import pytest
from input_filters import DebouncedInput, KnobFilter, qualified_crossing


def test_debounce_requires_stability_and_seeds_without_event():
    control = DebouncedInput()
    assert not control.sample(1, 0)
    assert not control.sample(0, 1)
    assert not control.sample(0, 2, valid=False)
    assert not control.sample(0, 3)
    assert control.sample(0, 3.1)
    assert not control.sample(0, 4)


@pytest.mark.parametrize(
    "target,start,end", [(0, 4, 0), (30, 70, 20), (60, 40, 60), (100, 80, 100)]
)
def test_crossing_between_samples_and_boundaries(target, start, end):
    assert qualified_crossing(start, end, target)
    knob = KnobFilter()
    knob.seed(start)
    crossing = None
    for _ in range(100):
        knob.sample(end)
        crossing = crossing or knob.pickup(target, target if target == 60 else 100)
    assert crossing is not None


def test_noise_cannot_qualify_pickup_or_quantized_changes():
    knob = KnobFilter()
    knob.seed(30)
    for sample in [30.2, 29.8, 30.1, 29.9] * 50:
        knob.sample(sample)
        assert knob.pickup(30, 100) is None
        assert knob.quantize(100) == 30


def test_slow_movement_accumulates_and_fault_reseeds():
    knob = KnobFilter()
    knob.seed(35)
    crossings = []
    for n in range(100):
        knob.sample(35 - n * 0.1)
        crossings.append(knob.pickup(30, 100))
    assert any(crossings)
    knob.sample(None)
    knob.sample(30)
    assert knob.pickup(30, 100) is None


def test_capped_position_can_reach_ceiling_without_rescaling():
    knob = KnobFilter()
    knob.seed(20)
    for _ in range(50):
        knob.sample(95)
    assert knob.pickup(60, 60) is not None
    assert knob.quantize(60) == 60
