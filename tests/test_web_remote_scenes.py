"""Real HTTP presentation transport, independent of the real command socket."""

import grp
import json
import os
import threading
from dataclasses import replace
from http.client import HTTPConnection
from time import monotonic
from unittest import mock

import pytest
from remote_publication import Publication, invalidate
from test_radio_controller import close_controllers
from test_remote_assets import recording
from test_remote_control import command
from test_remote_publication import eventually, state
from test_web_remote_api import api as api_fixture
from test_web_remote_api import http

from radio_web import remote_protocol as wire
from radio_web import route_remote, routes, server
from radio_web import scene_protocol as protocol
from radio_web.remote_read_model import ReadModel

api = api_fixture


def request(address, path, headers=None, method="GET"):
    client = HTTPConnection(*address, timeout=12)
    try:
        client.request(method, wire.PREFIX + "/" + path, headers=headers or {})
        result = client.getresponse()
        return result.status, dict(result.getheaders()), result.read()
    finally:
        client.close()


@pytest.fixture
def transport(tmp_path):
    publisher = Publication(tmp_path / "remote", grp.getgrgid(os.getgid()).gr_name)
    model = ReadModel(publisher.root)
    listener = server._Server(("127.0.0.1", 0), server.Handler, remote_model=model)
    thread = threading.Thread(target=listener.serve_forever, daemon=True)
    thread.start()
    publisher.control(state(), heartbeat=True)
    publisher.submit(*recording(now=monotonic()))
    eventually(lambda: model.get().get("data", {}).get("scene") is not None)
    try:
        yield publisher, model, listener, listener.server_address
    finally:
        listener.shutdown()
        listener.server_close()
        thread.join(1)
        model.close()
        publisher.close()


def test_scene_download_cache_headers_checksum_and_no_command_socket(transport, monkeypatch):
    publisher, model, _, address = transport
    monkeypatch.setattr(
        route_remote, "exchange", mock.Mock(side_effect=AssertionError("command socket"))
    )
    status, headers, body = request(address, "scene")
    assert status == 200 and headers["Cache-Control"] == "no-store"
    data = json.loads(body)["data"]
    assert data["player_available"]
    identifier = data["scene"]["background"]
    status, headers, raw = request(address, "assets/" + identifier)
    assert status == 200
    assert int(headers["Content-Length"]) == len(raw)
    assert raw == protocol.read_asset(publisher.root, data["scene"]["assets"][identifier])
    assert "immutable" in headers["Cache-Control"]
    assert headers["ETag"] == '"' + identifier + '"'
    assert headers["X-Content-SHA256"] == data["scene"]["assets"][identifier]["sha256"]
    assert "Access-Control-Allow-Origin" not in headers
    status, _, raw = request(address, "assets/" + identifier, {"If-None-Match": headers["ETag"]})
    assert status == 304 and raw == b""
    status, _, body = request(address, "updates?wait_ms=0&cursor=" + data["cursor"])
    assert status == 200 and not json.loads(body)["data"]["changed"]


@pytest.mark.parametrize(
    "path",
    [
        "assets/../snapshot.json",
        "assets/%2e%2e%2fsnapshot.json",
        "assets/" + "0" * 65,
        "assets/" + "G" * 64,
        "scene?extra=1",
        "updates?wait_ms=10001",
        "updates?wait_ms=-1",
        "updates?wait_ms=NaN",
        "updates?wait_ms=1&wait_ms=2",
        "updates?cursor=x&cursor=y",
        "updates?cursor=x&wait_ms=0&extra=1",
        "updates?cursor=%00",
        "updates?cursor=" + "x" * 257,
    ],
)
def test_strict_queries_and_opaque_asset_paths(transport, path):
    assert request(transport[3], path)[0] == 400


def test_missing_evicted_and_corrupt_assets_trigger_resync(transport):
    publisher, model, _, address = transport
    assert json.loads(request(address, "assets/" + "0" * 64)[2])["code"] == "resync_required"
    identifier = model.get()["data"]["scene"]["background"]
    (publisher.root / identifier).write_bytes(b"corrupt")
    assert request(address, "assets/" + identifier)[0] == 409


