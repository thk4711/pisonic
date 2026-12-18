"""Real localhost HTTP → Unix socket → fake appliance integration, plus validation."""

import grp
import json
import os
import socket
import tempfile
import threading
from http.client import HTTPConnection
from unittest import mock

import pytest
from playback_control_server import PlaybackControlServer
from test_radio_controller import _controller, close_controllers
from test_remote_control import command

from radio_web import auth, player_protocol, route_remote, routes, server
from radio_web import remote_protocol as wire


@pytest.fixture
def api(monkeypatch):
    _, controller = _controller(monkeypatch)
    controller._remote.enabled = True
    monkeypatch.setattr(server, "_wlan_ipv4", lambda: None)
    monkeypatch.setattr(route_remote, "REQUESTS", wire.TokenBucket(100, 100))
    monkeypatch.setattr(route_remote, "SLOTS", threading.BoundedSemaphore(8))
    # macOS Unix socket pathname limit needs a short temporary directory.
    with tempfile.TemporaryDirectory() as directory:
        path = os.path.join(directory, "control.sock")
        monkeypatch.setattr(player_protocol, "SOCKET_PATH", path)
        listener = PlaybackControlServer(
            controller.handle_playback_action,
            socket_path=path,
            group_name=grp.getgrgid(os.getgid()).gr_name,
            remote_handler=controller._remote.handle,
        )
        listener.start()
        instances = server.serve(port=0, forever=False)
        try:
            yield controller, instances[0].server_address, path
        finally:
            for instance in instances:
                instance.shutdown()
                instance.server_close()
            listener.close()


def http(address, operation, payload=None, *, method=None, headers=None):
    connection = HTTPConnection(*address, timeout=3)
    body = json.dumps(payload).encode() if payload is not None else None
    try:
        connection.request(
            method or ("POST" if payload is not None else "GET"),
            wire.PREFIX + "/" + operation,
            body,
            headers or {"Content-Type": "application/json"},
        )
        result = connection.getresponse()
        content = result.read()
        assert result.getheader("Cache-Control") == "no-store"
        assert result.getheader("Access-Control-Allow-Origin") is None
        return result.status, json.loads(content)
    finally:
        connection.close()


def test_end_to_end_public_session_command_retry_state_time_and_v1(api, monkeypatch):
    controller, address, _ = api
    monkeypatch.setattr(auth, "require_auth", mock.Mock(side_effect=AssertionError("admin auth")))
    status, caps = http(address, "capabilities")
    assert status == 200
    assert caps["data"]["volume_ceiling"] == 100
    assert caps["data"]["scene_format"] is None
    status, registered = http(
        address,
        "sessions",
        {
            "server_instance": caps["data"]["server_instance"],
            "client_id": "remote-http",
        },
    )
    assert status == 200
    request = command(
        registered["data"],
        1,
        "preset",
        {
            "index": 4,
            "preset_revision": caps["data"]["preset_revision"],
        },
    )
    status, accepted = http(address, "commands", request)
    assert status == 200 and accepted["data"]["state"]["preset"] == 4
    # A new HTTP listener models web-process state loss; player owns the ticket.
    replacement = server.serve(port=0, forever=False)
    try:
        assert http(replacement[0].server_address, "commands", request) == (200, accepted)
    finally:
        for instance in replacement:
            instance.shutdown()
            instance.server_close()
    controller.mpd.play_index.assert_called_once_with(4)
    status, state = http(address, "state")
    assert status == 200 and state["data"]["preset"] == 4
    assert "volume_token" not in state["data"]
    status, timing = http(address, "time")
    assert status == 200 and timing["data"]["received_ms"] <= timing["data"]["sent_ms"]
    connection = HTTPConnection(*address, timeout=3)
    try:
        connection.request(
            "POST", "/api/v1/player/play", "{}", {"Content-Type": "application/json"}
        )
        response = connection.getresponse()
        assert response.status == 200
        assert set(json.loads(response.read())) == {"ok", "code", "message", "source"}
    finally:
        connection.close()


def test_disabled_controls_and_unpublished_presentation_routes(api):
    controller, address, _ = api
    controller._remote.enabled = False
    for operation in ("capabilities", "state", "time"):
        assert http(address, operation)[0] == 404
    for operation in ("scene", "updates"):
        assert http(address, operation)[1]["code"] == "player_unavailable"
    assert http(address, "assets/test")[1]["code"] == "invalid_request"
    assert http(address, "state", method="OPTIONS")[0] == 405


