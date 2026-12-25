"""Exercise real isolated child groups, not string assertions about shell code."""

import os
import signal
import socket
import subprocess
import sys
import threading
from pathlib import Path
from unittest import mock

import pytest
from appliance_supervisor import Heartbeat, MpdHealth, Supervisor, probe_mpd, source_enabled


def test_missing_and_initial_only_heartbeat_have_startup_deadline(tmp_path):
    path = tmp_path / "alive"
    health = Heartbeat(path, 0, 30, 90)
    assert not health.expired(80)
    path.touch()
    assert not health.expired(85)
    assert health.expired(91)


def test_health_age_is_monotonic_even_when_file_clock_jumps(tmp_path):
    path = tmp_path / "alive"
    path.touch()
    health = Heartbeat(path, 0, 30, 90)
    assert not health.expired(1)
    os.utime(path, (5000000000, 5000000000))
    assert not health.expired(2)
    assert health.armed
    assert health.expired(33)
    path.unlink()
    assert health.expired(34)


def supervisor(tmp_path, source):
    script = tmp_path / "player.py"
    script.write_text(source)
    return Supervisor(
        [sys.executable, str(script)],
        tmp_path,
        tmp_path / "alive",
        tmp_path / "player.pid",
        timeout=0.1,
        startup_timeout=0.1,
        grace=0.1,
    )


def test_crash_and_missing_first_heartbeat_leave_supervisor_alive(tmp_path):
    owner_group = os.getpgrp()
    app = supervisor(tmp_path, "raise SystemExit(7)")
    assert app.run_once()[0] == "process_exit"
    app = supervisor(tmp_path, "import time; time.sleep(60)")
    assert app.run_once()[0] == "heartbeat_timeout"
    assert os.getpgrp() == owner_group
    assert not app.player_pidfile.exists()


def test_stopped_app_is_dumped_killed_and_can_be_restarted(tmp_path):
    app = supervisor(
        tmp_path,
        "import faulthandler, os, signal, time\n"
        "from pathlib import Path\n"
        "trace = open('trace', 'w')\n"
        "faulthandler.register(signal.SIGUSR1, file=trace)\n"
        "Path('alive').touch()\n"
        "os.kill(os.getpid(), signal.SIGSTOP)\n"
        "time.sleep(60)\n",
    )
    assert app.run_once()[0] == "heartbeat_timeout"
    assert "player.py" in (tmp_path / "trace").read_text()
    (tmp_path / "player.py").write_text("raise SystemExit(0)")
    assert app.run_once()[0] == "process_exit"


def test_player_group_is_separate_and_unrelated_service_survives(tmp_path):
    unrelated = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
    app = supervisor(tmp_path, "import time; time.sleep(60)")
    result = []
    thread = threading.Thread(target=lambda: result.append(app.run_once()))
    try:
        # Check the session invariant at launch, without racing the short timeout.
        app.startup_timeout = 5
        thread.start()
        for _ in range(100):
            if app.player_pidfile.exists():
                break
            threading.Event().wait(0.01)
        pid = int(app.player_pidfile.read_text())
        assert os.getpgid(pid) == pid
        assert os.getpgid(pid) != os.getpgrp()
        app.stop.set()
        thread.join(5)
        assert not thread.is_alive()
        assert result[0][0] == "shutdown"
        assert unrelated.poll() is None
    finally:
        app.stop.set()
        thread.join(5)
        unrelated.terminate()
        unrelated.wait(5)


def test_pidfile_failure_does_not_orphan_player(tmp_path, monkeypatch):
    app = supervisor(tmp_path, "import time; time.sleep(60)")
    app.player_pidfile = tmp_path / "missing" / "player.pid"
    players = []
    original = subprocess.Popen

    def launch(*args, **kwargs):
        player = original(*args, **kwargs)
        players.append(player)
        return player

    monkeypatch.setattr(subprocess, "Popen", launch)
    with pytest.raises(FileNotFoundError):
        app.run_once()
    assert players[0].poll() is not None


def test_uncooperative_player_is_killed(tmp_path):
    app = Supervisor(
        [
            sys.executable,
            "-c",
            "import signal,time; signal.signal(signal.SIGTERM,signal.SIG_IGN); "
            "signal.signal(signal.SIGUSR1,signal.SIG_IGN); time.sleep(60)",
        ],
        tmp_path,
        tmp_path / "alive",
        tmp_path / "pid",
        startup_timeout=0.2,
        grace=0.1,
    )
    assert app.run_once()[0] == "heartbeat_timeout"
    assert not app.player_pidfile.exists()


