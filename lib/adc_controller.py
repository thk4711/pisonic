import logging
import math
import threading
import time
from typing import Any, Callable, Optional

from ads1115 import ADS1115
from appliance_watchdog import WorkerProgress
from input_filters import DebouncedInput

logger = logging.getLogger(__name__)

I2C_ADDRESS = 0x48

# Polling / debounce timing for the ADC input loop.
#
# Note on interrupt/edge-driven input: the volume knob, button ladder and power
# switch are all read as analog voltages through the ADS1115 over I2C, not via
# discrete GPIO lines. GPIO edge detection therefore cannot be used for these
# inputs, so the loop polls the ADC on a fixed cadence. The cadence and
# debounce windows are named here to keep the latency/debounce behaviour
# explicit and easy to tune.
ADC_POLL_INTERVAL = 0.05  # seconds between successive channel reads
SWITCH_DEBOUNCE = 0.05  # confirmation delay before accepting a switch change
BUTTON_DEBOUNCE = 0.05  # stable press/release qualification, never a blocking sleep
SNAPSHOT_INTERVAL = 0.2  # at most five diagnostics snapshots per second


class ADCController:
    """
    ADCController handles an ADS1115 ADC chip connected to a Raspberry Pi.
    It monitors and processes inputs from a volume knob, buttons, and a power switch.

    Attributes:
        ads (ADS1115): Instance of the ADS1115 ADC driver.
        switch_callback (function): Callback function invoked when the switch state changes.
        button_callback (function): Callback function invoked when a button press is detected.
        adc_thread (threading.Thread): Thread running the ADC handling loop.
    """

    def __init__(
        self,
        switch_callback: Callable[[int, bool], None],
        button_callback: Callable[[int], None],
        volume_callback: Optional[Callable[[Optional[float]], bool]] = None,
        i2c_address: int = I2C_ADDRESS,
        i2c_bus: int = 1,
        volume_min_input: float = 0.93,
        volume_max_input: float = 3282,
        button_min: float = 100,
        button_max: float = 3100,
        button_tolerance: float = 150,
        switch_threshold: float = 300,
        max_volume: int = 100,
        snapshot_callback: Optional[Callable[[dict], None]] = None,
        start_thread: bool = True,
        input_status_callback: Optional[Callable[[], dict]] = None,
    ) -> None:
        """
        Initializes the ADCController class.

        Args:
            switch_callback (function): Callback function for switch state changes.
            button_callback (function): Callback function for button presses.
            volume_callback (function, optional): Deliver calibrated 0..100
                float samples (None on faults) to a nonblocking input adapter.
                The adapter retains completion tickets; the ADC never writes ALSA.
            i2c_address (int): I2C address of the ADS1115. Defaults to 0x48.
            i2c_bus (int): Linux I2C bus number. Defaults to 1 (/dev/i2c-1).
            volume_min_input (float): Minimum ADC value (mV) for the volume knob,
                mapped to 0. Defaults to 0.93.
            volume_max_input (float): Maximum ADC value (mV) for the volume knob,
                mapped to 100. Defaults to 3282.
            button_min (float): Minimum ADC value (mV) of the button ladder.
                Defaults to 100.
            button_max (float): Maximum ADC value (mV) of the button ladder.
                Defaults to 3100.
            button_tolerance (float): Tolerance (mV) for button detection.
                Defaults to 150.
            max_volume (int): Configured logical ceiling, for diagnostics only.
                The player applies this cap once, independently of raw position.
        """
        self.ads = ADS1115(i2c_address=i2c_address, i2c_bus=i2c_bus)
        self.switch_callback = switch_callback
        self.button_callback = button_callback
        self.volume_callback = volume_callback
        self.input_status_callback = input_status_callback

        # Calibration constants (see radio.conf [adc]).
        self.volume_min_input = volume_min_input
        self.volume_max_input = volume_max_input
        self.button_min = button_min
        self.button_max = button_max
        self.button_tolerance = button_tolerance
        self.switch_threshold = switch_threshold
        # Diagnostics copy of the player's logical volume ceiling.
        self.max_volume = max(0, min(100, int(max_volume)))
        self.snapshot_callback = snapshot_callback
        self._last_snapshot_at = 0.0
        self._raw_values = {0: None, 1: None, 2: None, 3: None}
        self._faults: dict = {}
        self._switch_filter = DebouncedInput(SWITCH_DEBOUNCE)
        self._button_filter = DebouncedInput(BUTTON_DEBOUNCE)

        self.adc_thread: Optional[threading.Thread] = None
        self.progress = WorkerProgress()
        self._stop = threading.Event()
        if start_thread:
            self.start_monitoring()

    def start_monitoring(self) -> None:
        """Start the input loop once, after initial volume has been applied."""
        if self._stop.is_set() or (self.adc_thread is not None and self.adc_thread.is_alive()):
            return
        self.adc_thread = threading.Thread(target=self.handle_adc, daemon=True)
        self.adc_thread.start()

    def close(self, timeout: float = 2.0) -> bool:
        """Stop sampling; no callbacks are started after the loop has exited."""
        self._stop.set()
        if self.adc_thread is not None:
            self.adc_thread.join(timeout)
            return not self.adc_thread.is_alive()
        return True

    @staticmethod
    def map_value(
        input_value: float,
        min_input: float = 0.93,
        max_input: float = 3282,
        min_output: int = 0,
        max_output: int = 100,
    ) -> int:
        """
        Maps an input ADC value to a corresponding output range.

        Args:
            input_value (float): The input ADC value to be mapped.
            min_input (float): Minimum input value for normalization. Defaults to 0.93.
            max_input (float): Maximum input value for normalization. Defaults to 3282.
            min_output (int): Minimum value of the output range. Defaults to 0.
            max_output (int): Maximum value of the output range. Defaults to 100.

        Returns:
            int: Mapped output value in the specified range.
        """
        normalized_value = (input_value - min_input) / (max_input - min_input)
        mapped_value = normalized_value * (max_output - min_output) + min_output
        return int(mapped_value)

    def _read_channel(self, channel: int) -> float:
        value = self.ads.read_channel_mv(channel)
        if type(value) not in (int, float) or not math.isfinite(value):
            raise ValueError("ADC sample unavailable")
        if not hasattr(self, "_raw_values"):
            self._raw_values = {0: None, 1: None, 2: None, 3: None}
        self._raw_values[channel] = value
        return value

    def read_adc_volume(self, channel: int = 0) -> Optional[float]:
        """
        Reads the ADC value for the volume knob and maps it to a volume level.

        Args:
            channel (int): The ADC channel to read from. Defaults to 0.

        Returns:
            float: Calibrated position. Unavailable reads raise an exception.
        """
        value = self._read_channel(channel)
        return max(
            0,
            min(
                100,
                100.0
                * (value - self.volume_min_input)
                / (self.volume_max_input - self.volume_min_input),
            ),
        )

    def initialize_volume(self) -> Optional[int]:
        """Read the startup knob; the player must apply it before enabling audio."""
        try:
            volume = self.read_adc_volume()
        except Exception as exc:
            logger.error("Unable to read initial volume: %s", exc)
            return None
        if volume is None:
            return None
        return int(round(volume))

    def seed_inputs(self, volume: int, switch: bool) -> None:
        """Remember valid startup inputs without manufacturing a second event."""
        self._current_volume = volume
        self._current_switch = switch
        self._switch_filter.seed(int(switch))

    def read_adc_switch(self, channel: int = 2, threshold: Optional[float] = None) -> bool:
        """
        Reads the ADC value for the power switch and determines its state.

        Args:
            channel (int): The ADC channel to read from. Defaults to 2.
            threshold (int): Threshold value to determine the switch state. Defaults to 300.

        Returns:
            bool: True if the switch is active (below threshold), False otherwise.
        """
        value = self._read_channel(channel)
        if threshold is None:
            threshold = getattr(self, "switch_threshold", 300)
        return value <= threshold

    @staticmethod
    def find_button(
        value: float, min_val: float, max_val: float, tolerance: float
    ) -> Optional[int]:
        """
        Identifies which button is pressed based on the ADC value.

        Args:
            value (float): The ADC value to evaluate.
            min_val (float): The minimum ADC value corresponding to a button.
            max_val (float): The maximum ADC value corresponding to a button.
            tolerance (float): The tolerance range to identify button presses.

        Returns:
            int or None: The identified button number (1-6), or None if no button is detected.
        """
        categories = range(1, 7)
        step = (max_val - min_val) / 6
        for i in categories:
            central_value = min_val + step * (i - 0.5)
            lower_bound = central_value - tolerance
            upper_bound = central_value + tolerance
            if lower_bound <= value <= upper_bound:
                return i
        return None

    def read_adc_buttons(
        self,
        channel: int = 1,
        min_val: Optional[float] = None,
        max_val: Optional[float] = None,
        tolerance: Optional[float] = None,
    ) -> Optional[int]:
        """
        Reads the ADC value for the buttons and identifies which button is pressed.

        Args:
            channel (int): The ADC channel to read from. Defaults to 1.
            min_val (float): Minimum ADC value corresponding to the first button.
                Falls back to the configured ``button_min`` when None.
            max_val (float): Maximum ADC value corresponding to the last button.
                Falls back to the configured ``button_max`` when None.
            tolerance (float): Tolerance range to identify button presses.
                Falls back to the configured ``button_tolerance`` when None.

        Returns:
            int or None: The identified button number (1-6), or None if no button is detected.
        """
        if min_val is None:
            min_val = self.button_min
        if max_val is None:
            max_val = self.button_max
        if tolerance is None:
            tolerance = self.button_tolerance
        value = self._read_channel(channel)
        button = self.find_button(value, min_val, max_val, tolerance)
        # R8 pulls AIN1 high on release. Intermediate gaps between ladder
        # windows are not release: never rearm a held/bouncing button there.
        if button is None and value <= max_val:
            raise ValueError("Button ladder between valid bands")
        return button

    def _publish_snapshot(
        self, volume: Optional[float], switch: Optional[bool], button: Optional[int]
    ) -> None:
        callback = getattr(self, "snapshot_callback", None)
        now = time.monotonic()
        last_snapshot = getattr(self, "_last_snapshot_at", 0.0)
        if callback is None or now - last_snapshot < SNAPSHOT_INTERVAL:
            return
        self._last_snapshot_at = now
        try:
            try:
                unused = self._read_channel(3)
                getattr(self, "_faults", {}).pop("3", None)
            except Exception:
                unused = None
                if hasattr(self, "_faults"):
                    self._faults["3"] = "unavailable"
            raw_volume = self._raw_values[0]
            mapped = (
                None
                if raw_volume is None
                else max(
                    0,
                    min(
                        100,
                        self.map_value(raw_volume, self.volume_min_input, self.volume_max_input),
                    ),
                )
            )
            status_callback = getattr(self, "input_status_callback", None)
            status = status_callback() if status_callback else {}
            callback(
                {
                    "faults": dict(getattr(self, "_faults", {})),
                    "input_state": status,
                    "channels": {
                        "0": {
                            "name": "Volume",
                            "raw_mv": raw_volume,
                            "mapped_percent": mapped,
                            "applied_percent": status.get("volume"),
                            "sample_percent": volume,
                        },
                        "1": {"name": "Buttons", "raw_mv": self._raw_values[1], "button": button},
                        "2": {"name": "Power", "raw_mv": self._raw_values[2], "on": switch},
                        "3": {"name": "Unused", "raw_mv": unused},
                    },
                    "calibration": {
                        "volume_min_input": self.volume_min_input,
                        "volume_max_input": self.volume_max_input,
                        "button_min": self.button_min,
                        "button_max": self.button_max,
                        "button_tolerance": self.button_tolerance,
                        "switch_threshold": self.switch_threshold,
                        "max_volume": self.max_volume,
                    },
                }
            )
        except Exception as exc:
            logger.debug("Unable to publish ADC diagnostics: %s", exc)

    def handle_adc(self) -> None:
        """Sample every channel without debounce/backend sleeps; stop cooperatively."""
        while not self._stop.is_set():
            self.progress.working()
            started = time.monotonic()
            self.sample_once(started)
            self._stop.wait(max(0.0, ADC_POLL_INTERVAL - (time.monotonic() - started)))

    def sample_once(self, now: float) -> None:
        """One independently fault-isolated pass, exposed for fake-clock testing."""
        values: list[Any] = []
        for channel, reader in enumerate(
            (self.read_adc_volume, self.read_adc_buttons, self.read_adc_switch)
        ):
            try:
                value = reader()
                if channel != 1 and value is None:
                    raise ValueError("ADC sample unavailable")
                self._faults.pop(str(channel), None)
            except Exception:
                value = None
                self._faults[str(channel)] = "unavailable"
                self._raw_values[channel] = None
            values.append(value)
        volume, button, switch = values
        try:
            if self._switch_filter.sample(switch, now, valid=switch is not None):
                self.switch_callback(1, bool(switch))
            was_released = self._button_filter.value is None
            if self._button_filter.sample(button, now, valid="1" not in self._faults):
                if button is not None and was_released:
                    self.button_callback(button)
            # Every sample advances nonblocking ticket recovery, even if no knob
            # changed or volume sampling failed. The adapter handles coalescing.
            if self.volume_callback is not None:
                self.volume_callback(volume)
        except Exception:
            logger.exception("Input callback failed")
        self._publish_snapshot(volume, switch, button)
