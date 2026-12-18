"""Real worker/read-model tests with small temporary volatile stores."""

import grp
import json
import os
import threading
from dataclasses import replace
from time import monotonic, sleep

import pytest
from display.remote_assets import AssetEncoder
from remote_publication import Publication, invalidate
from test_remote_assets import recording

from radio_web import remote_protocol as wire
from radio_web import scene_protocol as protocol
from radio_web.remote_read_model import ReadModel


def state(revision=1):
    return {
        "server_instance": "player-test",
        "revision": revision,
        "volume_generation": revision,
        "power_generation": 1,
        "source_generation": 1,
        "volume": 25,
        "power": True,
        "preset": 1,
        "active_source": "mpd",
        "playing": True,
    }


def eventually(predicate, timeout=3):
    deadline = monotonic() + timeout
    while monotonic() < deadline:
        if predicate():
            return
        sleep(0.005)
    assert predicate(), "condition did not become true"


@pytest.fixture
def publication(tmp_path):
    group = grp.getgrgid(os.getgid()).gr_name
    publisher = Publication(tmp_path / "remote", group)
    model = ReadModel(publisher.root)
    publisher.control(state(), heartbeat=True)
    try:
        yield publisher, model
    finally:
        model.close()
        assert publisher.close()


def test_assets_precede_atomic_manifest_permissions_and_repeated_content(publication):
    publisher, model = publication
    scene, assets = recording(now=monotonic())
    publisher.submit(scene, assets)
    eventually(lambda: model.get().get("data", {}).get("scene") is not None)
    value = model.get()["data"]
    assert value["player_available"]
    assert publisher.root.stat().st_mode & 0o777 == 0o750
    for path in publisher.root.iterdir():
        assert path.stat().st_mode & 0o777 == 0o640
        assert path.stat().st_gid == os.getgid()
    for identifier, desc in value["scene"]["assets"].items():
        assert protocol.read_asset(publisher.root, desc)
        assert model.asset(identifier)[0] == "accepted"
    before = {
        p.name: p.stat().st_mtime_ns for p in publisher.root.iterdir() if p.name != "snapshot.json"
    }
    publisher.submit(scene, assets)
    publisher.control(state(2), heartbeat=True)
    eventually(lambda: model.get()["data"]["state"]["revision"] == 2)
    after = {
        p.name: p.stat().st_mtime_ns for p in publisher.root.iterdir() if p.name != "snapshot.json"
    }
    assert before == after
    assert model.get()["data"]["scene"]["overlays"]["toast_until"] == scene.overlays.toast_until


def test_slow_generation_does_not_delay_control_and_superseded_job_is_discarded(publication):
    publisher, model = publication
    entered, release = threading.Event(), threading.Event()
    original = publisher.encoder.encode

    def slow(scene, assets):
        if scene.revision == 1:
            entered.set()
            assert release.wait(3)
        return original(scene, assets)

    publisher.encoder.encode = slow
    first, assets = recording(now=monotonic())
    publisher.submit(first, assets)
    assert entered.wait(1)
    try:
        publisher.submit(replace(first, revision=2, cursor=2), assets)
        publisher.submit(replace(first, revision=3, cursor=3), assets)
        publisher.control(state(7), heartbeat=True)
        eventually(lambda: model.get().get("data", {}).get("state", {}).get("revision") == 7)
        assert model.get()["data"]["scene"] is None
        assert publisher.pending[0].revision == 3
    finally:
        release.set()
    eventually(lambda: model.get()["data"]["scene"] is not None)
    assert model.get()["data"]["scene"]["revision"] == 1
    assert publisher.source_revision == 3


def test_failed_generation_keeps_previous_scene_and_control_liveness(publication):
    publisher, model = publication
    scene, assets = recording(now=monotonic())
    publisher.submit(scene, assets)
    eventually(lambda: model.get().get("data", {}).get("scene") is not None)
    prior = model.get()["data"]["scene"]
    publisher.submit(replace(scene, revision=2, cursor=2), {"art": b"broken"})
    # Change the identity so the encoder cannot reuse the valid cached bytes.
    publisher.submit(replace(scene, revision=3, cursor=3, background="broken"), {"broken": b"bad"})
    eventually(lambda: publisher.last_key is None)
    publisher.control(state(8), heartbeat=True)
    eventually(lambda: model.get()["data"]["state"]["revision"] == 8)
    assert model.get()["data"]["scene"] == prior


