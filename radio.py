#!/usr/bin/python3
"""Entry point and top-level orchestration for PiSonic.

This module wires the individual building blocks together into the
:class:`RadioController`: the playback backends (MPD internet radio, AirPlay,
Spotify Connect, Bluetooth, and USB Audio), the SPI display, and the
ADS1115-based analog inputs (volume
knob, preset buttons and the power switch). It also owns the amplifier GPIO and
the background metadata/play-state loop.
"""

import logging
import os
import signal
import sys
import threading
from time import monotonic
from typing import Any, Dict, List, Optional

# Handle --version as early as possible, before importing hardware-only modules
# (RPi.GPIO etc.) so it works on any host. Resolve the version from the bundled
# lib/ package, which is the single source of truth (lib/_version.py).
if __name__ == "__main__" and any(a in ("--version", "-V") for a in sys.argv[1:]):
    _lib = os.path.join(os.path.dirname(os.path.abspath(__file__)), "lib")
    if _lib not in sys.path:
        sys.path.insert(0, _lib)
    from _version import __version__ as _v

    print(f"pisonic {_v}")
    raise SystemExit(0)

import RPi.GPIO as GPIO


def _resolve_log_level(default: int = logging.ERROR) -> int:
    """Resolve the logging level from the ``RADIO_LOG_LEVEL`` env var.

    Accepts standard level names (DEBUG, INFO, WARNING, ERROR, CRITICAL) or a
    numeric level. Falls back to ``default`` when unset or invalid.
    """
    raw = os.environ.get("RADIO_LOG_LEVEL")
    if not raw:
        return default
    raw = raw.strip()
    if raw.isdigit():
        return int(raw)
    return getattr(logging, raw.upper(), default)


# Configure logging. Level is driven by the RADIO_LOG_LEVEL env var (default
# ERROR) and may additionally be overridden by a ``[logging] level`` entry in
# radio.conf when the env var is not set (applied once the config is loaded).
logging.basicConfig(level=_resolve_log_level())
logger = logging.getLogger(__name__)

# Startup-progress milestones are logged at INFO on a dedicated logger that is
# not gated by the (default ERROR) app level, so boot progress stays visible on
# the console exactly like the previous print() calls, without lowering the
# level for the rest of the application.
_startup_logger = logging.getLogger("radio.startup")
_startup_logger.setLevel(logging.INFO)

# GPIO setup
GPIO.setmode(GPIO.BCM)

# Add the bundled 'lib' directory to sys.path. Resolve it relative to this
# file instead of the current working directory so both of these work:
#   cd /opt/pisonic && python3 radio.py
#   python3 /opt/pisonic/radio.py
file_location = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(file_location, "lib"))

from appliance_watchdog import ApplianceWatchdog, WorkerProgress, configure_diagnostics

if __name__ == "__main__":
    configure_diagnostics()

# Import music controller
import math
from dataclasses import replace

from adc_controller import ADCController
from adc_snapshot import resolve_adc_status_file, write_adc_snapshot
from airplay_service.airplay_service import AirplayService
from alsa_controller import ALSAController
from bluetooth_service.bluetooth_service import BluetoothService
from control_dispatcher import ControlCommand, ControlDispatcher
from control_state import (
    AcquireVolumeIntent,
    ControlIntent,
    ControlResult,
    ControlState,
    OwnedVolumeIntent,
    PlaybackIntent,
    PowerIntent,
    PresetIntent,
    SourceObservation,
    VolumeIntent,
)

# Import other custom modules
from display.display_control import DisplayController
from input_filters import qualified_crossing
from local_inputs import LOCAL_OWNER, LocalInputs
from mpd_service.mpd_service import MPDService
from music_source import MusicSource
from online_artwork import OnlineArtworkResolver
from playback_control_server import PlaybackControlServer
from remote_control import RemoteControl, project_state
from remote_publication import Publication, invalidate
from spotify_service.spotify_service import SpotifyService
from status_snapshot import (
    artwork_descriptor,
    build_snapshot,
    resolve_status_file,
    write_snapshot,
)
from usb_audio_service.usb_audio_service import USBAudioService
from utilities import MANAGED_CONFIG_DIR, UtilityLibrary

from radio_web import artwork_store, audio_hardware_store, equalizer_store

utility = UtilityLibrary()

# Preserve the import used by existing playback callers.
PlaybackResult = ControlResult


def _build_online_artwork_resolver(
    source_flags: Dict[str, bool],
) -> Optional[OnlineArtworkResolver]:
    """Construct the network worker only after an explicit Bluetooth opt-in."""
    if not source_flags.get("bluetooth", True):
        return None
    if artwork_store.load_artwork().get("enabled") != "true":
        return None
    try:
        return OnlineArtworkResolver()
    except Exception as exc:
        logger.error("Online artwork disabled after resolver startup failed: %s", exc)
        return None


