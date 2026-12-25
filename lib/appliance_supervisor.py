"""Own radio.py in a separate session; restart crashes and missing/stale health.

The supervisor never belongs to the player process group it terminates. Health
ages use monotonic elapsed time since a change, not the wall clock (NTP can jump).
"""

import configparser
import logging
import os
import signal
import socket
import subprocess
import sys
import threading
from logging.handlers import RotatingFileHandler
from pathlib import Path
from time import monotonic
from typing import Callable, Optional

logger = logging.getLogger(__name__)


def probe_mpd(host: str = "127.0.0.1", port: int = 6600, timeout: float = 2.0) -> bool:
    """Return True when MPD accepts a connection and sends its protocol banner."""
    try:
        with socket.create_connection((host, port), timeout=timeout) as sock:
            sock.settimeout(timeout)
            banner = b""
            while b"\n" not in banner and len(banner) < 128:
                chunk = sock.recv(128 - len(banner))
                if not chunk:
                    break
                banner += chunk
            return banner.startswith(b"OK MPD ")
    except OSError:
        return False


def source_enabled(
    name: str,
    app_dir: Path,
    managed_path: Path = Path("/etc/radio/sources.ini"),
) -> bool:
    """Mirror radio-source-enabled: fail open unless explicitly disabled."""
    config = configparser.ConfigParser(interpolation=None)
    config.read([app_dir / "sources.conf", managed_path])
    if not config.has_option("sources", name):
        return True
    raw = config.get("sources", name).strip().lower()
    return raw not in {"false", "0", "no", "off"}


class MpdHealth:
    """Bounded MPD liveness probe and backoff-limited restart controller."""

    def __init__(
        self,
        *,
        probe: Callable[[], bool] = probe_mpd,
        restart: Optional[Callable[[], bool]] = None,
        interval: float = 10.0,
        failure_threshold: int = 3,
        initial_backoff: float = 30.0,
        max_backoff: float = 300.0,
    ) -> None:
        self.probe = probe
        self.restart = restart if restart is not None else self._default_restart
        self.interval = interval
        self.failure_threshold = failure_threshold
        self.initial_backoff = initial_backoff
        self.max_backoff = max_backoff
        self.consecutive_failures = 0
        self.next_probe_at = 0.0
        self.next_restart_at = 0.0
        self.backoff = initial_backoff

    @staticmethod
    def _default_restart() -> bool:
        try:
            result = subprocess.run(
                ["/etc/init.d/S50mpd", "restart"],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=15.0,
            )
            return result.returncode == 0
        except OSError, subprocess.TimeoutExpired:
            logger.exception("MPD restart failed")
            return False

    def tick(
        self,
        now: float,
        *,
        force_probe: bool = False,
        immediate_restart: bool = False,
    ) -> bool:
        """Probe MPD when due and restart after repeated failures.

        Returns True when a restart attempt was issued.
        """
        if not force_probe and now < self.next_probe_at:
            return False
        self.next_probe_at = now + self.interval
        if self.probe():
            if self.consecutive_failures:
                logger.warning("MPD recovered after %s failed probe(s)", self.consecutive_failures)
            self.consecutive_failures = 0
            self.backoff = self.initial_backoff
            self.next_restart_at = 0.0
            return False
        self.consecutive_failures += 1
        threshold = 1 if immediate_restart else self.failure_threshold
        if self.consecutive_failures < threshold:
            logger.warning(
                "MPD health probe failed (%s/%s)",
                self.consecutive_failures,
                self.failure_threshold,
            )
            return False
        if not immediate_restart and now < self.next_restart_at:
            return False
        logger.error(
            "MPD unresponsive after %s failed probe(s); restarting MPD",
            self.consecutive_failures,
        )
        ok = self.restart()
        if not ok:
            logger.error("MPD restart command did not succeed")
        self.consecutive_failures = 0
        self.next_restart_at = now + self.backoff
        self.backoff = min(self.max_backoff, self.backoff * 2)
        return True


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
        mpd_health: Optional[MpdHealth] = None,
    ) -> None:
        self.command = command
        self.app_dir = app_dir
        self.heartbeat = heartbeat
        self.player_pidfile = player_pidfile
        self.timeout = timeout
        self.startup_timeout = startup_timeout
        self.grace = grace
        self.watch_health = watch_health
        self.mpd_health = mpd_health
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
                now = monotonic()
                if self.watch_health and health.expired(now):
                    reason = "heartbeat_timeout"
                    logger.error("Player %s health timeout (armed=%s)", player.pid, health.armed)
                    break
                if self.mpd_health is not None and not self.stop.is_set():
                    self.mpd_health.tick(now)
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
            if reason == "heartbeat_timeout" and self.mpd_health is not None:
                self.mpd_health.tick(monotonic(), force_probe=True, immediate_restart=True)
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
    mpd_health: Optional[MpdHealth] = None
    if (
        os.environ.get("RADIO_MPD_SUPERVISE", "1").strip().lower() not in {"0", "false", "no"}
        and source_enabled("internet_radio", app_dir)
        and Path("/etc/init.d/S50mpd").exists()
    ):
        mpd_health = MpdHealth()
    supervisor = Supervisor(
        [sys.executable, str(app_dir / "radio.py")],
        app_dir,
        Path(heartbeat_path or "/tmp/radio.alive"),
        Path(os.environ.get("RADIO_PLAYER_PIDFILE", "/run/radio-player.pid")),
        timeout=float(os.environ.get("RADIO_HEARTBEAT_TIMEOUT", "30")),
        startup_timeout=float(os.environ.get("RADIO_STARTUP_TIMEOUT", "90")),
        watch_health=bool(heartbeat_path)
        and config.getboolean("watchdog", "enabled", fallback=True),
        mpd_health=mpd_health,
    )
    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, lambda _sig, _frame: supervisor.stop.set())
    supervisor.run()


if __name__ == "__main__":
    main()