def test_wait_timeout_liveness_staleness_shutdown_and_instance_restart(publication, monkeypatch):
    publisher, model = publication
    eventually(lambda: model.get()["code"] == "accepted")
    cursor = model.get()["data"]["cursor"]
    start = monotonic()
    result = model.get(cursor, 0.06)
    assert monotonic() - start >= 0.05
    assert not result["data"]["changed"]
    assert result["data"]["sent_ms"] >= int(start * 1000)
    monkeypatch.setattr(protocol, "STALE_SECONDS", 0.05)
    eventually(lambda: model.get()["code"] == "player_unavailable")
    assert not model.get()["data"]["player_available"]
    monkeypatch.setattr(protocol, "STALE_SECONDS", 10)
    results = []
    waiter = threading.Thread(target=lambda: results.append(model.get(cursor, 10)))
    waiter.start()
    model.close()
    waiter.join(1)
    assert not waiter.is_alive()
    assert results[0]["code"] == "shutdown"


def test_restart_and_disabled_marker_never_serve_old_player(publication):
    publisher, model = publication
    publisher.submit(*recording(now=monotonic()))
    eventually(lambda: model.get().get("data", {}).get("scene") is not None)
    publisher.close()
    eventually(lambda: model.get()["code"] == "player_unavailable")
    group = grp.getgrgid(os.getgid()).gr_name
    invalidate(publisher.root, group)
    eventually(lambda: model.get()["code"] == "remote_disabled")
    replacement = Publication(publisher.root, group)
    try:
        replacement.control(state() | {"server_instance": "new-player"}, heartbeat=True)
        eventually(lambda: model.get().get("data", {}).get("server_instance") == "new-player")
        assert model.get()["data"]["scene"] is None
        assert not model.allowlist
    finally:
        replacement.close()


def test_invalid_publication_and_missing_corrupt_assets_fail_closed(publication):
    publisher, model = publication
    publisher.submit(*recording(now=monotonic()))
    eventually(lambda: model.get().get("data", {}).get("scene") is not None)
    identifier = model.get()["data"]["scene"]["background"]
    (publisher.root / identifier).write_bytes(b"corrupt")
    assert model.asset(identifier)[0] == "resync_required"
    (publisher.root / identifier).unlink()
    assert model.asset(identifier)[0] == "resync_required"
    assert model.asset("0" * 64)[0] == "resync_required"
    publisher.close()
    (publisher.root / "snapshot.json").write_text('{"duplicate":1,"duplicate":2}')
    model._refresh()
    assert model.get()["code"] == "player_unavailable"


def test_retention_is_bounded_and_current_previous_are_pinned(publication, monkeypatch):
    publisher, model = publication
    scene, assets = recording(now=monotonic())
    for number in range(1, 5):
        publisher.submit(
            replace(scene, revision=number, cursor=number, background=str(number)),
            {str(number): bytes((number * 32, 0, 0)) * (240 * 280)},
        )
        eventually(
            lambda number=number: (
                (model.get().get("data", {}).get("scene") or {}).get("revision") == number
            )
        )
    assert len(publisher.retained) <= protocol.STORE_COUNT
    old = (
        set(publisher.retained)
        - set(publisher.current["assets"])
        - set(publisher.previous["assets"])
    )
    assert old
    publisher._prune(monotonic() + protocol.GRACE_SECONDS + 1)
    assert not old.intersection(publisher.retained)
    assert all((publisher.root / key).exists() for key in publisher.current["assets"])


def test_unsafe_directory_is_rejected(tmp_path):
    target = tmp_path / "target"
    target.mkdir()
    link = tmp_path / "link"
    link.symlink_to(target, target_is_directory=True)
    with pytest.raises(ValueError):
        Publication(link, grp.getgrgid(os.getgid()).gr_name)


def test_atomic_write_failure_preserves_last_manifest_and_retry(publication, monkeypatch):
    publisher, model = publication
    publisher.submit(*recording(now=monotonic()))
    eventually(lambda: model.get().get("data", {}).get("scene") is not None)
    before = (publisher.root / "snapshot.json").read_bytes()
    original = publisher._atomic
    attempted = threading.Event()

    def fail(name, raw):
        attempted.set()
        raise OSError("tmpfs full")

    monkeypatch.setattr(publisher, "_atomic", fail)
    publisher.control(state(9), heartbeat=True)
    assert attempted.wait(1)
    assert (publisher.root / "snapshot.json").read_bytes() == before
    monkeypatch.setattr(publisher, "_atomic", original)
    publisher.control(state(10), heartbeat=True)
    eventually(lambda: model.get()["data"]["state"]["revision"] == 10)