@pytest.mark.parametrize(
    "body,code",
    [
        (b'{"client_id":"one","client_id":"two"}', "invalid_json"),
        (b'{"x":NaN}', "invalid_json"),
        (b'{"x":1e999}', "invalid_request"),
        (b"\xff", "invalid_json"),
        (b"[]", "invalid_request"),
        (b"null", "invalid_request"),
        (b"{}", "invalid_request"),
        (b"{", "invalid_json"),
    ],
)
def test_bad_json_never_contacts_player(monkeypatch, body, code):
    exchange = mock.Mock()
    monkeypatch.setattr(route_remote, "exchange", exchange)
    result = routes.resolve(
        routes.Request("POST", wire.PREFIX + "/commands", media_type="application/json", body=body)
    )
    assert json.loads(result[2])["code"] == code
    exchange.assert_not_called()


@pytest.mark.parametrize(
    "change",
    [
        {"sequence": True},
        {"sequence": 0},
        {"sequence": 2**53},
        {"sequence": 1.5},
        {"client_id": "bad space"},
        {"command_id": "x" * 129},
        {"extra": 1},
        {"action": []},
        {"action": "unknown"},
        {"args": {"on": 1}},
        {"args": {"on": True, "extra": 1}},
        {"args": []},
    ],
)
def test_typed_command_validation(change):
    data = {"server_instance": "server", "client_id": "client", "session_id": "session"}
    request = command(data, 1, "power", {"on": True}) | change
    with pytest.raises(wire.ProtocolError):
        wire.validate("commands", request)


@pytest.mark.parametrize(
    "action,args",
    [
        ("preset", {"index": 0, "preset_revision": "rev"}),
        ("preset", {"index": True, "preset_revision": "rev"}),
        ("preset", {"index": 7, "preset_revision": "rev"}),
        ("volume", {"level": -1, "token": "token"}),
        ("volume", {"level": 101, "token": "token"}),
        ("volume", {"level": 1.5, "token": "token"}),
        ("volume", {"level": 1, "token": ""}),
        ("volume_acquire", {"volume_generation": 0, "previous": True, "position": 25}),
        ("volume_acquire", {"volume_generation": 0, "previous": 30, "position": float("inf")}),
        ("volume_acquire", {"volume_generation": -1, "previous": 30, "position": 25}),
    ],
)
def test_action_specific_bounds(action, args):
    data = {"server_instance": "server", "client_id": "client", "session_id": "session"}
    with pytest.raises(wire.ProtocolError):
        wire.validate("commands", command(data, 1, action, args))


def test_http_size_media_query_and_rate_limits(api, monkeypatch):
    _, address, _ = api
    assert http(address, "commands", {}, headers={"Content-Type": "text/plain"})[0] == 415
    assert http(address, "commands", {"oversized": "x" * 2048})[0] == 413
    assert http(address, "state?extra=1")[0] == 400
    assert http(address, "state", {}, method="GET")[0] == 400
    monkeypatch.setattr(route_remote.REQUESTS, "take", lambda: False)
    assert http(address, "state")[0] == 429


def test_http_duplicate_content_headers_and_transfer_encoding(api):
    _, address, _ = api
    for headers, expected in [
        ([("Content-Length", "2"), ("Content-Length", "2")], 400),
        ([("Content-Length", "-1")], 400),
        ([("Transfer-Encoding", "chunked")], 400),
        (
            [
                ("Content-Type", "application/json"),
                ("Content-Type", "application/json"),
                ("Content-Length", "2"),
            ],
            415,
        ),
    ]:
        connection = HTTPConnection(*address, timeout=3)
        try:
            connection.putrequest("POST", wire.PREFIX + "/commands")
            for name, value in headers:
                connection.putheader(name, value)
            connection.endheaders(b"{}")
            response = connection.getresponse()
            assert response.status == expected
            assert json.loads(response.read())["version"] == 2
        finally:
            connection.close()


