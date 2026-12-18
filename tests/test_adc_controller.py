"""Tests for ADCController in lib/adc_controller.py.

The ``ads1115`` driver and ``alsaaudio`` are stubbed in conftest.py.
``ADCController.__init__`` opens hardware and starts a polling thread, so these
tests either call the static/pure methods directly or build an instance with
``__new__`` and inject a mock ADC — no hardware and no background thread.
"""

import threading
from unittest import mock

from adc_controller import ADCController


class TestMapValue:
    def test_min_input_maps_to_zero(self):
        assert ADCController.map_value(0.93, min_input=0.93, max_input=3282) == 0

    def test_max_input_maps_to_hundred(self):
        assert ADCController.map_value(3282, min_input=0.93, max_input=3282) == 100

    def test_midpoint_maps_to_about_fifty(self):
        # The numeric midpoint normalises to ~0.4999 (min_input is 0.93, not
        # 0), and map_value truncates via int(), so the result is 49.
        mid = (0.93 + 3282) / 2
        assert ADCController.map_value(mid, min_input=0.93, max_input=3282) == 49

    def test_result_is_int(self):
        assert isinstance(ADCController.map_value(1500), int)


class TestFindButton:
    # With min=100, max=3100 there are 6 evenly spaced buckets. The central
    # value of bucket i (1..6) is min + step*(i-0.5), step = (max-min)/6 = 500.
    # Centres: 350, 850, 1350, 1850, 2350, 2850.
    def test_each_bucket_centre(self):
        centres = {1: 350, 2: 850, 3: 1350, 4: 1850, 5: 2350, 6: 2850}
        for expected, value in centres.items():
            assert ADCController.find_button(value, 100, 3100, 150) == expected

    def test_within_tolerance(self):
        # 350 +/- 150 still resolves to button 1.
        assert ADCController.find_button(480, 100, 3100, 150) == 1

    def test_gap_between_buttons_returns_none(self):
        # Between bucket 1 (<=500) and bucket 2 (>=700): 600 is outside both.
        assert ADCController.find_button(600, 100, 3100, 150) is None

    def test_out_of_range_returns_none(self):
        assert ADCController.find_button(0, 100, 3100, 150) is None


def _controller_with_mock_ads(read_value):
    ctrl = ADCController.__new__(ADCController)
    ctrl._stop = threading.Event()
    ctrl.ads = mock.Mock()
    ctrl.ads.read_channel_mv.return_value = read_value
    ctrl.volume_min_input = 0.93
    ctrl.volume_max_input = 3282
    ctrl.button_min = 100
    ctrl.button_max = 3100
    ctrl.button_tolerance = 150
    return ctrl


class TestReadAdcVolume:
    def test_maps_reading_to_volume(self):
        ctrl = _controller_with_mock_ads(3282)
        assert ctrl.read_adc_volume() == 100

    def test_zero_reading_is_valid_minimum_volume(self):
        ctrl = _controller_with_mock_ads(0)
        assert ctrl.read_adc_volume() == 0

    def test_initial_volume_reads_zero_without_writing_mixer(self):
        ctrl = _controller_with_mock_ads(0)
        ctrl.max_volume = 80
        ctrl.alsa_controller = mock.Mock()
        assert ctrl.initialize_volume() == 0
        ctrl.alsa_controller.set_volume.assert_not_called()

    def test_initial_volume_failure_is_unavailable(self):
        ctrl = _controller_with_mock_ads(0)
        ctrl.ads.read_channel_mv.side_effect = OSError("I2C offline")
        assert ctrl.initialize_volume() is None


class TestMonitoringLifecycle:
    def test_close_prevents_sampling_and_restart(self):
        ctrl = ADCController.__new__(ADCController)
        ctrl._stop = threading.Event()
        ctrl.adc_thread = None
        ctrl.read_adc_volume = mock.Mock()
        assert ctrl.close()
        ctrl.handle_adc()
        ctrl.start_monitoring()
        ctrl.read_adc_volume.assert_not_called()
        assert ctrl.adc_thread is None

    def test_start_monitoring_is_idempotent(self):
        ctrl = ADCController.__new__(ADCController)
        ctrl._stop = threading.Event()
        ctrl.adc_thread = mock.Mock()
        ctrl.adc_thread.is_alive.return_value = True
        ctrl.start_monitoring()
        ctrl.adc_thread.start.assert_not_called()


class TestReadAdcSwitch:
    def test_below_threshold_is_active(self):
        ctrl = _controller_with_mock_ads(100)
        assert ctrl.read_adc_switch() is True

    def test_above_threshold_is_inactive(self):
        ctrl = _controller_with_mock_ads(3000)
        assert ctrl.read_adc_switch() is False

    def test_uses_configured_threshold(self):
        ctrl = _controller_with_mock_ads(450)
        ctrl.switch_threshold = 500
        assert ctrl.read_adc_switch() is True


class TestReadAdcButtons:
    def test_uses_configured_calibration(self):
        ctrl = _controller_with_mock_ads(350)  # centre of bucket 1
        assert ctrl.read_adc_buttons() == 1


class TestDiagnosticsSnapshot:
    def test_snapshot_contains_raw_and_interpreted_channels(self):
        ctrl = _controller_with_mock_ads(0)
        ctrl.snapshot_callback = mock.Mock()
        ctrl._last_snapshot_at = 0
        ctrl._raw_values = {0: 1641, 1: 850, 2: 100, 3: None}
        ctrl.max_volume = 80
        ctrl.switch_threshold = 300
        ctrl.ads.read_channel_mv.return_value = 222
        ctrl._publish_snapshot(49, True, 2)
        snapshot = ctrl.snapshot_callback.call_args.args[0]
        assert snapshot["channels"]["0"]["raw_mv"] == 1641
        assert snapshot["channels"]["1"]["button"] == 2
        assert snapshot["channels"]["2"]["on"] is True
        assert snapshot["channels"]["3"]["raw_mv"] == 222
        assert snapshot["calibration"]["switch_threshold"] == 300


