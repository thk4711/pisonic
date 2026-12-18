"""Focused host tests for top-level source and display orchestration."""

import sys
import threading
import types
from unittest import mock

import pytest
from control_state import ControlState, PowerIntent, PresetIntent, SourceObservation, VolumeIntent
from music_source import Metadata

_controllers = []


@pytest.fixture(autouse=True)
def close_controllers():
    yield
    for controller in _controllers:
        assert controller._dispatcher.close()
    _controllers.clear()


def _import_radio(monkeypatch):
    monkeypatch.setitem(sys.modules, "yaml", types.ModuleType("yaml"))
    display_module = types.ModuleType("display.display_control")
    display_module.DisplayController = mock.Mock()
    monkeypatch.setitem(sys.modules, "display.display_control", display_module)
    import radio

    return radio


def _controller(monkeypatch):
    radio = _import_radio(monkeypatch)
    controller = radio.RadioController.__new__(radio.RadioController)
    controller._state_lock = threading.RLock()
    controller.control_state = ControlState(power=True, volume=25)
    controller.max_volume = 100
    controller.alsa_controller = mock.Mock()
    controller.alsa_controller.set_volume.return_value = True
    controller.display = mock.Mock()
    controller.mpd = mock.Mock()
    controller.mpd.name = "mpd"
    controller.mpd.current_station = 0
    controller.mpd.play_index.return_value = True
    controller.mpd.set_play_state.return_value = True
    controller.mpd.stations = [{"name": f"Station {i}"} for i in range(1, 7)]
    controller.services = [{"name": "mpd", "service": controller.mpd, "state": False}]
    controller.source_flags = {"internet_radio": True}
    controller._status_file = ""
    controller.active_service = controller.mpd
    controller.power_switch = True
    controller.AMP_PIN = None
    controller._initialize_controls()
    _controllers.append(controller)
    return radio, controller


def test_opt_in_publication_start_control_and_heartbeat_lifecycle(monkeypatch):
    radio, controller = _controller(monkeypatch)
    assert controller._dispatcher.close()
    publisher = mock.Mock()
    constructor = mock.Mock(return_value=publisher)
    monkeypatch.setattr(radio, "Publication", constructor)
    controller.config = {"remote": {"enabled": True}}
    controller._initialize_controls()
    constructor.assert_called_once_with()
    controller.display.set_remote_sink.assert_called_once_with(publisher.submit)
    publisher.control.assert_called_once()
    assert controller.handle_volume_change(41)
    assert publisher.control.call_args.args[0]["volume"] == 41
    controller._touch_heartbeat = mock.Mock()
    controller.update_metadata = mock.Mock()
    controller.check_play_states = mock.Mock()
    controller._write_status_snapshot = mock.Mock(side_effect=controller._stop.set)
    controller.METADATA_UPDATE_INTERVAL = 0
    controller.metadata_loop()
    assert publisher.control.call_args.kwargs == {"heartbeat": True}


def test_disabled_publication_never_constructs_workers_and_start_failure_is_nonfatal(monkeypatch):
    radio, controller = _controller(monkeypatch)
    assert controller._dispatcher.close()
    constructor = mock.Mock(side_effect=OSError("read-only filesystem"))
    monkeypatch.setattr(radio, "Publication", constructor)
    controller.config = {"remote": {"enabled": False}}
    controller._initialize_controls()
    constructor.assert_not_called()
    assert controller._publication is None
    assert controller._dispatcher.close()
    controller.config = {"remote": {"enabled": True}}
    controller._initialize_controls()
    assert controller._publication is None
    assert controller.handle_volume_change(42)


def test_log_level_accepts_names_numbers_and_invalid_values(monkeypatch):
    radio = _import_radio(monkeypatch)
    monkeypatch.delenv("RADIO_LOG_LEVEL", raising=False)
    assert radio._resolve_log_level() == radio.logging.ERROR
    monkeypatch.setenv("RADIO_LOG_LEVEL", " debug ")
    assert radio._resolve_log_level() == radio.logging.DEBUG
    monkeypatch.setenv("RADIO_LOG_LEVEL", "17")
    assert radio._resolve_log_level() == 17
    monkeypatch.setenv("RADIO_LOG_LEVEL", "unknown")
    assert radio._resolve_log_level() == radio.logging.ERROR