def test_healthy_run_resets_backoff_and_restart_reasons_are_recorded(tmp_path):
    app = Supervisor([], tmp_path, tmp_path / "alive", tmp_path / "pid")
    app.reap_backends = mock.Mock()
    app.run_once = mock.Mock(side_effect=[("process_exit", 1), ("heartbeat_timeout", 61)])
    app.record_restart = mock.Mock()
    waits = []

    def wait(delay):
        waits.append(delay)
        if len(waits) == 2:
            app.stop.set()
        return app.stop.is_set()

    app.stop.wait = wait
    app.run()
    assert waits == [3, 3]
    assert app.record_restart.call_args_list == [
        mock.call("process_exit"),
        mock.call("heartbeat_timeout"),
    ]


def test_probe_mpd_checks_protocol_banner():
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as srv:
        srv.bind(("127.0.0.1", 0))
        srv.listen(2)
        port = srv.getsockname()[1]

        def serve(payload):
            conn, _ = srv.accept()
            with conn:
                if payload is not None:
                    conn.sendall(payload)

        t1 = threading.Thread(target=serve, args=(b"OK MPD 0.24.0\n",), daemon=True)
        t1.start()
        assert probe_mpd("127.0.0.1", port, timeout=1.0) is True
        t1.join(1.0)

        t2 = threading.Thread(target=serve, args=(b"NOT MPD\n",), daemon=True)
        t2.start()
        assert probe_mpd("127.0.0.1", port, timeout=1.0) is False
        t2.join(1.0)

    assert probe_mpd("127.0.0.1", port, timeout=0.2) is False


def test_source_enabled_mirrors_managed_override(tmp_path):
    app_dir = tmp_path / "app"
    app_dir.mkdir()
    (app_dir / "sources.conf").write_text("[sources]\ninternet_radio = true\n")
    managed = tmp_path / "sources.ini"
    assert source_enabled("internet_radio", app_dir, managed) is True
    managed.write_text("[sources]\ninternet_radio = false\n")
    assert source_enabled("internet_radio", app_dir, managed) is False
    managed.write_text("[sources]\ninternet_radio = true\n")
    assert source_enabled("internet_radio", app_dir, managed) is True


def test_mpd_health_restarts_after_threshold_with_backoff_and_resets_on_recovery():
    results = iter([False, False, False, False, False, False, True, False, False, False])
    restarts = []
    health = MpdHealth(
        probe=lambda: next(results),
        restart=lambda: restarts.append("restart") or True,
        interval=10.0,
        failure_threshold=3,
        initial_backoff=30.0,
        max_backoff=120.0,
    )
    assert health.tick(0.0) is False  # fail 1/3
    assert health.tick(5.0) is False  # skipped before interval
    assert health.tick(10.0) is False  # fail 2/3
    assert health.tick(20.0) is True  # fail 3/3 -> restart #1, next_restart_at=50
    assert len(restarts) == 1

    # Next 3 failures finish at t=50 -> allowed, backoff doubles to 60.
    assert health.tick(30.0) is False
    assert health.tick(40.0) is False
    assert health.tick(50.0) is True
    assert len(restarts) == 2
    assert health.backoff == 120.0

    # Recovery resets backoff back to initial_backoff.
    assert health.tick(60.0) is False
    assert health.consecutive_failures == 0
    assert health.backoff == 30.0

    # Immediate restart on heartbeat_timeout needs only 1 failed probe.
    assert health.tick(61.0, force_probe=True, immediate_restart=True) is True
    assert len(restarts) == 3


def test_supervisor_probes_and_restarts_mpd_on_heartbeat_timeout(tmp_path):
    mpd_health = mock.Mock()
    app = Supervisor([], tmp_path, tmp_path / "alive", tmp_path / "pid", mpd_health=mpd_health)
    app.reap_backends = mock.Mock()
    app.run_once = mock.Mock(return_value=("heartbeat_timeout", 61))
    app.record_restart = mock.Mock()

    def stop_immediately(_delay):
        app.stop.set()
        return True

    app.stop.wait = stop_immediately
    app.run()
    mpd_health.tick.assert_called_once()
    assert mpd_health.tick.call_args.kwargs == {
        "force_probe": True,
        "immediate_restart": True,
    }
