"""Strict v2 wire validation shared by web and privileged player (stdlib only)."""

from __future__ import annotations

import json
import math
import re
import threading
from time import monotonic
from typing import Any, Callable

PREFIX = "/api/v2/remote"
BODY_LIMIT = 2048
MESSAGE_LIMIT = 4096
OPERATIONS = {"capabilities", "sessions", "state", "commands", "time"}
IDENTITY_FIELDS = {"server_instance", "client_id", "session_id", "sequence", "command_id"}
IDENTIFIER = re.compile(r"[A-Za-z0-9._:-]{1,128}\Z")
STATUS = {
    "accepted": 200,
    "pending": 202,
    "invalid_request": 400,
    "invalid_json": 400,
    "invalid_identity": 400,
    "invalid_deadline": 400,
    "not_found": 404,
    "remote_disabled": 404,
    "method_not_allowed": 405,
    "request_too_large": 413,
    "unsupported_media_type": 415,
    "rate_limited": 429,
    "internal_error": 500,
    "busy": 503,
    "session_limit": 503,
    "shutdown": 503,
    "player_unavailable": 503,
    "resync_required": 409,
}
STATUS.update(
    dict.fromkeys(
        (
            "stale_instance",
            "stale_session",
            "stale_presets",
            "stale_volume",
            "pickup_required",
            "ownership_conflict",
            "identity_conflict",
            "expired_sequence",
            "expired",
            "power_off",
            "source_disabled",
            "command_failed",
        ),
        409,
    )
)


class ProtocolError(ValueError):
    def __init__(self, code: str = "invalid_request") -> None:
        super().__init__(code)
        self.code = code


def fields(value: Any, required: set, optional: frozenset = frozenset()) -> None:
    if (
        not isinstance(value, dict)
        or not required <= value.keys()
        or value.keys() - required - optional
    ):
        raise ProtocolError()


def identifier(value: Any) -> None:
    if not isinstance(value, str) or not IDENTIFIER.fullmatch(value):
        raise ProtocolError()


def integer(value: Any, low: int, high: int = 2**53 - 1) -> None:
    if type(value) is not int or not low <= value <= high:
        raise ProtocolError()


def _pairs(pairs: list) -> dict:
    result: dict = {}
    for key, value in pairs:
        if key in result:
            raise ProtocolError("invalid_json")
        result[key] = value
    return result


def _constant(_value: str) -> None:
    raise ProtocolError("invalid_json")


def loads(raw: bytes) -> dict:
    try:
        result = json.loads(raw.decode("utf-8"), object_pairs_hook=_pairs, parse_constant=_constant)
    except (ValueError, UnicodeError, RecursionError) as exc:
        raise ProtocolError("invalid_json") from exc
    if not isinstance(result, dict):
        raise ProtocolError()
    return result


def validate(operation: str, payload: Any) -> dict:
    if operation not in OPERATIONS:
        raise ProtocolError()
    if operation in {"capabilities", "state", "time"}:
        fields(payload, set())
    elif operation == "sessions":
        fields(payload, {"server_instance", "client_id"}, frozenset({"session_id"}))
        for value in payload.values():
            identifier(value)
    else:
        fields(payload, IDENTITY_FIELDS | {"action", "args"})
        for key in IDENTITY_FIELDS - {"sequence"}:
            identifier(payload[key])
        integer(payload["sequence"], 1)
        action, args = payload["action"], payload["args"]
        if action == "power":
            fields(args, {"on"})
            if type(args["on"]) is not bool:
                raise ProtocolError()
        elif action == "preset":
            fields(args, {"index", "preset_revision"})
            integer(args["index"], 1, 6)
            identifier(args["preset_revision"])
        elif action == "volume_acquire":
            fields(args, {"volume_generation", "previous", "position"})
            integer(args["volume_generation"], 0)
            for name in ("previous", "position"):
                value = args[name]
                if (
                    type(value) not in (int, float)
                    or not 0 <= value <= 100
                    or not math.isfinite(value)
                ):
                    raise ProtocolError()
        elif action == "volume":
            fields(args, {"token", "level"})
            identifier(args["token"])
            integer(args["level"], 0, 100)
        else:
            raise ProtocolError()
    return payload


def response(code: str, data: Any = None) -> dict:
    return {"version": 2, "ok": code == "accepted", "code": code, "data": data or {}}


def encode(value: dict) -> bytes:
    raw = (
        json.dumps(value, separators=(",", ":"), ensure_ascii=False, allow_nan=False) + "\n"
    ).encode()
    if len(raw) > MESSAGE_LIMIT:
        raise ProtocolError("request_too_large")
    return raw


def validate_state(data: Any) -> None:
    fields(
        data,
        {
            "server_instance",
            "revision",
            "volume_generation",
            "power_generation",
            "source_generation",
            "volume",
            "power",
            "preset",
            "active_source",
            "playing",
        },
    )
    identifier(data["server_instance"])
    for key in ("revision", "volume_generation", "power_generation", "source_generation"):
        integer(data[key], 0)
    if data["volume"] is not None:
        integer(data["volume"], 0, 100)
    if data["preset"] is not None:
        integer(data["preset"], 1)
    if (
        type(data["power"]) is not bool
        or (data["playing"] is not None and type(data["playing"]) is not bool)
        or data["active_source"] not in (None, "mpd", "airplay", "spotify", "bluetooth", "usb")
    ):
        raise ProtocolError()