def test_source_flags_default_and_layer_managed_values(monkeypatch):
    radio, controller = _controller(monkeypatch)
    monkeypatch.setattr(
        radio.utility,
        "read_config_layered",
        mock.Mock(return_value={"sources": {"spotify": False, "airplay": True}}),
    )
    flags = controller._load_source_flags("/app")
    assert flags == {
        "internet_radio": True,
        "airplay": True,
        "spotify": False,
        "bluetooth": True,
        "usb_audio": True,
    }


def test_online_artwork_resolver_requires_bluetooth_and_explicit_opt_in(monkeypatch):
    radio = _import_radio(monkeypatch)
    resolver = mock.Mock()
    constructor = mock.Mock(return_value=resolver)
    monkeypatch.setattr(radio, "OnlineArtworkResolver", constructor)

    monkeypatch.setattr(
        radio.artwork_store, "load_artwork", mock.Mock(return_value={"enabled": "false"})
    )
    assert radio._build_online_artwork_resolver({"bluetooth": True}) is None
    constructor.assert_not_called()

    monkeypatch.setattr(
        radio.artwork_store, "load_artwork", mock.Mock(return_value={"enabled": "true"})
    )
    assert radio._build_online_artwork_resolver({"bluetooth": False}) is None
    constructor.assert_not_called()

    assert radio._build_online_artwork_resolver({"bluetooth": True}) is resolver
    constructor.assert_called_once_with()


def test_online_artwork_resolver_startup_failure_is_nonfatal(monkeypatch):
    radio = _import_radio(monkeypatch)
    monkeypatch.setattr(
        radio.artwork_store, "load_artwork", mock.Mock(return_value={"enabled": "true"})
    )
    monkeypatch.setattr(
        radio, "OnlineArtworkResolver", mock.Mock(side_effect=OSError("tmpfs unavailable"))
    )
    assert radio._build_online_artwork_resolver({"bluetooth": True}) is None


def test_switch_button_and_volume_forward_to_collaborators(monkeypatch):
    radio, controller = _controller(monkeypatch)
    monkeypatch.setattr(radio.equalizer_store, "write_runtime_volume", lambda _v: None)
    controller.update_metadata = mock.Mock()
    controller.mpd.stations = [{"name": f"Station {index}"} for index in range(1, 7)]

    controller.handle_switch_state_change(1, False)
    controller.display.toggle_backlight.assert_called_once_with(False)
    controller.mpd.set_play_state.assert_called_once_with(False)

    controller.handle_button_press(3)
    controller.mpd.play_index.assert_not_called()  # standby rejects local presets too
    controller.handle_switch_state_change(1, True)
    controller.mpd.play_index.reset_mock()
    controller.handle_button_press(3)
    controller.mpd.play_index.assert_called_once_with(3)
    controller.display.show_toast.assert_called_once_with("Station 3")
    controller.handle_button_press(7)
    controller.mpd.play_index.assert_called_once()

    controller.handle_volume_change(42)
    controller.display.show_volume.assert_called_once_with(42)
    controller.display.show_volume.side_effect = RuntimeError("display failed")
    controller.handle_volume_change(43)  # display failures never escape the ADC callback


def test_volume_change_pushes_loudness_volume_and_survives_failure(monkeypatch):
    radio, controller = _controller(monkeypatch)
    pushed = []
    monkeypatch.setattr(radio.equalizer_store, "write_runtime_volume", pushed.append)
    controller.handle_volume_change(37)
    assert pushed == [37.0]
    # A runtime-write failure is best effort and must never break the ADC loop.
    monkeypatch.setattr(
        radio.equalizer_store,
        "write_runtime_volume",
        mock.Mock(side_effect=OSError("tmpfs missing")),
    )
    controller.handle_volume_change(50)  # does not raise


def test_playback_actions_dispatch_to_active_source_and_refresh_status(monkeypatch):
    _radio, controller = _controller(monkeypatch)
    source = mock.Mock()
    source.name = "spotify"
    source.set_play_state.return_value = True
    source.next_track.return_value = True
    source.previous_track.return_value = True
    controller.active_service = source
    controller.services = [{"name": "spotify", "service": source, "state": False}]
    controller.update_metadata = mock.Mock()
    controller._write_status_snapshot = mock.Mock()

    assert controller.handle_playback_action("play").code == "accepted"
    assert controller.services[0]["state"] is False  # dispatch is not observed playback
    assert controller.handle_playback_action("pause").code == "accepted"
    assert controller.services[0]["state"] is False
    assert controller.handle_playback_action("next").code == "accepted"
    result = controller.handle_playback_action("previous")

    assert result.ok is True
    assert result.source == "spotify"
    assert source.set_play_state.call_args_list == [mock.call(True), mock.call(False)]
    source.next_track.assert_called_once_with()
    source.previous_track.assert_called_once_with()
    controller.update_metadata.assert_not_called()
    assert controller._metadata_changed.is_set()
    assert controller._write_status_snapshot.call_count == 4