def test_unix_v2_rejects_bad_envelope_and_returns_disabled(api):
    controller, _, path = api
    controller._remote.enabled = False
    for request, code in [
        (b'{"version":2,"operation":"state","payload":{}}\n', "remote_disabled"),
        (b'{"version":3,"operation":"state","payload":{}}\n', "invalid_request"),
        (b'{"version":2,"operation":"state","operation":"time","payload":{}}\n', "invalid_json"),
        (b'{"version":2,"operation":"state","payload":{"extra":1}}\n', "invalid_request"),
    ]:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
            client.settimeout(3)
            client.connect(path)
            client.sendall(request)
            with client.makefile("rb") as stream:
                raw = stream.readline(4097)
        assert wire.decode_response(raw, "state")["code"] == code


@pytest.mark.parametrize(
    "raw",
    [
        b"{}\n",
        b'{"version":2}\n',
        b'{"version":2,"ok":true,"code":"unknown","data":{}}\n',
        wire.encode(wire.response("accepted", {"secret_path": "/private"})),
        wire.encode(wire.response("accepted", {})) + b"\n",
        b"x" * 4097,
    ],
)
def test_untrusted_local_response_validation(raw):
    with pytest.raises(wire.ProtocolError):
        wire.decode_response(raw, "state")


def test_missing_player_is_safe_503(monkeypatch):
    monkeypatch.setattr(player_protocol, "SOCKET_PATH", "/nonexistent/pisonic.sock")
    result = routes.resolve(routes.Request("GET", wire.PREFIX + "/state"))
    assert result[0] == 503
    assert json.loads(result[2]) == wire.response("player_unavailable")


def test_token_bucket_fake_time_and_backward_clock():
    now = [10.0]
    bucket = wire.TokenBucket(2, 2, lambda: now[0])
    assert bucket.take() and bucket.take()
    assert not bucket.take()
    now[0] += 0.5
    assert bucket.take()
    now[0] -= 0.1
    assert not bucket.take()


def test_http_slot_exhaustion_fails_fast_and_releases_on_bad_request(api, monkeypatch):
    _, address, _ = api
    slots = threading.BoundedSemaphore(1)
    monkeypatch.setattr(route_remote, "SLOTS", slots)
    slots.acquire()
    try:
        assert http(address, "state")[1]["code"] == "busy"
    finally:
        slots.release()
    assert http(address, "state?bad=query")[0] == 400
    assert http(address, "state")[0] == 200


@pytest.mark.parametrize("method", ["PUT", "PATCH", "DELETE", "TRACE"])
def test_wrong_http_methods_have_v2_json_errors(api, method):
    assert http(api[1], "state", method=method)[0] == 405


def test_local_malformed_response_maps_to_503(api, monkeypatch):
    monkeypatch.setattr(api[0]._remote, "state", lambda: {"private": "/secret/path"})
    status, data = http(api[1], "state")
    assert status == 503 and data == wire.response("player_unavailable")


def test_http_body_exact_limit_is_accepted(api):
    controller, address, _ = api
    payload = json.dumps(
        {"server_instance": controller.control_state.server_instance, "client_id": "boundary"}
    ).encode()
    body = payload + b" " * (wire.BODY_LIMIT - len(payload))
    connection = HTTPConnection(*address, timeout=3)
    try:
        connection.request(
            "POST",
            wire.PREFIX + "/sessions",
            body,
            {"Content-Type": "application/json; charset=utf-8"},
        )
        response = connection.getresponse()
        assert response.status == 200
        assert json.loads(response.read())["ok"]
    finally:
        connection.close()


def test_local_unknown_response_fields_and_invalid_values_fail_closed(api):
    controller = api[0]
    for operation in ("capabilities", "time", "state"):
        response = controller._remote.handle(operation, {})
        assert wire.decode_response(wire.encode(response), operation) == response
        for key in response["data"]:
            invalid = response | {"data": response["data"] | {key: []}}
            # Empty preset list is valid, all other replacements are malformed.
            if key != "presets":
                with pytest.raises(wire.ProtocolError):
                    wire.decode_response(wire.encode(invalid), operation)


def test_http_connection_limit_does_not_spawn_another_thread():
    instance = server._Server.__new__(server._Server)
    instance._connection_slots = threading.BoundedSemaphore(1)
    instance._connection_slots.acquire()
    instance.shutdown_request = mock.Mock()
    with mock.patch("socketserver.ThreadingMixIn.process_request") as dispatch:
        instance.process_request("request", "address")
    dispatch.assert_not_called()
    instance.shutdown_request.assert_called_once_with("request")