import pytest


class TestVolumeCallback:
    def _harness(self, callback):
        ctrl = ADCController(mock.Mock(), mock.Mock(), callback, start_thread=False)
        ctrl.alsa_controller = mock.Mock()
        ctrl.read_adc_volume = mock.Mock(return_value=40)
        ctrl.read_adc_switch = mock.Mock(return_value=False)
        ctrl.read_adc_buttons = mock.Mock(return_value=None)
        return ctrl

    def test_every_sample_reaches_nonblocking_adapter_without_mixer_write(self):
        callback = mock.Mock()
        ctrl = self._harness(callback)
        ctrl.read_adc_volume = mock.Mock(return_value=55)
        ctrl.sample_once(0)
        ctrl.sample_once(0.1)
        ctrl.alsa_controller.set_volume.assert_not_called()
        assert callback.call_args_list == [mock.call(55), mock.call(55)]

    def test_callback_error_does_not_break_input_loop(self):
        ctrl = self._harness(mock.Mock(side_effect=RuntimeError("display down")))
        ctrl.sample_once(0)
        ctrl.sample_once(1)
        ctrl.alsa_controller.set_volume.assert_not_called()
        assert ctrl.volume_callback.call_count == 2

    def test_volume_cap_is_applied_by_player_not_input_adapter(self):
        ctrl = self._harness(mock.Mock())
        ctrl.max_volume = 70
        ctrl.read_adc_volume = mock.Mock(return_value=95)
        ctrl.sample_once(0)
        ctrl.volume_callback.assert_called_with(95)
        ctrl.alsa_controller.set_volume.assert_not_called()

    def test_seeded_startup_switch_does_not_send_duplicate_events(self):
        ctrl = self._harness(mock.Mock())
        ctrl.seed_inputs(40, True)
        ctrl.read_adc_switch = mock.Mock(return_value=True)
        ctrl.sample_once(0)
        ctrl.sample_once(1)
        ctrl.switch_callback.assert_not_called()

    def test_button_release_repeat_and_fault_gap(self):
        ctrl = self._harness(mock.Mock())
        ctrl.sample_once(0)
        ctrl.read_adc_buttons.return_value = 2
        ctrl.sample_once(1)
        ctrl.sample_once(1.1)
        ctrl.sample_once(2)
        ctrl.read_adc_buttons.side_effect = OSError()
        ctrl.sample_once(3)
        ctrl.read_adc_buttons.side_effect = None
        ctrl.sample_once(4)
        ctrl.sample_once(5)
        assert ctrl.button_callback.call_args_list == [mock.call(2)]
        ctrl.read_adc_buttons.return_value = None
        ctrl.sample_once(6)
        ctrl.sample_once(6.1)
        ctrl.read_adc_buttons.return_value = 2
        ctrl.sample_once(7)
        ctrl.sample_once(7.1)
        assert ctrl.button_callback.call_args_list == [mock.call(2), mock.call(2)]

    def test_faulty_switch_is_not_off_and_other_channels_continue(self):
        ctrl = self._harness(mock.Mock())
        ctrl.seed_inputs(40, True)
        ctrl.read_adc_switch.side_effect = OSError()
        ctrl.sample_once(0)
        ctrl.sample_once(1)
        ctrl.switch_callback.assert_not_called()
        assert ctrl._faults == {"2": "unavailable"}
        assert ctrl.volume_callback.call_count == 2

    def test_loop_uses_cooperative_wait(self):
        ctrl = self._harness(mock.Mock())
        ctrl._stop.wait = mock.Mock(side_effect=lambda _delay: ctrl._stop.set())
        ctrl.handle_adc()
        ctrl._stop.wait.assert_called_once()
        assert ctrl.volume_callback.call_count == 1


@pytest.mark.parametrize("value", [None, float("nan"), float("inf"), True])
def test_invalid_adc_values_are_unavailable(value):
    ctrl = _controller_with_mock_ads(value)
    with pytest.raises(ValueError):
        ctrl.read_adc_switch()


def test_volume_retains_fractional_calibration():
    ctrl = _controller_with_mock_ads(1641)
    value = ctrl.read_adc_volume()
    assert 49 < value < 50
    assert type(value) is float


def test_button_gap_is_not_a_release_but_pullup_is():
    ctrl = _controller_with_mock_ads(600)
    with pytest.raises(ValueError):
        ctrl.read_adc_buttons()
    ctrl.ads.read_channel_mv.return_value = 3300
    assert ctrl.read_adc_buttons() is None


def test_ladder_band_change_without_release_is_not_another_press():
    ctrl = TestVolumeCallback()._harness(mock.Mock())
    for now, value in [(0, None), (1, 1), (1.1, 1), (2, 2), (2.1, 2), (3, 1), (3.1, 1)]:
        ctrl.read_adc_buttons.return_value = value
        ctrl.sample_once(now)
    assert ctrl.button_callback.call_args_list == [mock.call(1)]


def test_complete_adc_failure_still_publishes_fault_diagnostics():
    callback = mock.Mock()
    ctrl = ADCController(mock.Mock(), mock.Mock(), start_thread=False, snapshot_callback=callback)
    ctrl.ads = mock.Mock()
    ctrl.ads.read_channel_mv.side_effect = OSError("offline")
    ctrl.sample_once(0)
    data = callback.call_args.args[0]
    assert data["faults"] == {str(index): "unavailable" for index in range(4)}
    assert data["channels"]["2"]["on"] is None
    ctrl.switch_callback.assert_not_called()