@pytest.mark.parametrize("action", ["play", "pause", "next", "previous"])
def test_playback_action_rejects_unknown_action_and_power_off(monkeypatch, action):
    _radio, controller = _controller(monkeypatch)
    controller.mpd.name = "mpd"
    controller.services = [{"name": "mpd", "service": controller.mpd, "state": True}]
    controller.update_metadata = mock.Mock()
    controller._write_status_snapshot = mock.Mock()

    unknown = controller.handle_playback_action("stop")
    controller.power_switch = False
    powered_off = controller.handle_playback_action(action)

    assert (unknown.ok, unknown.code, unknown.source) == (False, "unknown_action", "")
    assert (powered_off.ok, powered_off.code, powered_off.source) == (
        False,
        "power_off",
        "mpd",
    )
    controller.mpd.set_play_state.assert_not_called()
    controller.mpd.next_track.assert_not_called()
    controller.mpd.previous_track.assert_not_called()
    controller.update_metadata.assert_not_called()
    controller._write_status_snapshot.assert_not_called()


@pytest.mark.parametrize(("action", "expected_state"), [("play", True), ("pause", False)])
def test_playback_action_publishes_without_inventing_observed_state(
    monkeypatch, action, expected_state
):
    _radio, controller = _controller(monkeypatch)
    source = mock.Mock()
    source.name = "spotify"
    source.set_play_state.return_value = True
    controller.active_service = source
    controller.services = [{"name": "spotify", "service": source, "state": not expected_state}]
    events = []
    controller.update_metadata = mock.Mock(side_effect=lambda: events.append("metadata"))
    controller._write_status_snapshot = mock.Mock(
        side_effect=lambda **_kwargs: events.append(("snapshot", controller.services[0]["state"]))
    )

    result = controller.handle_playback_action(action)

    assert result.ok is True
    assert events == [("snapshot", not expected_state)]
    assert controller._metadata_changed.is_set()


def test_playback_action_bounds_backend_failures(monkeypatch):
    _radio, controller = _controller(monkeypatch)
    controller.mpd.name = "mpd"
    controller.services = [{"name": "mpd", "service": controller.mpd, "state": True}]
    controller.update_metadata = mock.Mock()
    controller._write_status_snapshot = mock.Mock()

    controller.mpd.next_track.return_value = False
    failed = controller.handle_playback_action("next")
    controller.mpd.previous_track.side_effect = RuntimeError("offline")
    errored = controller.handle_playback_action("previous")
    controller.mpd.set_play_state.return_value = None
    invalid = controller.handle_playback_action("pause")

    assert (failed.ok, failed.code) == (False, "command_failed")
    assert (errored.ok, errored.code) == (False, "internal_error")
    assert (invalid.ok, invalid.code) == (False, "internal_error")
    assert controller.services[0]["state"] is True
    controller.update_metadata.assert_not_called()
    controller._write_status_snapshot.assert_not_called()


def test_playback_action_never_holds_state_lock_during_backend_io(monkeypatch):
    _radio, controller = _controller(monkeypatch)

    class Guard:
        entered = False

        def __enter__(self):
            self.entered = True

        def __exit__(self, *_args):
            self.entered = False

    guard = Guard()
    source = mock.Mock()
    source.name = "airplay"
    source.next_track.side_effect = lambda: not guard.entered
    controller._state_lock = guard
    controller.active_service = source
    controller.services = [{"name": "airplay", "service": source, "state": True}]
    controller.update_metadata = mock.Mock()
    controller._write_status_snapshot = mock.Mock()

    assert controller.handle_playback_action("next").ok is True


def test_control_server_lifecycle_uses_controller_dispatch(monkeypatch):
    radio, controller = _controller(monkeypatch)
    server = mock.Mock()
    constructor = mock.Mock(return_value=server)
    monkeypatch.setattr(radio, "PlaybackControlServer", constructor)
    controller._control_server = None

    controller._start_control_server()

    constructor.assert_called_once_with(
        controller.handle_playback_action, remote_handler=controller._remote.handle
    )
    server.start.assert_called_once_with()
    assert controller._control_server is server

    controller._stop_control_server()
    server.close.assert_called_once_with()
    assert controller._control_server is None