class RadioController:
    """
    Main controller class for managing radio services, display, and GPIO interactions.

    Attributes:
        config (dict): Configuration settings loaded from the config file.
        AMP_PIN (Optional[int]): BCM GPIO pin for the amplifier control, or
            ``None`` for a sound card with no power amp to switch.
        METADATA_UPDATE_INTERVAL (int): Interval in seconds for metadata updates.
        MIXER_NAME (str): Audio mixer name owned by the player.
        services (list): List of available services and their states.
        active_service (object): The currently active service object.
        power_switch (bool): Effective logical power, not a raw ADC reading.
    """

    def __init__(self) -> None:
        """
        Initialize the RadioController with configuration and set up components.
        """
        _startup_logger.info("Starting up")
        file_location = os.path.dirname(os.path.abspath(__file__))
        self.config: Dict[str, Any] = utility.read_config_layered(
            f"{file_location}/radio.conf",
            os.path.join(MANAGED_CONFIG_DIR, "device.ini"),
        )
        # Layer the web-UI managed audio override on top
        # of radio.conf as well. It carries the ALSA mixer name and a maximum
        # output-volume cap; a missing file/key means "use the shipped default"
        # so a fresh image is unchanged. Applied on restart, like every managed
        # override.
        audio_override = os.path.join(MANAGED_CONFIG_DIR, "audio.ini")
        if os.path.isfile(audio_override):
            for section, values in utility.read_config(audio_override).items():
                self.config.setdefault(section, {}).update(values)
        adc_override = os.path.join(MANAGED_CONFIG_DIR, "adc.ini")
        if os.path.isfile(adc_override):
            for section, values in utility.read_config(adc_override).items():
                self.config.setdefault(section, {}).update(values)

        self._state_lock = threading.RLock()
        self.control_state = ControlState()
        self.power_switch = False
        self._control_server: Optional[PlaybackControlServer] = None
        # Music-source feature flags. Managed by the web
        # UI at /etc/radio/sources.ini; a missing file/key means "enabled" so a
        # fresh image behaves exactly as before. Disabled sources are neither
        # constructed/launched nor added to self.services, so they disappear
        # from both the "Enabled" and "Running" views.
        self.source_flags: Dict[str, bool] = self._load_source_flags(file_location)
        # Arm liveness before any optional backend is initialized.
        self._heartbeat_file = self._resolve_heartbeat_file()
        self._touch_heartbeat()
        # Resolve the read-only status-snapshot path the web UI reads.
        # Best-effort only: any write failure
        # degrades to a silent no-op and must never disturb the metadata loop.
        self._status_file = self._resolve_status_file()
        self._adc_status_file = resolve_adc_status_file(
            self.config, os.environ.get("RADIO_ADC_STATUS_FILE")
        )

        # Apply an optional log level from radio.conf, but only when the
        # RADIO_LOG_LEVEL env var did not already set one (env var wins).
        if not os.environ.get("RADIO_LOG_LEVEL"):
            conf_level = self.config.get("logging", {}).get("level")
            if conf_level:
                logging.getLogger().setLevel(
                    getattr(logging, str(conf_level).upper(), logging.ERROR)
                )

        # Constants from config file
        profile = audio_hardware_store.PROFILES[audio_hardware_store.load_profile()]
        self.AMP_PIN: Optional[int] = profile.amp_gpio
        self.METADATA_UPDATE_INTERVAL: int = self.config["metadata"]["update_interval"]
        self.MIXER_NAME: str = profile.knob_mixer

        # Setup amplifier GPIO — only when the selected sound card has a power
        # amp to switch. A card with no amp (e.g. the built-in headphone jack)
        # resolves AMP_PIN to None and drives no GPIO.
        if self.AMP_PIN is not None:
            GPIO.setup(self.AMP_PIN, GPIO.OUT)
            GPIO.output(self.AMP_PIN, False)

        # Initialize components. Each source object is always constructed so
        # the attribute exists; disabled sources simply do not launch their
        # backend, are left off self.services (so they never appear as Running),
        # and their init scripts no-op.
        _startup_logger.info("Loading MPD")
        self.mpd = MPDService()
        _startup_logger.info("Loading AIRPLAY")
        self.airplay = AirplayService(
            start_binary=self.source_flags.get("airplay", True),
            pipe_path=self.config["airplay"]["pipe_path"],
            inhibit_file=self.config.get("airplay", {}).get(
                "inhibit_file", "/run/airplay-inhibited"
            ),
        )
        _startup_logger.info("Loading SPOTIFY")
        self.spotify = SpotifyService(
            host=self.config["spotify"]["host"],
            port=self.config["spotify"]["port"],
            start_binary=self.source_flags.get("spotify", True),
        )
        _startup_logger.info("Loading USB AUDIO")
        usb_conf = self.config.get("usb_audio", {})
        self.usb_audio = USBAudioService(
            card=usb_conf.get("card", "UAC1Gadget"),
            inhibit_file=usb_conf.get("inhibit_file", "/run/usb-audio-inhibited"),
        )
        _startup_logger.info("Loading BLUETOOTH")
        self.bluetooth = BluetoothService(
            service=self.config.get("bluetooth", {}).get("dbus_service", "org.bluez"),
            artwork_resolver=_build_online_artwork_resolver(self.source_flags),
        )
        self.display = DisplayController()
        adc_conf = self.config["adc"]
        # Optional maximum-volume cap from the managed audio override.
        # Absent -> 100 (uncapped), matching today.
        try:
            max_volume = int(str(self.config.get("volume", {}).get("max", 100)))
        except TypeError, ValueError:
            max_volume = 100
        max_volume = max(0, min(100, max_volume))
        self.max_volume = max_volume
        self.alsa_controller = ALSAController(
            mixer_name=self.MIXER_NAME, mixer_max_percent=profile.mixer_max_percent
        )
        self.adc_controller = ADCController(
            switch_callback=lambda _number, on: self._local_inputs.edge(PowerIntent(on)),
            button_callback=lambda index: self._local_inputs.edge(PresetIntent(index)),
            volume_callback=self._sample_local_volume,
            i2c_address=int(str(adc_conf["i2c_address"]), 0),
            i2c_bus=int(str(adc_conf.get("i2c_bus", 1)), 0),
            volume_min_input=float(adc_conf["volume_min_input"]),
            volume_max_input=float(adc_conf["volume_max_input"]),
            button_min=float(adc_conf["button_min"]),
            button_max=float(adc_conf["button_max"]),
            button_tolerance=float(adc_conf["button_tolerance"]),
            switch_threshold=float(adc_conf.get("switch_threshold", 300)),
            max_volume=max_volume,
            snapshot_callback=self._write_adc_snapshot,
            start_thread=False,
            input_status_callback=self._input_diagnostics,
        )

        # Define service states. Only enabled sources join the arbitration list
        # and the published status snapshot; a disabled source is therefore
        # neither Enabled nor Running. ``internet_radio``
        # is the user-facing name for MPD.
        candidate_services: List[Dict[str, Any]] = [
            {"name": "airplay", "service": self.airplay, "flag": "airplay"},
            {"name": "usb", "service": self.usb_audio, "flag": "usb_audio"},
            {"name": "mpd", "service": self.mpd, "flag": "internet_radio"},
            {"name": "spotify", "service": self.spotify, "flag": "spotify"},
            {"name": "bluetooth", "service": self.bluetooth, "flag": "bluetooth"},
        ]
        self.services: List[Dict[str, Any]] = [
            {"name": item["name"], "service": item["service"], "state": False}
            for item in candidate_services
            if self.source_flags.get(item["flag"], True)
        ]

        # Default active source: MPD when enabled, else the first enabled
        # source, else MPD (so the attribute is always a valid MusicSource even
        # if every source was disabled — an unusual, self-inflicted state).
        if self.source_flags.get("internet_radio", True):
            self.active_service: MusicSource = self.mpd
        elif self.services:
            self.active_service = self.services[0]["service"]
        else:
            self.active_service = self.mpd

        # The independent appliance monitor feeds only while every essential
        # worker is healthy. S90radio's supervisor restarts a stale/missing app
        # without killing itself or unrelated Python services.
        #
        # Resolution order: RADIO_HEARTBEAT_FILE env var (set by S90radio) wins,
        # then radio.conf [watchdog] heartbeat_file, else a sensible tmpfs
        # default. Disable entirely with [watchdog] enabled = false or by
        # setting RADIO_HEARTBEAT_FILE to an empty string. Any write failure
        # degrades the feature to a silent no-op — it must never break the app
        # or the (Pi-less) test runs.
        _startup_logger.info("Init done")
        self._initialize_controls()

    def _initialize_controls(self) -> None:
        """Start the sole control writer only after its collaborators exist."""
        self._stop = threading.Event()
        self._metadata_changed = threading.Event()
        self._metadata_thread: Optional[threading.Thread] = None
        self._metadata_progress = WorkerProgress()
        self._health: Optional[ApplianceWatchdog] = None
        self._dispatcher = ControlDispatcher(
            self._apply_control,
            self.control_state.server_instance,
            snapshot=self._capture_control_result,
        )
        self._local_inputs = LocalInputs(self._dispatcher, self._control_snapshot, self.max_volume)
        self._remote = RemoteControl(
            self, enabled=getattr(self, "config", {}).get("remote", {}).get("enabled") is True
        )
        self._publication: Optional[Publication] = None
        if self._remote.enabled:
            try:
                self._publication = Publication()
                self.display.set_control_revision(
                    self.control_state.server_instance, self.control_state.revision
                )
                self._publication.control(self._remote.state())
                self.display.set_remote_sink(self._publication.submit)
            except Exception:
                logger.exception("Remote publication unavailable; controls remain independent")
                if self._publication is not None:
                    self._publication.close()
                    self._publication = None
        else:
            invalidate()

    def _observed_control(self) -> tuple:
        source = getattr(self.active_service, "name", None)
        playing = next((item["state"] for item in self.services if item["name"] == source), None)
        return source, playing

    def _control_snapshot(self) -> ControlState:
        with self._state_lock:
            state = self.control_state
        if state.volume_owner not in (None, LOCAL_OWNER):
            if not self._dispatcher.session_active(state.volume_owner):
                # Expired owners are unusable immediately. The next acquisition
                # replaces the stored token on the sole control writer.
                return replace(state, volume_owner=None, volume_token="")
        return state

    def _sample_local_volume(self, position: Optional[float]) -> bool:
        self._local_inputs.sample(position)
        return True

    def _input_diagnostics(self) -> dict:
        state = self._control_snapshot()
        return {
            "volume": state.volume,
            "filtered_position": self._local_inputs.knob.position,
            "picked_up": state.volume_owner == LOCAL_OWNER,
            "dropped_edges": self._local_inputs.dropped_edges,
            "last_result": self._local_inputs.last_result,
        }

    def _resolve_heartbeat_file(self) -> str:
        """Resolve the liveness heartbeat path, or ``''`` when disabled.

        The environment variable ``RADIO_HEARTBEAT_FILE`` takes precedence over
        the ``[watchdog]`` section of ``radio.conf`` so the init script can
        keep the app and the supervisor pointed at the same file. Returns
        an empty string when the feature is disabled or when no writable path
        can be determined, in which case :meth:`_touch_heartbeat` is a no-op.
        """
        wd_conf = self.config.get("watchdog", {})
        enabled = wd_conf.get("enabled", True)
        if enabled is False:
            return ""

        env_path = os.environ.get("RADIO_HEARTBEAT_FILE")
        if env_path is not None:
            path = env_path.strip()
        else:
            path = str(wd_conf.get("heartbeat_file", "/tmp/radio.alive")).strip()
        if not path:
            return ""

        # Verify we can actually create/write the file now; if not, disable so
        # the loop never pays for a doomed write every iteration.
        try:
            with open(path, "a"):
                pass
        except OSError as e:
            logger.warning(f"Heartbeat disabled; cannot write {path}: {e}")
            return ""
        logger.info(f"Liveness heartbeat file: {path}")
        return path

    def _touch_heartbeat(self) -> None:
        """Update the heartbeat file's mtime; a silent no-op when disabled."""
        if not self._heartbeat_file:
            return
        try:
            os.utime(self._heartbeat_file, None)
        except FileNotFoundError:
            # File was removed (e.g. by the freeze-watcher after a stale
            # detection); recreate it so liveness is re-established.
            try:
                with open(self._heartbeat_file, "w"):
                    pass
            except OSError:
                pass
        except OSError:
            pass

    def _load_source_flags(self, file_location: str) -> Dict[str, bool]:
        """Load the managed music-source feature flags.

        Reads ``<MANAGED_CONFIG_DIR>/sources.ini`` layered over a built-in
        all-enabled default, using the same ``read_config_layered`` parser as
        the rest of the app. The flags live under a single ``[sources]`` section
        (``key = true/false``). A missing file, missing section or missing key
        all mean "enabled", so a fresh image behaves exactly as before and the
        player never fails to build a source because of this optional file.
        """
        defaults = {
            "internet_radio": True,
            "airplay": True,
            "spotify": True,
            "bluetooth": True,
            "usb_audio": True,
        }
        try:
            conf = utility.read_config_layered(
                f"{file_location}/sources.conf",
                os.path.join(MANAGED_CONFIG_DIR, "sources.ini"),
            )
        except SystemExit:
            # No shipped sources.conf default: fall back to all-enabled rather
            # than exiting, since the feature is optional (the web UI writes
            # only the override sources.ini).
            conf = {}
        section = conf.get("sources", {}) if isinstance(conf, dict) else {}
        flags = dict(defaults)
        for key in defaults:
            value = section.get(key)
            if isinstance(value, bool):
                flags[key] = value
        return flags

    def _resolve_amp_pin(self) -> Optional[int]:
        """Resolve the amplifier-enable BCM pin, or ``None`` when there is none.

        The value comes from ``[gpio] amp`` (``radio.conf``, layered over by the
        managed ``audio.ini`` the Sound card page writes). A positive integer is
        the pin ``radio.py`` drives; the sentinel ``none`` / ``false`` (or a
        missing key) means the selected sound card has no power amp, so no GPIO
        is set up or toggled. Anything unrecognised is treated as "no amp" and
        logged, so a malformed override can never crash startup.
        """
        raw = self.config.get("gpio", {}).get("amp")
        if isinstance(raw, bool):
            # bool is a subclass of int; ``amp = false`` means "no amp", and
            # ``amp = true`` is meaningless as a pin — both disable amp control.
            return None
        if isinstance(raw, int):
            return raw if raw >= 0 else None
        if raw is None or (isinstance(raw, str) and raw.strip().lower() in ("none", "false", "")):
            return None
        logger.warning("gpio.amp value %r is not a valid pin; disabling amp control", raw)
        return None

    def _resolve_status_file(self) -> str:
        """Resolve the read-only status-snapshot path, or ``''`` when disabled.

        The web administration interface (``radio_web``) runs as a *separate*
        process and cannot see the live :class:`MusicSource` objects, so the
        player publishes a small JSON snapshot for it to read. Delegated to
        :func:`status_snapshot.resolve_status_file`; the ``RADIO_STATUS_FILE``
        env var wins, then ``[status] file`` in ``radio.conf``, else a tmpfs
        default. Returns ``''`` when disabled or the path is not writable.
        """
        return resolve_status_file(self.config, os.environ.get("RADIO_STATUS_FILE"))

    def _collect_status_snapshot(self, *, refresh_metadata: bool = True) -> Dict[str, Any]:
        """Build the display-safe status dict published to the web UI.

        Only display-safe primitives are included (source/track names, play
        state, per-source liveness). Never include stream URLs, credentials or
        any secret. The per-source states reuse the ``self.services`` list that
        :meth:`check_play_states` already maintains, so no extra polling is done.
        """
        with self._state_lock:
            active = self.active_service
            generation = self.control_state.source_generation
        active_name = getattr(active, "name", "")
        now_playing: Dict[str, Any] = {}
        if refresh_metadata:
            try:
                metadata = active.get_metadata()
                now_playing = {
                    "name": metadata.name,
                    "title": metadata.title,
                    "album": metadata.album,
                    "state": bool(metadata.state),
                    "artwork": artwork_descriptor(
                        active_name,
                        os.path.basename(metadata.cover)
                        if active_name == "mpd"
                        else metadata.cover,
                        metadata.md5,
                    ),
                }
            except Exception as exc:
                logger.debug("Unable to read active metadata for status: %s", exc)
        with self._state_lock:
            if (
                active is not self.active_service
                or generation != self.control_state.source_generation
            ):
                # An old unlocked metadata read must not relabel a new source.
                active_name = getattr(self.active_service, "name", "")
                now_playing = {}
            elif refresh_metadata:
                self._cached_status_source = active
                self._cached_status_generation = generation
                self._cached_now_playing = now_playing
            elif (
                getattr(self, "_cached_status_source", None) is active
                and getattr(self, "_cached_status_generation", None) == generation
            ):
                now_playing = getattr(self, "_cached_now_playing", {})
            return build_snapshot(self.power_switch, active_name, now_playing, self.services)

    def _write_status_snapshot(self, *, refresh_metadata: bool = True) -> None:
        """Atomically write the status snapshot; a silent no-op when disabled.

        Delegates to :func:`status_snapshot.write_snapshot`, which uses the same
        ``tempfile`` + ``os.replace`` recipe as the managed config writes
        so a reader never observes a partial file. Any
        error degrades to a no-op and must never break the loop.
        """
        with self._state_lock:
            revision = self.control_state.revision
        snapshot = self._collect_status_snapshot(refresh_metadata=refresh_metadata)
        with self._state_lock:
            # A metadata read can overlap a command. Never let its later file
            # rename replace a newer control snapshot with pre-command settings.
            if revision != self.control_state.revision:
                snapshot = self._collect_status_snapshot(refresh_metadata=False)
            write_snapshot(self._status_file, snapshot)

    def _write_adc_snapshot(self, snapshot: Dict[str, Any]) -> None:
        """Publish one best-effort ADC diagnostics sample for radio-web."""
        write_adc_snapshot(self._adc_status_file, snapshot)

    def handle_switch_state_change(self, switch_number: int, new_state: bool) -> None:
        """Adapt a debounced physical transition to logical standby."""
        if switch_number == 1:
            result = self.dispatch_control(PowerIntent(new_state))
            if not result.ok:
                logger.warning("Power change failed: %s", result.code)
        else:
            logger.warning(f"unknown switch {switch_number} change detected")

    def handle_button_press(self, button_number: int) -> None:
        """Use the same guarded preset operation as future remote inputs."""
        result = self.dispatch_control(PresetIntent(button_number))
        if not result.ok:
            logger.debug("Preset rejected: %s", result.code)

    def handle_volume_change(self, volume: int) -> bool:
        """Apply a knob intent; false leaves the ADC sample eligible for retry."""
        return self.dispatch_control(VolumeIntent(volume)).ok

    def dispatch_control(self, intent: ControlIntent) -> ControlResult:
        """Submit a local intent; never resubmit work because its waiter timed out.

        Local producers retain the ticket until completion. The v1 socket may
        disconnect meanwhile, but cannot identify retries; v1 has never promised
        retry deduplication. Identified adapters use the dispatcher ticket API.
        """
        ticket = self._dispatcher.submit(ControlCommand(intent, monotonic() + 2.0))
        return ticket.wait()

    def _apply_control(self, intent: ControlIntent) -> ControlResult:
        """Worker-only application; state locks protect commits, not backend I/O."""
        result = self._apply_intent(intent)
        return self._capture_control_result(result)

    def _capture_control_result(self, result: ControlResult) -> ControlResult:
        with self._state_lock:
            source, playing = self._observed_control()
            state = self.control_state
        publication = getattr(self, "_publication", None)
        if publication is not None:
            publication.control(project_state(state, source, playing))
        try:
            self.display.set_control_revision(state.server_instance, state.revision)
        except Exception:
            logger.exception("Unable to correlate presentation revision")
        return replace(result, state=state, observed_source=source, observed_playing=playing)

    def _apply_intent(self, intent: ControlIntent) -> ControlResult:
        if isinstance(intent, AcquireVolumeIntent):
            state = self.control_state
            if intent.owner != LOCAL_OWNER and not self._dispatcher.session_active(intent.owner):
                return ControlResult(False, "stale_session", "Session ended")
            if intent.generation != state.volume_generation:
                return ControlResult(False, "stale_volume", "Refresh volume target")
            if (
                state.volume is None
                or any(
                    type(value) not in (int, float)
                    or not math.isfinite(value)
                    or not 0 <= value <= self.max_volume
                    for value in (intent.previous, intent.position)
                )
                or not qualified_crossing(intent.previous, intent.position, state.volume)
            ):
                return ControlResult(False, "pickup_required", "Fresh target crossing required")
            with self._state_lock:
                self.control_state = state.with_owner(intent.owner)
            return ControlResult(
                True, "accepted", "Volume acquired", ownership_token=self.control_state.volume_token
            )
        if isinstance(intent, OwnedVolumeIntent):
            state = self.control_state
            if intent.owner != LOCAL_OWNER and not self._dispatcher.session_active(intent.owner):
                return ControlResult(False, "stale_session", "Session ended")
            if state.volume_owner != intent.owner or state.volume_token != intent.token:
                return ControlResult(False, "ownership_conflict", "Volume owner changed")
            return self._apply_volume(intent.level, owned=True)
        if isinstance(intent, VolumeIntent):
            return self._apply_volume(intent.level)
        if isinstance(intent, PowerIntent):
            return self._apply_power(intent.on)
        if isinstance(intent, PresetIntent):
            if (
                intent.config_revision is not None
                and intent.config_revision != self._remote.preset_revision
            ):
                return ControlResult(False, "stale_presets", "Refresh preset mapping")
            return self._apply_preset(intent.index)
        if isinstance(intent, PlaybackIntent):
            return self._apply_playback(intent.action)
        if isinstance(intent, SourceObservation):
            return self._apply_observation(intent)
        return ControlResult(False, "unknown_action", "Unknown control intent")

    def _publish_control(self, *, refresh_metadata: bool = True) -> None:
        """Presentation/publication failure must not undo an applied setting."""
        try:
            self._write_status_snapshot(refresh_metadata=False)
            if refresh_metadata:
                self._metadata_changed.set()
        except Exception:
            logger.exception("Unable to publish applied control")

    def _apply_volume(self, level: int, *, owned: bool = False) -> ControlResult:
        if type(level) is not int or not 0 <= level <= 100:
            return ControlResult(False, "invalid_request", "Volume must be an integer in 0..100")
        level = min(level, self.max_volume)
        if self.control_state.volume == level:
            if not owned:
                with self._state_lock:
                    self.control_state = self.control_state.with_owner(None)
            return ControlResult(True, "accepted", "Volume unchanged")
        # Keep the mixer muted in standby, including profiles without an amp GPIO.
        if self.alsa_controller.set_volume(level if self.power_switch else 0) is not True:
            return ControlResult(False, "command_failed", "Mixer write failed")
        with self._state_lock:
            self.control_state = self.control_state.with_volume(level)
            if not owned:
                self.control_state = self.control_state.with_owner(None)
        self._update_loudness_volume(level)
        try:
            self.display.show_volume(level)
        except Exception:
            logger.exception("Unable to show volume OSD")
        self._publish_control(refresh_metadata=False)
        return ControlResult(True, "accepted", "Volume applied")

    def _apply_power(self, on: bool) -> ControlResult:
        if type(on) is not bool:
            return ControlResult(False, "invalid_request", "Power must be boolean")
        if on and self.power_switch:
            return ControlResult(True, "accepted", "Power unchanged")
        if not on:
            # Disable physical output before any potentially slow backend call.
            if self.AMP_PIN is not None:
                GPIO.output(self.AMP_PIN, False)
            try:
                muted = self.alsa_controller.set_volume(0) is True
            except Exception:
                logger.exception("Unable to mute output; continuing standby inhibition")
                muted = False
            with self._state_lock:
                self.power_switch = False
                self.control_state = self.control_state.with_power(False)
            stopped = self._stop_other_services("", force=True)
            ok = muted and stopped
        else:
            if not self._stop_other_services(getattr(self.active_service, "name", "")):
                return ControlResult(False, "command_failed", "Source inhibition failed")
            level = self.control_state.volume
            if level is None or self.alsa_controller.set_volume(level) is not True:
                return ControlResult(False, "command_failed", "No safe applied startup volume")
            # Resume only an enabled source. A rejection leaves standby intact.
            enabled = any(item["service"] is self.active_service for item in self.services)
            try:
                if enabled and self.active_service is self.mpd:
                    selected = self.control_state.preset or self.mpd.current_station + 1
                    resumed = self.mpd.play_index(selected) is True
                else:
                    resumed = enabled and self.active_service.set_play_state(True) is True
                if resumed and self.AMP_PIN is not None:
                    GPIO.output(self.AMP_PIN, True)
            except Exception:
                self.alsa_controller.set_volume(0)
                self._stop_other_services("", force=True)
                raise
            if not resumed:
                self.alsa_controller.set_volume(0)
                self._stop_other_services("", force=True)
                return ControlResult(False, "command_failed", "Source resume failed")
            with self._state_lock:
                self.power_switch = True
                self.control_state = self.control_state.with_power(True)
            ok = True
        try:
            self.display.toggle_backlight(self.power_switch)
        except Exception:
            logger.exception("Unable to update backlight")
        self._publish_control()
        return ControlResult(
            ok,
            "accepted" if ok else "command_failed",
            "Power applied" if ok else "Standby requested; mute or source inhibition failed",
        )

    def _apply_preset(self, index: int) -> ControlResult:
        if not self.power_switch:
            return ControlResult(False, "power_off", "Power switch is off", "mpd")
        if not self.source_flags.get("internet_radio", True):
            return ControlResult(False, "source_disabled", "Internet radio is disabled", "mpd")
        if type(index) is not int or not 1 <= index <= min(6, len(self.mpd.stations)):
            return ControlResult(False, "invalid_request", "Invalid preset index", "mpd")
        if self.mpd.play_index(index) is not True:
            return ControlResult(False, "command_failed", "Preset was rejected", "mpd")
        if not self._stop_other_services("mpd"):
            self._apply_power(False)
            return ControlResult(False, "command_failed", "Source inhibition failed", "mpd")
        with self._state_lock:
            self.active_service = self.mpd
            self.control_state = self.control_state.with_selection(index)
        try:
            self.display.show_toast(self.mpd.stations[index - 1]["name"])
        except Exception:
            logger.exception("Unable to show preset toast")
        self._publish_control()
        return ControlResult(True, "accepted", "Preset accepted", "mpd")

    def handle_playback_action(self, action: str) -> ControlResult:
        return self.dispatch_control(PlaybackIntent(action))

    def _apply_playback(self, action: str) -> ControlResult:
        """Dispatch a playback action to the active source."""
        commands = {
            "play": lambda source: source.set_play_state(True),
            "pause": lambda source: source.set_play_state(False),
            "next": lambda source: source.next_track(),
            "previous": lambda source: source.previous_track(),
        }
        command = commands.get(action)
        if command is None:
            return PlaybackResult(False, "unknown_action", "Unknown playback action", "")

        source = self.active_service
        source_name = getattr(source, "name", "")
        if not self.power_switch:
            return PlaybackResult(False, "power_off", "Power switch is off", source_name)

        try:
            accepted = command(source)
        except Exception as exc:
            logger.error("Unable to %s %s: %s", action, source_name or "active source", exc)
            return PlaybackResult(
                False, "internal_error", "Playback command raised an error", source_name
            )

        if not isinstance(accepted, bool):
            logger.error(
                "%s.%s returned %s, expected bool",
                source_name or "active source",
                action,
                type(accepted).__name__,
            )
            return PlaybackResult(
                False, "internal_error", "Playback command returned an invalid result", source_name
            )
        if not accepted:
            return PlaybackResult(
                False, "command_failed", "Playback command was rejected", source_name
            )

        with self._state_lock:
            self.control_state = self.control_state.with_selection(
                self.mpd.current_station + 1 if source is self.mpd else None
            )
        self._publish_control()

        return PlaybackResult(True, "accepted", "Playback command accepted", source_name)

    def _update_loudness_volume(self, volume: int) -> None:
        """Push the current volume into the EQ runtime file for loudness tracking.

        Best effort: the loudness feature is optional and the runtime file lives
        on tmpfs, so any failure (missing directory, permissions, no EQ applied
        yet) must never break the volume loop.
        """
        try:
            equalizer_store.write_runtime_volume(float(volume))
        except Exception as e:
            logger.debug(f"Unable to update loudness volume: {e}")

    def update_metadata(self) -> None:
        """
        Update the display with metadata from the currently active service.

        Also tells the display which art treatment to use: internet-radio (MPD)
        stations render as a dominant-colour backdrop with the centred station
        logo, while Spotify/AirPlay render their real album art full-bleed.
        The play/pause state is forwarded for the status chrome.
        """
        try:
            with self._state_lock:
                active = self.active_service
                generation = self.control_state.source_generation
            metadata = active.get_metadata()
            with self._state_lock:
                if (
                    active is not self.active_service
                    or generation != self.control_state.source_generation
                ):
                    return
            art_mode = "radio" if active is self.mpd else "cover"
            source = getattr(active, "name", "")
            self.display.update_metadata(
                metadata.name,
                metadata.title,
                metadata.cover,
                metadata.md5,
                state=metadata.state,
                art_mode=art_mode,
                source=source,
            )
        except Exception as e:
            logger.error(f"Unable to get metadata: {e}")

    def _stop_other_services(self, keep_name: str, *, force: bool = False) -> bool:
        """Stop every managed source except ``keep_name``.

        Shared by :meth:`check_play_states` (source arbitration) and
        :meth:`handle_button_press` (preset selection) so the single-active-source
        invariant is enforced identically from both paths. Report failure after
        attempting every source; a caller must not publish a successful switch
        if another source could still be producing audio.
        """
        ok = True
        for service in getattr(self, "services", []):
            if service["name"] == keep_name:
                continue
            try:
                if force or service["service"].get_play_state():
                    if service["service"].set_play_state(False) is not True:
                        logger.warning("Stop/inhibit rejected by %s", service["name"])
                        ok = False
            except Exception as exc:
                logger.error("Unable to stop %s: %s", service["name"], exc)
                ok = False
        return ok

    def check_play_states(self) -> None:
        """Poll outside the control lock; discard observations superseded by intent."""
        with self._state_lock:
            source_generation = self.control_state.source_generation
            power_generation = self.control_state.power_generation
        states = []
        for service in self.services:
            try:
                new_state = service["service"].get_play_state()
                if not isinstance(new_state, bool):
                    raise TypeError(
                        f"{service['name']}.get_play_state returned "
                        f"{type(new_state).__name__}, expected bool"
                    )
            except Exception as exc:
                logger.error("Unable to check %s state: %s", service["name"], exc)
                new_state = False
            states.append((service["name"], new_state))
        self.dispatch_control(SourceObservation(source_generation, power_generation, tuple(states)))

    def _apply_observation(self, observation: SourceObservation) -> ControlResult:
        state = self.control_state
        if (observation.source_generation, observation.power_generation) != (
            state.source_generation,
            state.power_generation,
        ):
            return ControlResult(False, "stale_observation", "Source observation superseded")
        states = dict(observation.states)
        changed = None
        with self._state_lock:
            for service in self.services:
                new_state = states.get(service["name"], False)
                if (
                    self.power_switch
                    and new_state
                    and not service["state"]
                    and changed is None
                    and service["service"] is not self.active_service
                ):
                    changed = service
                service["state"] = new_state
        if not self.power_switch:
            # Reassert standby after observations (some backends clear inhibition
            # on session end). Never select a newly playing source while off.
            if not self._stop_other_services("", force=True):
                return ControlResult(False, "command_failed", "Standby inhibition failed")
        elif changed is not None:
            if not self._stop_other_services(changed["name"]):
                self._apply_power(False)
                return ControlResult(False, "command_failed", "Source inhibition failed")
            with self._state_lock:
                self.active_service = changed["service"]
                self.control_state = state.with_selection()
            self._publish_control()
        return ControlResult(True, "accepted", "Observation applied")

    def metadata_loop(self) -> None:
        """
        Continuous loop to update metadata and check play states at regular intervals.

        Report progress, but never feed health independently of other workers.
        The appliance monitor withholds the heartbeat if any essential worker
        exits or stalls, including the ADC, controls and SPI compositor.
        """
        while not self._stop.is_set():
            self._metadata_changed.clear()
            try:
                self._metadata_progress.working()
                if self.power_switch:
                    self.update_metadata()
                self.check_play_states()
                self._write_status_snapshot()
                if self._publication is not None:
                    self._publication.control(self._remote.state(), heartbeat=True)
            except Exception:
                logger.exception("Unhandled metadata-loop error")
            self._metadata_progress.waiting()
            self._metadata_changed.wait(self.METADATA_UPDATE_INTERVAL)

    def _start_watchdog(self) -> None:
        assert self._metadata_thread is not None
        assert self.adc_controller.adc_thread is not None
        self._health = ApplianceWatchdog(
            self._touch_heartbeat,
            [
                ("metadata", self._metadata_thread, self._metadata_progress),
                ("adc", self.adc_controller.adc_thread, self.adc_controller.progress),
                ("display", self.display.update_text_thread, self.display.progress),
                ("controls", self._dispatcher._thread, self._dispatcher.progress),
            ],
            timeout=float(os.environ.get("RADIO_WORKER_TIMEOUT", "20")),
        )
        self._health.start()

    def _start_control_server(self) -> None:
        """Start the root-owned local playback-control listener."""
        if self._control_server is not None:
            return
        server = PlaybackControlServer(
            self.handle_playback_action, remote_handler=self._remote.handle
        )
        server.start()
        self._control_server = server

    def _stop_control_server(self) -> None:
        """Stop the playback-control listener during orderly shutdown."""
        server = self._control_server
        self._control_server = None
        if server is not None:
            server.close()

    def start(self) -> None:
        """
        Start the main loop of the radio controller, managing the power switch state and metadata updates.
        """
        try:
            initial_volume = self.adc_controller.initialize_volume()
            if initial_volume is None or not self.handle_volume_change(initial_volume):
                logger.error("No confirmed initial volume; audio remains disabled")
                self._stop.wait()
                return
            try:
                initial_switch = self.adc_controller.read_adc_switch()
            except Exception:
                initial_switch = None
            if initial_switch is None:
                logger.error("No valid startup switch; remaining in standby")
                initial_switch = False
            self.adc_controller.seed_inputs(initial_volume, initial_switch)
            # Prepare sources before starting either input or observation writers.
            # Wake resumes MPD's selected preset; booting OFF never starts it.
            self.handle_switch_state_change(1, initial_switch)
            self.adc_controller.start_monitoring()
            self._start_control_server()
            self._metadata_thread = threading.Thread(target=self.metadata_loop, daemon=True)
            self._metadata_thread.start()
            self._start_watchdog()
            self._stop.wait()
        except KeyboardInterrupt:
            logger.info("Shutting down...")
        finally:
            if self._health is not None:
                self._health.close()
            self._stop.set()
            self._metadata_changed.set()
            self._stop_control_server()
            self.display.set_remote_sink(None)
            if self._publication is not None:
                self._publication.close()
            inputs_finished = self.adc_controller.close()
            finished = self._dispatcher.close(timeout=15.0)
            finished = finished and inputs_finished
            if self._metadata_thread is not None:
                self._metadata_thread.join(timeout=5.0)
                finished = finished and not self._metadata_thread.is_alive()
            if finished:
                self._apply_power(False)
                mpd_finished = self.mpd.close()
                display_finished = self.display.close()
                finished = mpd_finished and display_finished
                if finished:
                    GPIO.cleanup()
            if not finished:
                logger.error("Shutdown incomplete: backend still running; hardware not released")


if __name__ == "__main__":
    radio_controller = RadioController()
    signal.signal(signal.SIGTERM, lambda _signum, _frame: radio_controller._stop.set())
    radio_controller.start()
