"""Own radio.py in a separate session; restart crashes and missing/stale health.

The supervisor never belongs to the player process group it terminates. Health
ages use monotonic elapsed time since a change, not the wall clock (NTP can jump).
"""

import configparser
import logging
import os
import signal
import subprocess
import sys
import threading
from logging.handlers import RotatingFileHandler
from pathlib import Path
from time import monotonic
from typing import Optional

logger = logging.getLogger(__name__)


class Heartbeat:
    def __init__(self, path: Path, started: float, timeout: float, startup_timeout: float):
        self.path = path
        self.started = started
        self.timeout = timeout
        self.startup_timeout = startup_timeout
        self.changed_at = started
        self.stamp: Optional[int] = None
        self.armed = False

    def expired(self, now: float) -> bool:
        try:
            stamp = self.path.stat().st_mtime_ns
        except OSError:
            stamp = None
        if stamp is not None and stamp != self.stamp:
            # Creation during initialization is not yet proof of worker health.
            if self.stamp is not None:
                self.armed = True
            self.stamp = stamp
            self.changed_at = now
        if not self.armed:
            return now - self.started > self.startup_timeout
        return now - self.changed_at > self.timeout


class Supervisor:
    def __init__(
        self,
        command: list[str],
        app_dir: Path,
        heartbeat: Path,
        player_pidfile: Path,
        *,
        timeout: float = 30.0,
        startup_timeout: float = 90.0,
        grace: float = 5.0,
        watch_health: bool = True,
    ) -> None:
        self.command = command
        self.app_dir = app_dir
        self.heartbeat = heartbeat
        self.player_pidfile = player_pidfile
        self.timeout = timeout
        self.startup_timeout = startup_timeout
        self.grace = grace
        self.watch_health = watch_health
        self.stop = threading.Event()

    @staticmethod
    def signal_player(player: subprocess.Popen, sig: int) -> None:
        # Popen(start_new_session=True) guarantees PGID == PID, never ours.
        try:
            os.killpg(player.pid, sig)
        except ProcessLookupError:
            pass

    def terminate(self, player: subprocess.Popen, *, dump: bool = False) -> None:
        if dump and player.poll() is None:
            self.signal_player(player, signal.SIGCONT)
            # Only Python registered faulthandler. SIGUSR1 to the whole group
            # would crash media backends or mpc before diagnostics are captured.
            try:
                os.kill(player.pid, signal.SIGUSR1)
            except ProcessLookupError:
                pass
            try:
                player.wait(timeout=0.5)
            except subprocess.TimeoutExpired:
                pass
        self.signal_player(player, signal.SIGTERM)
        self.signal_player(player, signal.SIGCONT)
        try:
            player.wait(timeout=self.grace)
        except subprocess.TimeoutExpired:
            logger.error("Player did not stop; escalating to SIGKILL")
        # Also reap descendants that outlived a clean main-process exit.
        self.signal_player(player, signal.SIGKILL)
        try:
            player.wait(timeout=2.0)
        except subprocess.TimeoutExpired:
            logger.critical("Player remains unkillable (possibly kernel I/O)")
            # Never launch another hardware owner alongside an unkillable app.
            while player.poll() is None and not self.stop.wait(1.0):
                pass

    def run_once(self) -> tuple[str, float]:
        if self.watch_health:
            self.heartbeat.unlink(missing_ok=True)
        started = monotonic()
        health = Heartbeat(self.heartbeat, started, self.timeout, self.startup_timeout)
        player = subprocess.Popen(
            self.command,
            cwd=self.app_dir,
            start_new_session=True,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        try:
            temporary = self.player_pidfile.with_suffix(".new")
            temporary.write_text(f"{player.pid}\n", encoding="ascii")
            temporary.replace(self.player_pidfile)
            logger.warning("Player started: pid=%s", player.pid)
            reason = "process_exit"
            while player.poll() is None:
                if self.stop.is_set():
                    reason = "shutdown"
                    break
                if self.watch_health and health.expired(monotonic()):
                    reason = "heartbeat_timeout"
                    logger.error("Player %s health timeout (armed=%s)", player.pid, health.armed)
                    break
                self.stop.wait(0.5)
            self.terminate(player, dump=reason == "heartbeat_timeout")
            logger.warning(
                "Player ended: pid=%s rc=%s reason=%s", player.pid, player.returncode, reason
            )
            return reason, monotonic() - started
        finally:
            if player.poll() is None:
                self.terminate(player)
            self.player_pidfile.unlink(missing_ok=True)

    def reap_backends(self) -> None:
        # These names have no other legitimate owner on the appliance.
        for sig in ("-TERM", "-KILL"):
            try:
                subprocess.run(
                    ["killall", sig, "shairport-sync", "nqptp", "go-librespot"],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    timeout=2.0,
                )
            except OSError, subprocess.TimeoutExpired:
                logger.exception("Backend cleanup failed")
            if sig == "-TERM":
                self.stop.wait(1.0)

    def record_restart(self, reason: str) -> None:
        try:
            subprocess.run(
                [
                    sys.executable,
                    "-m",
                    "radio_web.operational_summary",
                    "restart",
                    "--reason",
                    reason,
                ],
                cwd=self.app_dir,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=5.0,
            )
        except OSError, subprocess.TimeoutExpired:
            logger.exception("Unable to record restart")

    def run(self) -> None:
        backoff = 3.0
        while not self.stop.is_set():
            self.reap_backends()
            if self.stop.is_set():
                break
            reason, duration = self.run_once()
            if reason == "shutdown" or self.stop.is_set():
                break
            self.record_restart(reason)
            if duration >= 60.0:
                backoff = 3.0
            logger.warning("Restarting in %ss", backoff)
            self.stop.wait(backoff)
            backoff = min(60.0, backoff * 2)
        self.reap_backends()


def main() -> None:
    handler = RotatingFileHandler(
        os.environ.get("RADIO_SUPERVISOR_LOG", "/tmp/radio-supervisor.log"),
        maxBytes=65536,
        backupCount=1,
    )
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s: %(message)s"))
    logging.basicConfig(level=logging.INFO, handlers=[handler])
    app_dir = Path(os.environ.get("RADIO_APP_DIR", "/opt/pisonic"))
    config = configparser.ConfigParser(interpolation=None)
    config.read([app_dir / "radio.conf", "/etc/radio/device.ini"])
    heartbeat_path = os.environ.get("RADIO_HEARTBEAT_FILE", "/tmp/radio.alive")
    supervisor = Supervisor(
        [sys.executable, str(app_dir / "radio.py")],
        app_dir,
        Path(heartbeat_path or "/tmp/radio.alive"),
        Path(os.environ.get("RADIO_PLAYER_PIDFILE", "/run/radio-player.pid")),
        timeout=float(os.environ.get("RADIO_HEARTBEAT_TIMEOUT", "30")),
        startup_timeout=float(os.environ.get("RADIO_STARTUP_TIMEOUT", "90")),
        watch_health=bool(heartbeat_path)
        and config.getboolean("watchdog", "enabled", fallback=True),
    )
    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, lambda _sig, _frame: supervisor.stop.set())
    supervisor.run()


if __name__ == "__main__":
    main()