def test_update_metadata_selects_radio_and_cover_art_modes(monkeypatch):
    _radio, controller = _controller(monkeypatch)
    controller.mpd.name = "mpd"
    controller.mpd.get_metadata.return_value = Metadata(
        name="News", title="Now", cover="logo.png", md5="hash", state=True
    )
    controller.update_metadata()
    controller.display.update_metadata.assert_called_once_with(
        "News", "Now", "logo.png", "hash", state=True, art_mode="radio", source="mpd"
    )

    spotify = mock.Mock(name="spotify")
    spotify.name = "spotify"
    spotify.get_metadata.return_value = Metadata(
        name="Artist", title="Track", cover="cover.jpg", md5="v2", state=False
    )
    controller.active_service = spotify
    controller.display.update_metadata.reset_mock()
    controller.update_metadata()
    assert controller.display.update_metadata.call_args.kwargs["art_mode"] == "cover"
    assert controller.display.update_metadata.call_args.kwargs["source"] == "spotify"


def test_update_metadata_swallow_backend_failure(monkeypatch):
    _radio, controller = _controller(monkeypatch)
    controller.active_service.get_metadata.side_effect = RuntimeError("offline")
    controller.update_metadata()
    controller.display.update_metadata.assert_not_called()


def test_play_state_transition_selects_first_new_source_and_stops_others(monkeypatch):
    _radio, controller = _controller(monkeypatch)
    first = mock.Mock()
    first.get_play_state.return_value = True
    first.set_play_state.return_value = True
    second = mock.Mock()
    second.get_play_state.return_value = True
    second.set_play_state.return_value = True
    previous = mock.Mock()
    previous.get_play_state.return_value = True
    previous.set_play_state.return_value = True
    controller.services = [
        {"name": "usb", "service": first, "state": False},
        {"name": "spotify", "service": second, "state": False},
        {"name": "mpd", "service": previous, "state": True},
    ]
    controller.update_metadata = mock.Mock()
    controller.check_play_states()
    assert controller.active_service is first
    controller.update_metadata.assert_not_called()
    assert controller._metadata_changed.is_set()
    second.set_play_state.assert_called_once_with(False)
    previous.set_play_state.assert_called_once_with(False)


def test_button_press_proactively_stops_other_sources(monkeypatch):
    _radio, controller = _controller(monkeypatch)
    controller.update_metadata = mock.Mock()
    controller.mpd.name = "mpd"
    controller.mpd.stations = [{"name": f"Station {index}"} for index in range(1, 7)]
    airplay = mock.Mock()
    airplay.get_play_state.return_value = True
    airplay.set_play_state.return_value = True
    usb = mock.Mock()
    usb.get_play_state.return_value = True
    usb.set_play_state.return_value = True
    controller.services = [
        {"name": "airplay", "service": airplay, "state": True},
        {"name": "usb", "service": usb, "state": True},
        {"name": "mpd", "service": controller.mpd, "state": False},
    ]

    controller.handle_button_press(2)

    # MPD becomes active and the other sources are stopped immediately, without
    # waiting for the next arbitration tick.
    assert controller.active_service is controller.mpd
    controller.mpd.play_index.assert_called_once_with(2)
    airplay.set_play_state.assert_called_once_with(False)
    usb.set_play_state.assert_called_once_with(False)
    # MPD itself is never stopped by the helper.
    controller.mpd.set_play_state.assert_not_called()


def test_stop_other_services_skips_keep_and_survives_backend_errors(monkeypatch):
    _radio, controller = _controller(monkeypatch)
    keep = mock.Mock()
    playing = mock.Mock()
    playing.get_play_state.return_value = True
    idle = mock.Mock()
    idle.get_play_state.return_value = False
    failing = mock.Mock()
    failing.get_play_state.side_effect = RuntimeError("offline")
    controller.services = [
        {"name": "mpd", "service": keep, "state": True},
        {"name": "airplay", "service": playing, "state": True},
        {"name": "usb", "service": idle, "state": False},
        {"name": "spotify", "service": failing, "state": True},
    ]

    controller._stop_other_services("mpd")

    keep.set_play_state.assert_not_called()  # the kept source is untouched
    playing.set_play_state.assert_called_once_with(False)
    idle.set_play_state.assert_not_called()  # already stopped, left alone
    failing.set_play_state.assert_not_called()  # error swallowed, no crash
    _radio, controller = _controller(monkeypatch)
    invalid = mock.Mock()
    invalid.get_play_state.return_value = "yes"
    failing = mock.Mock()
    failing.get_play_state.side_effect = RuntimeError("offline")
    controller.services = [
        {"name": "invalid", "service": invalid, "state": True},
        {"name": "failing", "service": failing, "state": True},
    ]
    controller.check_play_states()
    assert [item["state"] for item in controller.services] == [False, False]