def test_long_poll_wakes_for_control_and_expired_events_keep_original_deadlines(transport):
    publisher, model, _, address = transport
    scene = model.get()["data"]["scene"]
    cursor = model.get()["data"]["cursor"]
    results = []
    started = threading.Event()

    def poll():
        started.set()
        results.append(request(address, "updates?cursor=" + cursor))

    thread = threading.Thread(target=poll)
    thread.start()
    assert started.wait(1)
    publisher.control(state(3), heartbeat=True)
    thread.join(2)
    assert not thread.is_alive()
    data = json.loads(results[0][2])["data"]
    assert data["changed"] and data["state"]["revision"] == 3
    assert data["scene"]["overlays"] == scene["overlays"]
    # A late join does not get a new toast start/deadline.
    old, assets = recording(revision=4, now=monotonic() - 30)
    publisher.submit(old, assets)
    eventually(lambda: model.get()["data"]["scene"]["revision"] == 2)
    joined = json.loads(request(address, "scene")[2])["data"]["scene"]
    assert joined["overlays"]["toast_until"] < monotonic()
    assert joined["overlays"]["volume_until"] < monotonic()


def test_waiter_and_download_limits_leave_command_slots_available(transport, api, monkeypatch):
    publisher, model, _, address = transport
    controller, command_address, _ = api
    monkeypatch.setattr(route_remote, "WAITERS", threading.BoundedSemaphore(1))
    monkeypatch.setattr(route_remote, "DOWNLOADS", threading.BoundedSemaphore(1))
    cursor = model.get()["data"]["cursor"]
    entered = threading.Event()
    original = model.get

    def get(*args):
        entered.set()
        return original(*args)

    monkeypatch.setattr(model, "get", get)
    thread = threading.Thread(target=lambda: request(address, "updates?cursor=" + cursor))
    thread.start()
    assert entered.wait(1)
    try:
        assert request(address, "updates?cursor=" + cursor)[0] == 503
        assert route_remote.DOWNLOADS.acquire(blocking=False)
        try:
            identifier = original()["data"]["scene"]["background"]
            assert request(address, "assets/" + identifier)[0] == 503
            # A real command-socket exchange is independent of both pools.
            assert http(command_address, "state")[0] == 200
            instance = controller.control_state.server_instance
            session = http(
                command_address, "sessions", {"server_instance": instance, "client_id": "poll-test"}
            )[1]["data"]
            acquire = command(
                session,
                1,
                "volume_acquire",
                {
                    "volume_generation": controller.control_state.volume_generation,
                    "previous": 23,
                    "position": 26,
                },
            )
            status, acquired = http(command_address, "commands", acquire)
            assert status == 200
            volume = command(
                session, 2, "volume", {"token": acquired["data"]["token"], "level": 32}
            )
            assert http(command_address, "commands", volume)[0] == 200
            assert http(command_address, "state")[1]["data"]["volume"] == 32
        finally:
            route_remote.DOWNLOADS.release()
    finally:
        publisher.control(state(9), heartbeat=True)
        thread.join(2)
    assert not thread.is_alive()


def test_shutdown_cancels_waiter_without_waiting_ten_seconds(transport, monkeypatch):
    _, model, listener, address = transport
    cursor = model.get()["data"]["cursor"]
    entered = threading.Event()
    original = model.get

    def get(*args):
        entered.set()
        return original(*args)

    monkeypatch.setattr(model, "get", get)
    results = []
    thread = threading.Thread(
        target=lambda: results.append(request(address, "updates?cursor=" + cursor))
    )
    thread.start()
    assert entered.wait(1)
    start = monotonic()
    listener.shutdown()
    thread.join(1)
    assert not thread.is_alive() and monotonic() - start < 1.5
    assert json.loads(results[0][2])["code"] == "shutdown"


def test_disabled_mode_no_assets_and_explicit_http_disabled(tmp_path):
    root = tmp_path / "remote"
    invalidate(root, grp.getgrgid(os.getgid()).gr_name)
    assert [p.name for p in root.iterdir()] == ["disabled"]
    model = ReadModel(root)
    try:
        eventually(lambda: model.get()["code"] == "remote_disabled")
        for path in ("scene", "updates", "assets/" + "0" * 64):
            result = route_remote.resolve(
                routes.Request("GET", wire.PREFIX + "/" + path, remote_model=model)
            )
            assert result[0] == 404
    finally:
        model.close()


def test_lan_listeners_share_model_and_closing_one_does_not_stop_watcher(transport):
    _, model, _, _ = transport
    other = server._Server(("127.0.0.1", 0), server.Handler, remote_model=model)
    other.server_close()
    assert not model.stop.is_set()
    assert model.get()["code"] == "accepted"


def test_failed_bind_closes_owned_watcher(transport, monkeypatch):
    _, _, _, address = transport
    models = []
    original = server.remote_read_model.ReadModel

    def create():
        model = original()
        models.append(model)
        return model

    monkeypatch.setattr(server.remote_read_model, "ReadModel", create)
    with pytest.raises(OSError):
        server._Server(address, server.Handler)
    assert models and not models[0].thread.is_alive()
