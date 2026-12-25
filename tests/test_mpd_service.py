"""Host-side behavior and recovery tests for the MPD backend."""

import subprocess
import threading
from unittest import mock

from mpd_service import mpd_service
from mpd_service.mpd_service import MPDService
from music_source import Metadata


def _service():
    service = MPDService.__new__(MPDService)
    service.name = "mpd"
    service.module_location = "/app/mpd_service"
    service.stations = [
        {"name": "News", "url": "https://example.test/news", "logo": "news.png"},
        {"name": "Music", "url": "https://example.test/music", "logo": "music.png"},
    ]
    service._station_lock = threading.RLock()
    service.current_station = 0
    service.desired_play_state = False
    service.metadata = Metadata(name="", title="", cover="", md5="", state=False)
    return service


def test_run_command_returns_none_for_nonzero_status(monkeypatch):
    run = mock.Mock(
        return_value=subprocess.CompletedProcess([], 1, stdout=" output\n", stderr="failed\n")
    )
    monkeypatch.setattr(mpd_service.subprocess, "run", run)
    assert _service()._run_mpc_command("current -f %title%") is None
    run.assert_called_once_with(
        ["mpc", "current", "-f", "%title%"],
        capture_output=True,
        text=True,
        timeout=mpd_service.MPC_COMMAND_TIMEOUT,
    )


def test_run_command_exception_returns_none(monkeypatch):
    monkeypatch.setattr(mpd_service.subprocess, "run", mock.Mock(side_effect=OSError("missing")))
    assert _service()._run_mpc_command("status") is None


def test_closed_watchdog_does_not_reassert_playback():
    service = _service()
    service._stop = threading.Event()
    service.player_thread = mock.Mock()
    service.player_thread.is_alive.return_value = False
    service.check_state = mock.Mock()
    assert service.close()
    service.ensure_desired_play_state()
    service.check_state.assert_not_called()


def test_get_and_set_play_state():
    service = _service()
    service._run_mpc_command = mock.Mock(side_effect=["volume: 20%\n[playing]", "stopped"])
    assert service.get_play_state() is True
    assert service.get_play_state() is False

    service._run_mpc_command.reset_mock()
    service._run_mpc_command.side_effect = None
    service._run_mpc_command.return_value = ""
    assert service.set_play_state(True) is True
    assert service.desired_play_state is True
    assert service.set_play_state(False) is True
    assert service._run_mpc_command.call_args_list == [mock.call("play"), mock.call("stop")]

    service._run_mpc_command.return_value = None
    assert service.set_play_state(True) is False
    assert service.desired_play_state is False


def test_play_index_runs_clear_add_play_and_rejects_invalid_index():
    service = _service()
    service._run_mpc_command = mock.Mock(return_value="")
    assert service.play_index(2) is True
    assert service.current_station == 1
    assert service._run_mpc_command.call_args_list == [
        mock.call("clear"),
        mock.call("add https://example.test/music"),
        mock.call("play"),
    ]
    assert service.play_index(99) is False


def test_station_navigation_wraps_in_both_directions():
    service = _service()
    service._run_mpc_command = mock.Mock(return_value="")

    assert service.previous_track() is True
    assert service.current_station == 1
    assert service.next_track() is True
    assert service.current_station == 0


def test_play_index_stops_after_failed_mpc_command():
    service = _service()
    service.desired_play_state = True
    service._run_mpc_command = mock.Mock(side_effect=["", None])

    assert service.play_index(2) is False
    assert service.current_station == 0
    assert service.desired_play_state is False
    assert service._run_mpc_command.call_args_list == [
        mock.call("clear"),
        mock.call("add https://example.test/music"),
    ]


def test_mpc_timeout_is_bounded_failure(monkeypatch):
    monkeypatch.setattr(
        mpd_service.subprocess,
        "run",
        mock.Mock(side_effect=subprocess.TimeoutExpired("mpc", mpd_service.MPC_COMMAND_TIMEOUT)),
    )
    assert _service()._run_mpc_command("play") is None