def test_heartbeat_resolution_touch_and_recreation(monkeypatch, tmp_path):
    radio, controller = _controller(monkeypatch)
    path = tmp_path / "alive"
    controller.config = {"watchdog": {"heartbeat_file": str(path)}}
    monkeypatch.delenv("RADIO_HEARTBEAT_FILE", raising=False)
    assert controller._resolve_heartbeat_file() == str(path)
    controller._heartbeat_file = str(path)
    path.unlink()
    controller._touch_heartbeat()
    assert path.exists()
    controller.config = {"watchdog": {"enabled": False}}
    assert controller._resolve_heartbeat_file() == ""
    monkeypatch.setenv("RADIO_HEARTBEAT_FILE", "")
    controller.config = {}
    assert controller._resolve_heartbeat_file() == ""


def test_collect_status_snapshot_handles_metadata_failure(monkeypatch):
    radio, controller = _controller(monkeypatch)
    controller.services = [{"name": "mpd", "service": controller.mpd, "state": True}]
    controller.mpd.name = "mpd"
    controller.mpd.get_metadata.side_effect = RuntimeError("offline")
    build = mock.Mock(return_value={"ok": True})
    monkeypatch.setattr(radio, "build_snapshot", build)
    assert controller._collect_status_snapshot() == {"ok": True}
    assert build.call_args.args[2] == {}


def test_failed_volume_preserves_state_and_does_not_publish_osd(monkeypatch):
    radio, controller = _controller(monkeypatch)
    controller.alsa_controller.set_volume.return_value = False
    controller._publish_control = mock.Mock()
    loudness = mock.Mock()
    monkeypatch.setattr(radio.equalizer_store, "write_runtime_volume", loudness)
    before = controller.control_state
    assert controller.handle_volume_change(40) is False
    assert controller.control_state is before
    controller.display.show_volume.assert_not_called()
    controller._publish_control.assert_not_called()
    loudness.assert_not_called()


def test_volume_cap_and_same_value_writes(monkeypatch):
    radio, controller = _controller(monkeypatch)
    controller.max_volume = 60
    controller._publish_control = mock.Mock()
    loudness = mock.Mock()
    monkeypatch.setattr(radio.equalizer_store, "write_runtime_volume", loudness)
    assert controller.handle_volume_change(95) is True
    assert controller.handle_volume_change(96) is True
    controller.alsa_controller.set_volume.assert_called_once_with(60)
    controller.display.show_volume.assert_called_once_with(60)
    loudness.assert_called_once_with(60.0)
    assert controller.control_state.volume_generation == 1


@pytest.mark.parametrize("value", [True, -1, 101, 30.5, "30", None])
def test_invalid_volume_never_reaches_mixer(monkeypatch, value):
    _radio, controller = _controller(monkeypatch)
    assert controller.dispatch_control(VolumeIntent(value)).code == "invalid_request"
    controller.alsa_controller.set_volume.assert_not_called()


@pytest.mark.parametrize("failure", [False, None])
def test_preset_failure_does_not_select_or_notify(monkeypatch, failure):
    _radio, controller = _controller(monkeypatch)
    previous = mock.Mock()
    controller.active_service = previous
    controller.mpd.play_index.return_value = failure
    before = controller.control_state
    assert controller.dispatch_control(PresetIntent(2)).ok is False
    assert controller.control_state is before
    assert controller.active_service is previous
    controller.display.show_toast.assert_not_called()
    previous.set_play_state.assert_not_called()


def test_disabled_radio_rejects_preset(monkeypatch):
    _radio, controller = _controller(monkeypatch)
    controller.source_flags["internet_radio"] = False
    assert controller.dispatch_control(PresetIntent(2)).code == "source_disabled"
    controller.mpd.play_index.assert_not_called()


