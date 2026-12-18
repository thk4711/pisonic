"""Lock-free worker progress checks and bounded, on-device recovery diagnostics."""

import faulthandler
import logging
import os
import signal
import sys
import threading
from logging.handlers import RotatingFileHandler
from time import monotonic
from typing import Callable

logger = logging.getLogger(__name__)
_trace_file = None


def configure_diagnostics() -> None:
    """Keep logs on tmpfs; retain the previous run and enable SIGUSR1 stacks."""
    global _trace_file
    log_path = os.environ.get("RADIO_APP_LOG", "/tmp/radio-app.log")
    try:
        handler = RotatingFileHandler(log_path, maxBytes=131072, backupCount=1)
        handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s"))
        logging.getLogger().addHandler(handler)
        trace_path = os.environ.get("RADIO_TRACE_LOG", "/tmp/radio-trace.log")
        if os.path.exists(trace_path):
            os.replace(trace_path, trace_path + ".1")
        _trace_file = open(trace_path, "w")
        faulthandler.enable(file=_trace_file, all_threads=True)
        faulthandler.register(signal.SIGUSR1, file=_trace_file, all_threads=True)
    except OSError:
        logger.exception("Recovery diagnostics unavailable")

    def thread_failed(args: threading.ExceptHookArgs) -> None:
        logger.critical(
            "Worker %s terminated",
            args.thread.name if args.thread else "unknown",
            exc_info=(args.exc_type, args.exc_value, args.exc_traceback)
            if args.exc_value is not None
            else None,
        )

    def main_failed(exc_type, exc_value, traceback) -> None:
        logger.critical("Application terminated", exc_info=(exc_type, exc_value, traceback))

    threading.excepthook = thread_failed
    sys.excepthook = main_failed


class WorkerProgress:
    """A worker alone writes its state; the monitor never takes backend locks.

    An intentional event/condition wait is healthy even in indefinite standby.
    Mark working *before* doing I/O, and waiting only immediately before sleep.
    Thread death is checked separately, including death while marked waiting.
    """

    def __init__(self, clock: Callable[[], float] = monotonic) -> None:
        self._clock = clock
        self.state = (False, clock())

    def working(self) -> None:
        self.state = (False, self._clock())

    def waiting(self) -> None:
        self.state = (True, self._clock())

    def stalled(self, now: float, timeout: float) -> bool:
        waiting, updated = self.state
        return not waiting and now - updated > timeout


class ApplianceWatchdog:
    """Feed the external supervisor only while every essential worker is healthy."""

    def __init__(
        self,
        feed: Callable[[], None],
        workers: list[tuple[str, threading.Thread, WorkerProgress]],
        *,
        timeout: float = 20.0,
        clock: Callable[[], float] = monotonic,
    ) -> None:
        self.feed = feed
        self.workers = workers
        self.timeout = timeout
        self.clock = clock
        self.failure = ""
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, name="appliance-health", daemon=True)

    def check(self) -> bool:
        if self.failure:
            return False
        now = self.clock()
        for name, thread, progress in self.workers:
            if not thread.is_alive():
                self.failure = f"{name} exited"
            elif progress.stalled(now, self.timeout):
                self.failure = f"{name} stalled"
            if self.failure:
                logger.error("Appliance unhealthy: %s; withholding heartbeat", self.failure)
                return False
        self.feed()
        return True

    def _run(self) -> None:
        while not self._stop.is_set():
            self.check()
            self._stop.wait(2.0)

    def start(self) -> None:
        self._thread.start()

    def close(self) -> None:
        self._stop.set()
        self._thread.join(3.0)