def test_slow_atomic_write_never_holds_control_admission_lock(publication, monkeypatch):
    publisher, model = publication
    eventually(lambda: model.get()["code"] == "accepted")
    entered, release, submitted = threading.Event(), threading.Event(), threading.Event()
    original = publisher._atomic

    def slow(name, raw):
        entered.set()
        assert release.wait(2)
        original(name, raw)

    monkeypatch.setattr(publisher, "_atomic", slow)
    publisher.control(state(2), heartbeat=True)
    assert entered.wait(1)
    thread = threading.Thread(target=lambda: (publisher.control(state(3)), submitted.set()))
    thread.start()
    try:
        assert submitted.wait(0.5)
    finally:
        release.set()
        thread.join(1)
    eventually(lambda: model.get()["data"]["state"]["revision"] == 3)


def test_retention_pressure_rejects_new_scene_without_evicting_promised_assets(
    publication, monkeypatch
):
    publisher, model = publication
    scene, assets = recording(now=monotonic())
    publisher.submit(scene, assets)
    eventually(lambda: model.get().get("data", {}).get("scene") is not None)
    prior = model.get()["data"]["scene"]
    monkeypatch.setattr(protocol, "STORE_LIMIT", sum(v[0] for v in publisher.retained.values()))
    publisher.submit(
        replace(scene, revision=2, cursor=2, background="new"),
        {"new": bytes((0, 0, 0)) * (240 * 280)},
    )
    eventually(lambda: publisher.last_key is None)
    assert model.get()["data"]["scene"] == prior
    assert all((publisher.root / key).exists() for key in prior["assets"])


def test_changed_player_instance_wakes_waiter_and_clears_old_allowlist(publication):
    publisher, model = publication
    publisher.submit(*recording(now=monotonic()))
    eventually(lambda: model.get().get("data", {}).get("scene") is not None)
    cursor = model.get()["data"]["cursor"]
    results = []
    waiter = threading.Thread(target=lambda: results.append(model.get(cursor, 10)))
    waiter.start()
    publisher.close()
    replacement = Publication(publisher.root, grp.getgrgid(os.getgid()).gr_name)
    try:
        replacement.control(state() | {"server_instance": "new-instance"}, heartbeat=True)
        eventually(lambda: model.get().get("data", {}).get("server_instance") == "new-instance")
        waiter.join(1)
        assert not waiter.is_alive()
        assert model.cursor() != cursor
        assert not model.allowlist
    finally:
        replacement.close()


def test_watcher_latency_and_idle_cpu_sample(publication):
    from statistics import median
    from time import process_time

    publisher, model = publication
    eventually(lambda: model.get()["code"] == "accepted")
    samples = []
    for revision in range(2, 12):
        start = monotonic()
        publisher.control(state(revision), heartbeat=True)
        eventually(lambda revision=revision: model.get()["data"]["state"]["revision"] == revision)
        samples.append((monotonic() - start) * 1000)
    start, cpu = monotonic(), process_time()
    sleep(0.5)
    cpu_percent = 100 * (process_time() - cpu) / (monotonic() - start)
    print(
        f"watcher host: median={median(samples):.2f}ms max={max(samples):.2f}ms idle_process_cpu={cpu_percent:.2f}%"
    )
    assert model.thread.is_alive()


def test_midnight_date_advances_wire_scene_and_update_cursor(publication):
    publisher, model = publication
    scene, assets = recording(now=monotonic())
    publisher.submit(scene, assets)
    eventually(lambda: model.get().get("data", {}).get("scene") is not None)
    cursor = model.cursor()
    tomorrow = replace(
        scene, wall_clock=replace(scene.wall_clock, local_iso="2026-10-22T00:00:00+00:00")
    )
    publisher.submit(tomorrow, assets)
    eventually(lambda: model.get()["data"]["scene"]["revision"] == 2)
    assert model.cursor() != cursor
    assert model.get()["data"]["scene"]["labels"]["date"]["text"] != "Wed 21 Oct"


def test_delayed_metadata_heartbeat_cannot_overwrite_newer_control(publication):
    publisher, model = publication
    publisher.control(state(20))
    publisher.control(state(2), heartbeat=True)
    eventually(lambda: model.get().get("data", {}).get("state", {}).get("revision") == 20)
    assert model.get()["data"]["player_available"]