def test_same_preset_press_restarts_and_advances_observation_generation(monkeypatch):
    _radio, controller = _controller(monkeypatch)
    controller.handle_button_press(2)
    controller.handle_button_press(2)
    assert controller.mpd.play_index.call_count == 2
    assert controller.display.show_toast.call_count == 2
    assert controller.control_state.source_generation == 2


def test_standby_disables_amp_then_mutes_then_stops_all_sources(monkeypatch):
    radio, controller = _controller(monkeypatch)
    controller.AMP_PIN = 26
    events = []
    monkeypatch.setattr(radio.GPIO, "output", lambda _pin, on: events.append(("amp", on)))
    controller.alsa_controller.set_volume.side_effect = lambda v: (
        events.append(("volume", v)) or True
    )
    controller.mpd.set_play_state.side_effect = lambda on: events.append(("mpd", on)) or True
    extra = mock.Mock()
    extra.set_play_state.side_effect = lambda on: events.append(("extra", on)) or True
    controller.services.append({"name": "usb", "service": extra, "state": False})
    assert controller.dispatch_control(PowerIntent(False)).ok is True
    assert events == [("amp", False), ("volume", 0), ("mpd", False), ("extra", False)]
    assert controller.control_state.power is False
    assert controller.control_state.volume == 25
    assert controller.power_switch is False


def test_standby_volume_stays_muted_without_amp_and_wake_restores_it(monkeypatch):
    radio, controller = _controller(monkeypatch)
    monkeypatch.setattr(radio.equalizer_store, "write_runtime_volume", mock.Mock())
    assert controller.dispatch_control(PowerIntent(False)).ok
    controller.alsa_controller.set_volume.reset_mock()
    assert controller.handle_volume_change(40)
    controller.alsa_controller.set_volume.assert_called_once_with(0)
    assert controller.control_state.volume == 40
    assert controller.dispatch_control(PowerIntent(True)).ok
    assert controller.alsa_controller.set_volume.call_args_list == [mock.call(0), mock.call(40)]


def test_wake_sets_volume_and_resumes_before_enabling_amp(monkeypatch):
    radio, controller = _controller(monkeypatch)
    controller.power_switch = False
    controller.control_state = ControlState(volume=25)
    controller.AMP_PIN = 26
    events = []
    monkeypatch.setattr(radio.GPIO, "output", lambda _pin, on: events.append(("amp", on)))
    controller.alsa_controller.set_volume.side_effect = lambda v: (
        events.append(("volume", v)) or True
    )
    controller.mpd.play_index.side_effect = lambda i: events.append(("preset", i)) or True
    assert controller.dispatch_control(PowerIntent(True)).ok
    assert events == [("volume", 25), ("preset", 1), ("amp", True)]


@pytest.mark.parametrize("missing_volume", [False, True])
def test_unsafe_volume_prevents_wake(monkeypatch, missing_volume):
    radio, controller = _controller(monkeypatch)
    controller.power_switch = False
    controller.control_state = ControlState(volume=None if missing_volume else 25)
    controller.alsa_controller.set_volume.return_value = False
    controller.AMP_PIN = 26
    output = mock.Mock()
    monkeypatch.setattr(radio.GPIO, "output", output)
    assert controller.dispatch_control(PowerIntent(True)).ok is False
    assert controller.power_switch is False
    controller.mpd.play_index.assert_not_called()
    output.assert_not_called()


def test_failed_resume_restores_mute_and_keeps_standby(monkeypatch):
    _radio, controller = _controller(monkeypatch)
    controller.power_switch = False
    controller.control_state = ControlState(volume=25)
    controller.mpd.play_index.return_value = False
    assert not controller.dispatch_control(PowerIntent(True)).ok
    assert not controller.power_switch
    assert not controller.control_state.power
    assert controller.alsa_controller.set_volume.call_args_list == [mock.call(25), mock.call(0)]
    controller.mpd.set_play_state.assert_called_once_with(False)


def test_failed_standby_mute_is_reported_and_retry_reapplies_it(monkeypatch):
    _radio, controller = _controller(monkeypatch)
    controller.alsa_controller.set_volume.side_effect = [False, True]
    assert not controller.dispatch_control(PowerIntent(False)).ok
    assert not controller.power_switch
    assert controller.dispatch_control(PowerIntent(False)).ok
    assert controller.alsa_controller.set_volume.call_args_list == [mock.call(0), mock.call(0)]


