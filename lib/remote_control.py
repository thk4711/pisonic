"""Player-owned v2 adapter; no backend polling or presentation work on requests."""

from __future__ import annotations

from dataclasses import asdict
from time import monotonic
from typing import Any
from uuid import uuid4

from control_dispatcher import CommandIdentity, ControlCommand
from control_state import AcquireVolumeIntent, OwnedVolumeIntent, PowerIntent, PresetIntent

from radio_web import remote_protocol as wire
from radio_web import scene_protocol


def project_state(state: Any, source: Any, playing: Any) -> dict:
    return {
        "server_instance": state.server_instance,
        "revision": state.revision,
        "volume_generation": state.volume_generation,
        "power_generation": state.power_generation,
        "source_generation": state.source_generation,
        "volume": state.volume,
        "power": state.power,
        "preset": state.preset,
        "active_source": source
        if source in {"mpd", "airplay", "spotify", "bluetooth", "usb"}
        else None,
        "playing": playing if type(playing) is bool else None,
    }


class RemoteControl:
    def __init__(self, controller: Any, *, enabled: bool = False) -> None:
        self.controller = controller
        self.enabled = enabled
        self.preset_revision = str(uuid4())
        # Loaded runtime mapping, never the draft administration file.
        self.presets = (
            [
                {
                    "index": index,
                    "name": "".join(c for c in str(station.get("name", "")) if c.isprintable())[
                        :80
                    ],
                }
                for index, station in enumerate(controller.mpd.stations[:6], 1)
            ]
            if controller.source_flags.get("internet_radio", True)
            else []
        )
        self.requests = wire.TokenBucket(100, 100)
        self.sessions = wire.TokenBucket(2, 4)

    def state(self) -> dict:
        with self.controller._state_lock:
            state = self.controller.control_state
            source, playing = self.controller._observed_control()
            return project_state(state, source, playing)

    def handle(self, operation: str, payload: dict) -> dict:
        received = int(monotonic() * 1000)
        if not self.enabled:
            return wire.response("remote_disabled")
        if not self.requests.take():
            return wire.response("rate_limited")
        try:
            wire.validate(operation, payload)
        except wire.ProtocolError as exc:
            return wire.response(exc.code)
        controller = self.controller
        dispatcher = controller._dispatcher
        instance = dispatcher.server_instance
        if operation == "state":
            return wire.response("accepted", self.state())
        if operation == "time":
            return wire.response(
                "accepted",
                {
                    "server_instance": instance,
                    "received_ms": received,
                    "sent_ms": int(monotonic() * 1000),
                },
            )
        if operation == "capabilities":
            display = controller.display
            presentation = getattr(controller, "_publication", None) is not None
            width, height = getattr(display, "width", None), getattr(display, "height", None)
            shape = getattr(display, "shape", None)
            presentation = presentation and (width, height, shape) in scene_protocol.GEOMETRIES
            return wire.response(
                "accepted",
                {
                    "server_instance": instance,
                    "protocol": 2,
                    "presets": self.presets,
                    "preset_revision": self.preset_revision,
                    "volume_ceiling": controller.max_volume,
                    "panel": {
                        "width": width if type(width) is int else None,
                        "height": height if type(height) is int else None,
                        "shape": shape if shape in ("round", "rect") else None,
                    },
                    "scene_format": 1 if presentation else None,
                    "features": {
                        "controls": True,
                        "soft_takeover": True,
                        "scenes": presentation,
                        "assets": presentation,
                        "updates": presentation,
                    },
                    "limits": {
                        "sessions": 4,
                        "session_ttl": 300,
                        "queue": 32,
                        "results": 128,
                        "body_bytes": wire.BODY_LIMIT,
                        "command_rate": 25,
                        "request_rate": 100,
                        "session_rate": 2,
                        "start_deadline_ms": 2000,
                        **(scene_protocol.LIMITS if presentation else {}),
                    },
                },
            )
        if operation == "sessions":
            if not self.sessions.take():
                return wire.response("rate_limited")
            try:
                session = dispatcher.register_session(
                    payload["server_instance"], payload["client_id"], payload.get("session_id")
                )
            except (ValueError, RuntimeError) as exc:
                code = str(exc)
                return wire.response(code if code in wire.STATUS else "invalid_request")
            return wire.response(
                "accepted",
                {
                    "server_instance": instance,
                    "client_id": payload["client_id"],
                    "session_id": session,
                    "expires_in": 300,
                },
            )
        identity = CommandIdentity(**{key: payload[key] for key in wire.IDENTITY_FIELDS})
        args = payload["args"]
        owner = (identity.client_id, identity.session_id)
        action = payload["action"]
        intent: Any
        if action == "power":
            intent = PowerIntent(args["on"])
        elif action == "preset":
            intent = PresetIntent(args["index"], args["preset_revision"])
        elif action == "volume_acquire":
            intent = AcquireVolumeIntent(
                owner, args["volume_generation"], args["previous"], args["position"]
            )
        else:
            intent = OwnedVolumeIntent(owner, args["token"], args["level"])
        ticket = dispatcher.submit(ControlCommand(intent, monotonic() + 2.0, identity))
        result = ticket.wait(0.25)
        state = (
            self.state()
            if result.state is None
            else project_state(result.state, result.observed_source, result.observed_playing)
        )
        return wire.response(
            result.code,
            {
                "identity": asdict(identity),
                "status": "accepted"
                if result.ok
                else "pending"
                if result.code == "pending"
                else "failed",
                "state": state,
                "token": result.ownership_token,
            },
        )