def decode_response(raw: bytes, operation: str) -> dict:
    if len(raw) > MESSAGE_LIMIT or not raw.endswith(b"\n") or raw.count(b"\n") != 1:
        raise ProtocolError()
    result = loads(raw)
    fields(result, {"version", "ok", "code", "data"})
    code, data = result["code"], result["data"]
    if type(result["version"]) is not int or result["version"] != 2 or not isinstance(code, str):
        raise ProtocolError()
    if code not in STATUS or result["ok"] is not (code == "accepted") or not isinstance(data, dict):
        raise ProtocolError()
    if not data and code != "accepted":
        return result
    if operation == "state":
        validate_state(data)
    elif operation == "commands":
        fields(data, {"identity", "status", "state", "token"})
        fields(data["identity"], IDENTITY_FIELDS)
        for key, value in data["identity"].items():
            integer(value, 1) if key == "sequence" else identifier(value)
        expected = (
            "accepted" if code == "accepted" else "pending" if code == "pending" else "failed"
        )
        if data["status"] != expected or not isinstance(data["token"], str):
            raise ProtocolError()
        if data["token"]:
            identifier(data["token"])
        validate_state(data["state"])
    elif operation == "sessions":
        fields(data, {"server_instance", "client_id", "session_id", "expires_in"})
        for key in ("server_instance", "client_id", "session_id"):
            identifier(data[key])
        integer(data["expires_in"], 1, 300)
    elif operation == "time":
        fields(data, {"server_instance", "received_ms", "sent_ms"})
        identifier(data["server_instance"])
        integer(data["received_ms"], 0)
        integer(data["sent_ms"], data["received_ms"])
    elif operation == "capabilities":
        fields(
            data,
            {
                "server_instance",
                "protocol",
                "presets",
                "preset_revision",
                "volume_ceiling",
                "panel",
                "scene_format",
                "features",
                "limits",
            },
        )
        identifier(data["server_instance"])
        identifier(data["preset_revision"])
        integer(data["volume_ceiling"], 0, 100)
        if (
            type(data["protocol"]) is not int
            or data["protocol"] != 2
            or (
                data["scene_format"] is not None
                and (type(data["scene_format"]) is not int or data["scene_format"] != 1)
            )
        ):
            raise ProtocolError()
        if not isinstance(data["presets"], list) or len(data["presets"]) > 6:
            raise ProtocolError()
        for preset in data["presets"]:
            fields(preset, {"index", "name"})
            integer(preset["index"], 1, 6)
            if (
                not isinstance(preset["name"], str)
                or len(preset["name"]) > 80
                or any(not c.isprintable() for c in preset["name"])
            ):
                raise ProtocolError()
        if [preset["index"] for preset in data["presets"]] != list(
            range(1, len(data["presets"]) + 1)
        ):
            raise ProtocolError()
        fields(data["panel"], {"width", "height", "shape"})
        for key in ("width", "height"):
            if data["panel"][key] is not None:
                integer(data["panel"][key], 1, 4096)
        if data["panel"]["shape"] not in (None, "rect", "round"):
            raise ProtocolError()
        fields(data["features"], {"controls", "soft_takeover", "scenes", "assets", "updates"})
        if any(type(value) is not bool for value in data["features"].values()):
            raise ProtocolError()
        if any(
            data["features"][key] is not (data["scene_format"] == 1)
            for key in ("scenes", "assets", "updates")
        ):
            raise ProtocolError()
        fields(
            data["limits"],
            {
                "sessions",
                "session_ttl",
                "queue",
                "results",
                "body_bytes",
                "command_rate",
                "request_rate",
                "session_rate",
                "start_deadline_ms",
            },
            frozenset(
                {
                    "scene_bytes",
                    "asset_bytes",
                    "scene_asset_bytes",
                    "scene_assets",
                    "text_width",
                    "text_height",
                    "text_chars",
                    "wait_ms",
                    "waiters",
                    "downloads",
                }
            ),
        )
        for key, value in data["limits"].items():
            integer(
                value,
                1,
                512 * 1024 if key in {"scene_bytes", "asset_bytes", "scene_asset_bytes"} else 10000,
            )
    return result


class TokenBucket:
    """Fixed-size monotonic token bucket; caller never supplies storage keys."""

    def __init__(self, rate: float, burst: int, clock: Callable[[], float] = monotonic) -> None:
        self.rate, self.burst, self.clock = rate, burst, clock
        self.tokens = float(burst)
        self.updated = clock()
        self.lock = threading.Lock()

    def take(self) -> bool:
        with self.lock:
            now = self.clock()
            self.tokens = min(self.burst, self.tokens + max(0, now - self.updated) * self.rate)
            self.updated = max(self.updated, now)
            if self.tokens < 1:
                return False
            self.tokens -= 1
            return True