def test_stale_observation_cannot_undo_new_preset(monkeypatch):
    _radio, controller = _controller(monkeypatch)
    extra = mock.Mock()
    extra.set_play_state.return_value = True

    def observed():
        controller.handle_button_press(2)  # mutation during the unlocked poll
        return True

    extra.get_play_state.return_value = True
    controller.services.insert(0, {"name": "usb", "service": extra, "state": False})
    controller.mpd.get_play_state.side_effect = observed
    # Avoid metadata polling in this deterministic concurrency fixture.
    controller._publish_control = mock.Mock()
    controller.check_play_states()
    assert controller.active_service is controller.mpd
    assert controller.control_state.preset == 2
    assert controller.services[0]["state"] is False


def test_standby_observations_cannot_select_a_source(monkeypatch):
    _radio, controller = _controller(monkeypatch)
    controller.power_switch = False
    controller.control_state = ControlState()
    extra = mock.Mock()
    extra.set_play_state.return_value = True
    controller.services.insert(0, {"name": "usb", "service": extra, "state": False})
    result = controller.dispatch_control(SourceObservation(0, 0, (("usb", True), ("mpd", True))))
    assert result.ok
    assert controller.active_service is controller.mpd
    extra.set_play_state.assert_called_once_with(False)
    controller.mpd.set_play_state.assert_called_once_with(False)


@pytest.mark.parametrize("switch", [False, True])
def test_startup_uses_dispatch_and_never_starts_radio_while_off(monkeypatch, switch):
    radio, controller = _controller(monkeypatch)
    controller.power_switch = False
    controller.control_state = ControlState()
    controller.adc_controller = mock.Mock()
    controller.adc_controller.initialize_volume.return_value = 25
    controller.adc_controller.read_adc_switch.return_value = switch
    controller.adc_controller.close.return_value = True
    controller._start_control_server = mock.Mock()
    controller._stop_control_server = mock.Mock()
    monkeypatch.setattr(radio.equalizer_store, "write_runtime_volume", mock.Mock())
    thread = mock.Mock()
    thread.is_alive.return_value = False
    monkeypatch.setattr(radio.threading, "Thread", mock.Mock(return_value=thread))
    monkeypatch.setattr(controller._stop, "wait", mock.Mock(side_effect=KeyboardInterrupt))
    controller.start()
    controller.adc_controller.seed_inputs.assert_called_once_with(25, switch)
    controller.adc_controller.start_monitoring.assert_called_once_with()
    if switch:
        controller.mpd.play_index.assert_called_once_with(1)
    else:
        controller.mpd.play_index.assert_not_called()
        assert controller.mpd.set_play_state.call_args_list == [mock.call(False), mock.call(False)]
    assert controller.power_switch is False  # orderly shutdown always mutes
    assert controller.control_state.volume == 25


def test_startup_mixer_failure_never_starts_inputs_or_backends(monkeypatch):
    radio, controller = _controller(monkeypatch)
    controller.power_switch = False
    controller.control_state = ControlState()
    controller.adc_controller = mock.Mock()
    controller.adc_controller.initialize_volume.return_value = 25
    controller.adc_controller.close.return_value = True
    controller.alsa_controller.set_volume.return_value = False
    controller._stop_control_server = mock.Mock()
    monkeypatch.setattr(controller._stop, "wait", mock.Mock(side_effect=KeyboardInterrupt))
    controller.start()
    controller.adc_controller.start_monitoring.assert_not_called()
    controller.mpd.play_index.assert_not_called()
    assert controller.control_state.volume is None


def test_power_generation_rejects_pre_standby_observation(monkeypatch):
    _radio, controller = _controller(monkeypatch)
    controller.dispatch_control(PowerIntent(False))
    before = controller.control_state
    result = controller.dispatch_control(SourceObservation(0, 0, (("mpd", True),)))
    assert result.code == "stale_observation"
    assert controller.control_state is before


def test_own_volume_change_does_not_expire_source_observation(monkeypatch):
    radio, controller = _controller(monkeypatch)
    monkeypatch.setattr(radio.equalizer_store, "write_runtime_volume", mock.Mock())
    controller.handle_volume_change(40)
    assert controller.dispatch_control(SourceObservation(0, 0, (("mpd", False),))).ok


def test_display_failure_does_not_fail_an_applied_power_change(monkeypatch):
    _radio, controller = _controller(monkeypatch)
    controller.display.toggle_backlight.side_effect = RuntimeError("missing display")
    assert controller.dispatch_control(PowerIntent(False)).ok
    assert not controller.control_state.power


