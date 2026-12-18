"""Focused, default-disabled trusted-LAN remote routes; no web-owned sessions."""

import json
import socket
import threading

from . import player_protocol
from . import remote_protocol as wire
from . import scene_protocol as presentation
from .route_common import _JSON, Request, Response

REQUESTS = wire.TokenBucket(100, 100)
SLOTS = threading.BoundedSemaphore(8)
WAITERS = threading.BoundedSemaphore(4)
DOWNLOADS = threading.BoundedSemaphore(2)


def slots(path: str):
    if path == wire.PREFIX + "/updates":
        return WAITERS
    if path.startswith(wire.PREFIX + "/assets/"):
        return DOWNLOADS
    return SLOTS


def published(req: Request, operation: str) -> Response:
    if req.method != "GET":
        return error("method_not_allowed")
    if req.body:
        return error("invalid_request")
    cursor, wait = "", 0
    if operation == "updates":
        if req.query.keys() - {"cursor", "wait_ms"}:
            return error("invalid_request")
        cursor = req.query.get("cursor", "")
        milliseconds = req.query.get("wait_ms", "10000")
        if (
            len(cursor) > 256
            or any(not (c.isascii() and (c.isalnum() or c in "._:-")) for c in cursor)
            or not milliseconds.isascii()
            or not milliseconds.isdigit()
            or len(milliseconds) > 5
        ):
            return error("invalid_request")
        wait = int(milliseconds)
        if wait > presentation.WAIT_SECONDS * 1000:
            return error("invalid_request")
    elif req.query:
        return error("invalid_request")
    identifier = operation.removeprefix("assets/")
    if operation.startswith("assets/") and not presentation.DIGEST.fullmatch(identifier):
        return error("invalid_request")
    model = req.remote_model
    if model is None:
        return error("player_unavailable")
    if operation.startswith("assets/"):
        code, desc, raw = model.asset(identifier)
        if code != "accepted":
            return error(code)
        headers = [
            ("Cache-Control", "public, max-age=31536000, immutable"),
            ("ETag", '"' + identifier + '"'),
            ("X-Content-SHA256", desc["sha256"]),
        ]
        if req.if_none_match == '"' + identifier + '"':
            return 304, "application/octet-stream", b"", headers
        return 200, "application/octet-stream", raw, headers
    return render(model.get(cursor, wait / 1000, req.remote_cancel))


def render(result: dict) -> Response:
    return (
        wire.STATUS[result["code"]],
        _JSON,
        json.dumps(result, separators=(",", ":")),
        [("Cache-Control", "no-store")],
    )


def error(code: str) -> Response:
    return render(wire.response(code))


def exchange(operation: str, payload: dict) -> dict:
    request = wire.encode({"version": 2, "operation": operation, "payload": payload})
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
        client.settimeout(player_protocol.SOCKET_TIMEOUT_SECONDS)
        client.connect(player_protocol.SOCKET_PATH)
        client.sendall(request)
        with client.makefile("rb") as stream:
            raw = stream.readline(wire.MESSAGE_LIMIT + 1)
    result = wire.decode_response(raw, operation)
    data = result["data"]
    if operation == "commands" and data:
        if data["identity"] != {key: payload[key] for key in wire.IDENTITY_FIELDS}:
            raise wire.ProtocolError()
        if data["token"] and (payload["action"] != "volume_acquire" or not result["ok"]):
            raise wire.ProtocolError()
    if operation == "sessions" and data:
        if any(data[key] != payload[key] for key in ("client_id", "server_instance")):
            raise wire.ProtocolError()
    return result


def resolve(req: Request) -> Response:
    operation = req.path.removeprefix(wire.PREFIX + "/")
    if operation in {"scene", "updates"} or operation.startswith("assets/"):
        return published(req, operation)
    if operation not in wire.OPERATIONS:
        return error("not_found")
    method = "POST" if operation in {"sessions", "commands"} else "GET"
    if req.method != method:
        return error("method_not_allowed")
    if len(req.body) > wire.BODY_LIMIT:
        return error("request_too_large")
    if req.query or (method == "GET" and req.body):
        return error("invalid_request")
    if method == "POST" and req.media_type != "application/json":
        return error("unsupported_media_type")
    try:
        payload = wire.loads(req.body) if method == "POST" else {}
        wire.validate(operation, payload)
    except wire.ProtocolError as exc:
        return error(exc.code)
    try:
        return render(exchange(operation, payload))
    except OSError, ValueError, RecursionError:
        return error("player_unavailable")
