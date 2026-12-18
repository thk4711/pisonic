"""Optional bounded player publication, isolated from controls and SPI.

One encoder job and one replaceable pending scene; a separate small writer
publishes control state even while Pillow is busy. Only the metadata loop's
heartbeat is authoritative liveness: these workers cannot make a hung player
look healthy by repeatedly writing an old state.
"""

from __future__ import annotations

import grp
import logging
import os
import stat
import tempfile
import threading
from dataclasses import replace
from pathlib import Path
from time import monotonic
from typing import Optional

from display.remote_assets import AssetEncoder
from display.scene import Scene

from radio_web import scene_protocol as protocol

logger = logging.getLogger(__name__)


class Publication:
    def __init__(self, root: Path = protocol.ROOT, group: str = "radio-web") -> None:
        self.root = root
        self.gid = grp.getgrnam(group).gr_gid
        root.mkdir(mode=0o750, parents=False, exist_ok=True)
        info = root.lstat()
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid():
            raise ValueError("unsafe publication directory")
        os.chown(root, -1, self.gid)
        os.chmod(root, 0o750)
        # No scene from a previous player epoch can be served at startup.
        for path in root.iterdir():
            if (
                path.name in ("snapshot.json", "disabled")
                or protocol.DIGEST.fullmatch(path.name)
                or path.name.startswith(".tmp-")
            ):
                path.unlink()
        self.condition = threading.Condition()
        self.control_lock = threading.Lock()
        self.write_wake = threading.Event()
        self.stopped = False
        self.state: Optional[dict] = None
        self.heartbeat = 0.0
        self.pending: Optional[tuple[Scene, dict[str, bytes]]] = None
        self.ready: Optional[tuple[int, dict, dict[str, bytes]]] = None
        self.generation = 0
        self.last_key: Optional[tuple] = None
        self.current: Optional[dict] = None
        self.transport_revision = 0
        self.transport_cursor = 0
        self.source_revision: Optional[int] = None
        self.source_cursor: Optional[int] = None
        self.previous: Optional[dict] = None
        self.retained: dict[str, tuple[int, float]] = {}
        self.encoder = AssetEncoder()
        self.threads = [
            threading.Thread(target=self._generate, name="remote-assets", daemon=True),
            threading.Thread(target=self._write_loop, name="remote-publication", daemon=True),
        ]
        for thread in self.threads:
            thread.start()

    def control(self, state: dict, *, heartbeat: bool = False) -> None:
        # Never acquire the generation/atomic-publication lock on the control
        # path. Even a blocked filesystem write cannot delay audio commands.
        with self.control_lock:
            if self.stopped:
                return
            if (
                self.state is not None
                and state["server_instance"] == self.state["server_instance"]
                and state["revision"] < self.state["revision"]
            ):
                # A metadata-loop sample can arrive after a newer command's
                # publication. Keep the newer state, but accept loop liveness.
                state = self.state
            if self.state != state or heartbeat:
                self.state = dict(state)
                if heartbeat:
                    self.heartbeat = monotonic()
                self.write_wake.set()

    def submit(self, scene: Scene, backgrounds: dict[str, bytes]) -> None:
        key = (scene.server_instance, scene.cursor, scene.wall_clock.local_iso[:10])
        with self.condition:
            if self.stopped or key == self.last_key:
                return
            # Capture references to immutable bytes only, never Pillow images.
            if len(backgrounds) > 2 or sum(map(len, backgrounds.values())) > 2 * 240 * 280 * 3:
                return
            self.last_key = key
            self.generation += 1
            bounded = replace(
                scene,
                rows=tuple(
                    replace(row, text=row.text[: protocol.TEXT_CHARS + 1]) for row in scene.rows
                ),
                overlays=replace(
                    scene.overlays, toast=scene.overlays.toast[: protocol.TEXT_CHARS + 1]
                ),
            )
            self.pending = (bounded, dict(backgrounds))
            self.condition.notify_all()

    def _generate(self) -> None:
        while True:
            with self.condition:
                self.condition.wait_for(lambda: self.stopped or self.pending is not None)
                if self.stopped:
                    return
                job = self.pending
                self.pending = None
                generation = self.generation
            assert job is not None
            try:
                manifest, assets = self.encoder.encode(*job)
                with self.condition:
                    if generation == self.generation and not self.stopped:
                        self.ready = (generation, manifest, assets)
                        self.write_wake.set()
            except Exception:
                logger.exception("Remote asset generation failed; retaining complete scene")
                with self.condition:
                    if generation == self.generation:
                        self.last_key = None  # a later display sample can retry

    def _atomic(self, name: str, raw: bytes) -> None:
        fd, temporary = tempfile.mkstemp(prefix=".tmp-", dir=self.root)
        try:
            with os.fdopen(fd, "wb") as stream:
                os.fchown(stream.fileno(), -1, self.gid)
                os.fchmod(stream.fileno(), 0o640)
                stream.write(raw)
            os.replace(temporary, self.root / name)
        finally:
            if os.path.exists(temporary):
                os.unlink(temporary)

    def _prune(self, now: float) -> None:
        pinned = set()
        for scene in (self.current, self.previous):
            if scene is not None:
                pinned.update(scene["assets"])
        for identifier, (_, used) in list(self.retained.items()):
            if identifier not in pinned and now - used >= protocol.GRACE_SECONDS:
                (self.root / identifier).unlink(missing_ok=True)
                del self.retained[identifier]

    def _publish(self, ready: Optional[tuple[int, dict, dict[str, bytes]]]) -> None:
        now = monotonic()
        self._prune(now)
        candidate = None
        if ready is not None:
            generation, manifest, assets = ready
            new = {key: raw for key, raw in assets.items() if key not in self.retained}
            # Do not evict promised grace-period downloads to make room. Keep
            # the previous complete scene until a later sample can be admitted.
            if (
                len(self.retained) + len(new) > protocol.STORE_COUNT
                or sum(v[0] for v in self.retained.values()) + sum(map(len, new.values()))
                > protocol.STORE_LIMIT
            ):
                raise ValueError("publication retention budget")
            for identifier, raw in new.items():
                self._atomic(identifier, raw)
                self.retained[identifier] = (len(raw), now)
            with self.condition:
                if generation == self.generation and not self.stopped:
                    candidate = manifest
        with self.control_lock:
            state, heartbeat = self.state, self.heartbeat
        with self.condition:
            if self.stopped or state is None:
                return
            # Serialized with producer admission: no newer generation can be
            # accepted between this check and the atomic manifest replacement.
            if candidate is not None and ready is not None and ready[0] != self.generation:
                candidate = None
            if candidate is not None:
                # Date assets can change without an internal scene revision;
                # wire revisions cover every transmitted content change.
                revision = candidate["revision"]
                cursor = candidate["cursor"]
                content_changed = (
                    revision != self.source_revision
                    or self.current is None
                    or candidate["assets"] != self.current["assets"]
                )
                self.transport_revision += int(content_changed)
                self.transport_cursor += int(content_changed or cursor != self.source_cursor)
                candidate = dict(
                    candidate, revision=self.transport_revision, cursor=self.transport_cursor
                )
                self.source_revision, self.source_cursor = revision, cursor
            scene = candidate if candidate is not None else self.current
            value = {
                "version": protocol.FORMAT,
                "enabled": True,
                "server_instance": state["server_instance"],
                "state": state,
                "scene": scene,
                "heartbeat": heartbeat,
                "published_at": now,
            }
            protocol.validate_snapshot(value)
            self._atomic("snapshot.json", protocol.encode(value, protocol.SNAPSHOT_LIMIT))
            if candidate is not None:
                if self.current is None or candidate["assets"] != self.current["assets"]:
                    # Grace starts at retirement, not at last scene creation.
                    if self.previous:
                        for identifier in self.previous["assets"]:
                            length, _ = self.retained[identifier]
                            self.retained[identifier] = (length, now)
                    self.previous = self.current
                self.current = candidate
                for saved in (self.current, self.previous):
                    if saved:
                        for identifier in saved["assets"]:
                            length, _ = self.retained[identifier]
                            self.retained[identifier] = (length, now)

    def _write_loop(self) -> None:
        while True:
            self.write_wake.wait(timeout=1.0)
            self.write_wake.clear()
            with self.condition:
                if self.stopped:
                    return
                ready = self.ready
                self.ready = None
            try:
                self._publish(ready)
            except Exception:
                logger.exception("Remote publication failed; audio unaffected")
                with self.condition:
                    if ready is not None and ready[0] == self.generation:
                        self.last_key = None
                if ready is not None:
                    try:
                        self._publish(None)
                    except Exception:
                        logger.warning("Control snapshot publication also unavailable")

    def close(self, timeout: float = 2.0) -> bool:
        with self.condition:
            self.stopped = True
            self.pending = None
            self.ready = None
            self.condition.notify_all()
        self.write_wake.set()
        try:
            self.root.joinpath("snapshot.json").unlink(missing_ok=True)
        except OSError:
            logger.warning("Unable to remove remote manifest on shutdown")
        deadline = monotonic() + timeout
        for thread in self.threads:
            thread.join(max(0.0, deadline - monotonic()))
        return all(not thread.is_alive() for thread in self.threads)


def invalidate(root: Path = protocol.ROOT, group: str = "radio-web") -> None:
    """Disabled startup removes an old manifest without generating any assets."""
    try:
        gid = grp.getgrnam(group).gr_gid
        root.mkdir(mode=0o750, exist_ok=True)
        info = root.lstat()
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid():
            return
        os.chown(root, -1, gid)
        os.chmod(root, 0o750)
        (root / "snapshot.json").unlink(missing_ok=True)
        fd = os.open(root / "disabled", os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW, 0o640)
        try:
            os.fchown(fd, -1, gid)
            os.fchmod(fd, 0o640)
        finally:
            os.close(fd)
    except OSError, KeyError:
        logger.debug("Unable to invalidate old remote publication")