def test_volume_publication_never_polls_playback_backends(monkeypatch):
    radio, controller = _controller(monkeypatch)
    monkeypatch.setattr(radio.equalizer_store, "write_runtime_volume", mock.Mock())
    controller._cached_status_source = controller.mpd
    controller._cached_status_generation = controller.control_state.source_generation
    controller._cached_now_playing = {"title": "Cached title"}
    writes = mock.Mock()
    monkeypatch.setattr(radio, "write_snapshot", writes)
    assert controller.handle_volume_change(40)
    controller.mpd.get_metadata.assert_not_called()
    assert writes.call_args.args[1]["now_playing"] == {"title": "Cached title"}


def test_unlocked_metadata_read_cannot_relabel_new_source(monkeypatch):
    _radio, controller = _controller(monkeypatch)
    replacement = mock.Mock()
    replacement.name = "usb"

    def metadata():
        controller.active_service = replacement
        return Metadata(name="Old", title="Old", cover="old.png", md5="old", state=True)

    controller.mpd.get_metadata.side_effect = metadata
    snapshot = controller._collect_status_snapshot()
    assert snapshot["active_source"] == "usb"
    assert snapshot["now_playing"] == {}


def test_identified_preset_uses_same_path_as_local_adapter(monkeypatch):
    from control_dispatcher import CommandIdentity, ControlCommand

    radio, controller = _controller(monkeypatch)
    instance = controller.control_state.server_instance
    session = controller._dispatcher.register_session(instance, "test-remote")
    command = ControlCommand(
        PresetIntent(2),
        radio.monotonic() + 2,
        CommandIdentity(instance, "test-remote", session, 1, "test-preset"),
    )
    ticket = controller._dispatcher.submit(command)
    assert ticket.wait(1).ok
    assert controller._dispatcher.submit(command) is ticket
    controller.handle_button_press(2)
    assert controller.mpd.play_index.call_args_list == [mock.call(2), mock.call(2)]
    assert controller.display.show_toast.call_args_list == [mock.call("Station 2")] * 2
    assert controller.control_state.source_generation == 2


def test_failed_source_inhibition_does_not_confirm_preset_or_toast(monkeypatch):
    _radio, controller = _controller(monkeypatch)
    competing = mock.Mock()
    competing.get_play_state.return_value = True
    competing.set_play_state.return_value = False
    controller.services.append({"name": "usb", "service": competing, "state": True})
    result = controller.dispatch_control(PresetIntent(2))
    assert result.code == "command_failed"
    assert controller.control_state.preset is None
    assert not controller.control_state.power
    controller.display.show_toast.assert_not_called()
    controller.mpd.set_play_state.assert_called_with(False)


def test_mixer_exception_during_off_still_inhibits_sources(monkeypatch):
    _radio, controller = _controller(monkeypatch)
    controller.alsa_controller.set_volume.side_effect = OSError("device vanished")
    assert controller.dispatch_control(PowerIntent(False)).code == "command_failed"
    assert not controller.control_state.power
    controller.mpd.set_play_state.assert_called_once_with(False)


def test_same_source_old_metadata_is_discarded_after_new_preset(monkeypatch):
    _radio, controller = _controller(monkeypatch)

    def metadata():
        controller.handle_button_press(2)
        return Metadata(name="Old preset", title="Old", cover="", md5="", state=True)

    controller.mpd.get_metadata.side_effect = metadata
    snapshot = controller._collect_status_snapshot()
    assert snapshot["now_playing"] == {}
    assert controller.control_state.preset == 2


def test_control_publication_does_not_fetch_metadata_or_assets(monkeypatch):
    _radio, controller = _controller(monkeypatch)
    controller.mpd.get_metadata.side_effect = AssertionError(
        "No backend metadata in control worker"
    )
    controller.display.update_metadata.side_effect = AssertionError("No asset preparation")
    assert controller.dispatch_control(PresetIntent(2)).ok
    assert controller._metadata_changed.is_set()
    controller.mpd.get_metadata.assert_not_called()
    controller.display.update_metadata.assert_not_called()


def test_wake_uses_confirmed_preset_not_partial_backend_selection(monkeypatch):
    _radio, controller = _controller(monkeypatch)
    controller.power_switch = False
    controller.control_state = ControlState(volume=25, preset=1)
    controller.mpd.current_station = 2  # backend changed before a rejected transition
    assert controller.dispatch_control(PowerIntent(True)).ok
    controller.mpd.play_index.assert_called_once_with(1)