def test_mpc_timeout_arms_backoff_and_suppresses_background_polls(monkeypatch):
    now = [100.0]
    monkeypatch.setattr(mpd_service, "monotonic", lambda: now[0])
    run = mock.Mock(side_effect=subprocess.TimeoutExpired("mpc", mpd_service.MPC_COMMAND_TIMEOUT))
    monkeypatch.setattr(mpd_service.subprocess, "run", run)
    service = _service()

    assert service.get_play_state() is False
    assert run.call_count == 1
    # Immediate background polls and standby stop fail fast without spawning mpc.
    assert service.get_play_state() is False
    assert service.set_play_state(False) is False
    service.check_state(True)
    assert run.call_count == 1

    # Explicit user play/preset probes immediately even during backoff.
    assert service.play_index(1) is False
    assert run.call_count == 2  # only 'clear' ran; 'add' and 'play' were skipped

    # After backoff expires, recovery clears backoff on the first successful call.
    now[0] += mpd_service.MPC_UNHEALTHY_BACKOFF + 1.0
    run.side_effect = None
    run.return_value = subprocess.CompletedProcess([], 0, stdout="[playing]\n", stderr="")
    assert service.get_play_state() is True
    assert run.call_count == 3


def test_check_state_stops_after_status_timeout(monkeypatch):
    now = [50.0]
    monkeypatch.setattr(mpd_service, "monotonic", lambda: now[0])
    run = mock.Mock(side_effect=subprocess.TimeoutExpired("mpc", mpd_service.MPC_COMMAND_TIMEOUT))
    monkeypatch.setattr(mpd_service.subprocess, "run", run)
    service = _service()

    service.check_state(True)
    assert run.call_count == 1


def test_shipped_mpd_conf_bounds_curl_stalls():
    from pathlib import Path

    text = Path("buildroot/external/board/radio/rootfs-overlay/etc/mpd.conf").read_text(
        encoding="utf-8"
    )
    for setting in (
        'plugin          "curl"',
        "connect_timeout",
        "low_speed_limit",
        "low_speed_time",
        'tcp_keepalive   "yes"',
        "tcp_keepidle",
        "tcp_keepintvl",
    ):
        assert setting in text


def test_s50mpd_escalates_to_sigkill():
    from pathlib import Path

    text = Path("buildroot/external/board/radio/rootfs-overlay/etc/init.d/S50mpd").read_text(
        encoding="utf-8"
    )
    assert "kill -TERM" in text
    assert "kill -KILL" in text


def test_metadata_filters_status_lines_and_uses_station_logo(monkeypatch):
    service = _service()
    service.get_play_state = mock.Mock(return_value=True)
    service._run_mpc_command = mock.Mock(return_value="volume: 22%\n[playing]\nReal title\n")
    monkeypatch.setattr(mpd_service, "_logo_path", mock.Mock(return_value="/logo/news.png"))
    metadata = service.get_metadata()
    assert metadata.name == "News"
    assert metadata.title == "Real title "
    assert metadata.cover == "/logo/news.png"
    assert metadata.state is True


def test_metadata_clears_title_when_command_has_no_metadata(monkeypatch):
    service = _service()
    service.metadata.title = "stale"
    service.get_play_state = mock.Mock(return_value=False)
    service._run_mpc_command = mock.Mock(return_value=None)
    monkeypatch.setattr(mpd_service, "_logo_path", mock.Mock(return_value="logo"))
    assert service.get_metadata().title == ""


def test_check_state_reconciles_and_recovers_after_failure(monkeypatch):
    service = _service()
    service.get_play_state = mock.Mock(return_value=False)
    service.set_play_state = mock.Mock()
    service.check_state(True)
    service.set_play_state.assert_called_once_with(True)

    service.get_play_state.side_effect = RuntimeError("mpd failed")
    service.set_play_state.reset_mock()
    restart = mock.Mock()
    monkeypatch.setattr(mpd_service.utility, "restart_systemd_service", restart)
    service.check_state(True)
    assert service.set_play_state.call_args_list == [mock.call(False)]
    restart.assert_not_called()


def test_logo_path_rejects_traversal_and_prefers_managed_file(monkeypatch):
    assert mpd_service._logo_path("/module", "../secret.png") == ""
    monkeypatch.setattr(mpd_service.os.path, "isfile", mock.Mock(return_value=True))
    assert mpd_service._logo_path("/module", "station.png").endswith("logos/station.png")
