"""Web-owned publication watcher. Waiters never use the player command socket."""

from __future__ import annotations

import hashlib
import threading
from pathlib import Path
from time import monotonic
from typing import Optional

from . import remote_protocol as wire
from . import scene_protocol as protocol


class ReadModel:
    def __init__(self, root: Path = protocol.ROOT) -> None:
        self.root = root
        self.condition = threading.Condition()
        self.stop = threading.Event()
        self.snapshot: Optional[dict] = None
        self.signature: Optional[tuple] = None
        self.error = "player_unavailable"
        self.allowlist: dict[str, tuple[dict, float]] = {}
        self.thread = threading.Thread(target=self._watch, name="remote-watch", daemon=True)
        self.thread.start()

    def cursor(self) -> str:
        value = self.snapshot
        if value is None:
            return ""
        scene = value["scene"]
        state = value["state"]
        # Observed playing/source may change without a control revision.
        return hashlib.sha256(
            protocol.encode(
                [
                    value["server_instance"],
                    state,
                    scene["cursor"] if scene else 0,
                    scene["revision"] if scene else 0,
                    scene["labels"]["date"]["text"] if scene else "",
                ]
            )
        ).hexdigest()

    def _refresh(self) -> None:
        try:
            if self.root.joinpath("disabled").exists():
                protocol.read_regular(self.root / "disabled", 0)
                with self.condition:
                    self.error = "remote_disabled"
                    self.snapshot = None
                    self.signature = None
                    self.allowlist.clear()
                    self.condition.notify_all()
                return
            info = self.root.joinpath("snapshot.json").lstat()
            signature = (info.st_ino, info.st_mtime_ns, info.st_size)
            if signature == self.signature:
                return
            value = wire.loads(
                protocol.read_regular(self.root / "snapshot.json", protocol.SNAPSHOT_LIMIT)
            )
            protocol.validate_snapshot(value)
            now = monotonic()
            with self.condition:
                previous_cursor = self.cursor()
                old_instance = self.snapshot["server_instance"] if self.snapshot else None
                if old_instance != value["server_instance"]:
                    self.allowlist.clear()
                scene = value["scene"]
                if (
                    self.snapshot
                    and old_instance == value["server_instance"]
                    and scene != self.snapshot["scene"]
                ):
                    prior = self.snapshot["scene"]
                    if prior:
                        for identifier, desc in prior["assets"].items():
                            self.allowlist[identifier] = (desc, now)
                if scene:
                    for identifier, desc in scene["assets"].items():
                        self.allowlist[identifier] = (desc, now)
                self.allowlist = {
                    key: item
                    for key, item in self.allowlist.items()
                    if now - item[1] < protocol.GRACE_SECONDS
                }
                while len(self.allowlist) > protocol.STORE_COUNT:
                    del self.allowlist[min(self.allowlist, key=lambda key: self.allowlist[key][1])]
                old_error = self.error
                self.snapshot = value
                self.signature = signature
                self.error = "" if value["enabled"] else "remote_disabled"
                if self.cursor() != previous_cursor or self.error != old_error:
                    self.condition.notify_all()
        except OSError, ValueError, TypeError, KeyError, RecursionError:
            with self.condition:
                self.signature = None
                self.allowlist.clear()
                self.error = "player_unavailable"
                self.condition.notify_all()

    def _watch(self) -> None:
        while not self.stop.is_set():
            self._refresh()
            self.stop.wait(protocol.WATCH_SECONDS)

    def _code(self) -> str:
        if self.stop.is_set():
            return "shutdown"
        if self.error:
            return self.error
        value = self.snapshot
        if value is None or not 0 <= monotonic() - value["heartbeat"] <= protocol.STALE_SECONDS:
            return "player_unavailable"
        return "accepted"

    def get(
        self, cursor: str = "", wait: float = 0, cancel: Optional[threading.Event] = None
    ) -> dict:
        deadline = monotonic() + min(protocol.WAIT_SECONDS, max(0, wait))
        with self.condition:
            while (
                self._code() == "accepted"
                and cursor
                and cursor == self.cursor()
                and monotonic() < deadline
                and not (cancel and cancel.is_set())
            ):
                # A freshness deadline wakes even if the file never changes.
                assert self.snapshot is not None
                remaining = self.snapshot["heartbeat"] + protocol.STALE_SECONDS - monotonic()
                self.condition.wait(max(0.001, min(deadline - monotonic(), remaining)))
            code = "shutdown" if cancel and cancel.is_set() else self._code()
            now = monotonic()
            value = self.snapshot
            if value is None or code in ("remote_disabled", "shutdown"):
                return wire.response(code)
            data = {
                "server_instance": value["server_instance"],
                "cursor": self.cursor(),
                "changed": cursor != self.cursor(),
                "player_available": code == "accepted",
                "snapshot_age_ms": max(0, int((now - value["heartbeat"]) * 1000)),
                "scene_age_ms": max(
                    0, int((now - value["scene"]["wall_clock"]["sampled_at"]) * 1000)
                )
                if value["scene"]
                else None,
                "sent_ms": int(now * 1000),
                "state": value["state"],
                "scene": value["scene"],
            }
            return wire.response(code, data)

    def asset(self, identifier: str) -> tuple[str, Optional[dict], bytes]:
        with self.condition:
            code = self._code()
            if code != "accepted":
                return code, None, b""
            item = self.allowlist.get(identifier)
            if item is None:
                return "resync_required", None, b""
            desc = item[0]
        try:
            raw = protocol.read_asset(self.root, desc)
        except OSError, ValueError:
            return "resync_required", None, b""
        return "accepted", desc, raw

    def wake(self) -> None:
        with self.condition:
            self.condition.notify_all()

    def close(self) -> None:
        self.stop.set()
        self.wake()
        self.thread.join(timeout=1)
