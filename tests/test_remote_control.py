"""Player ownership and wire results, using the existing fake appliance harness."""

import threading
from dataclasses import replace

import pytest
from control_dispatcher import ControlCommand
from control_state import AcquireVolumeIntent, OwnedVolumeIntent, PowerIntent, VolumeIntent
from local_inputs import LOCAL_OWNER
from test_radio_controller import _controller, close_controllers

from radio_web import remote_protocol as wire


@pytest.fixture
def remote(monkeypatch):
    _, controller = _controller(monkeypatch)
    controller._remote.enabled = True
    return controller, controller._remote


def session(remote, client="remote-1"):
    controller, adapter = remote
    return adapter.handle(
        "sessions",
        {
            "server_instance": controller.control_state.server_instance,
            "client_id": client,
        },
    )["data"]


def command(session_data, sequence, action, args):
    return {key: session_data[key] for key in ("server_instance", "client_id", "session_id")} | {
        "sequence": sequence,
        "command_id": f"command-{sequence}",
        "action": action,
        "args": args,
    }


def test_disabled_default_and_safe_capabilities(monkeypatch):
    _, controller = _controller(monkeypatch)
    assert controller._remote.handle("state", {})["code"] == "remote_disabled"
    controller._remote.enabled = True
    response = controller._remote.handle("capabilities", {})
    assert wire.decode_response(wire.encode(response), "capabilities") == response
    assert len(response["data"]["presets"]) == 6
    assert response["data"]["features"]["scenes"] is False


def test_session_does_not_mutate_and_renewal_preserves_identity(remote):
    controller, adapter = remote
    before = controller.control_state
    data = session(remote)
    renewed = adapter.handle("sessions", {key: data[key] for key in data if key != "expires_in"})
    assert renewed["data"] == data
    assert controller.control_state is before


def test_capabilities_advertise_available_presentation_format_and_limits(remote):
    from radio_web import scene_protocol

    controller, adapter = remote
    controller._publication = object()
    controller.display.width = 240
    controller.display.height = 280
    controller.display.shape = "rect"
    response = adapter.handle("capabilities", {})
    assert wire.decode_response(wire.encode(response), "capabilities") == response
    assert response["data"]["scene_format"] == 1
    for key, value in scene_protocol.LIMITS.items():
        assert response["data"]["limits"][key] == value
    controller.display.width = 320
    response = adapter.handle("capabilities", {})
    assert response["data"]["scene_format"] is None


def test_acquire_own_ack_and_delayed_remote_after_local_pickup(remote):
    controller, adapter = remote
    data = session(remote)
    acquisition = command(
        data,
        1,
        "volume_acquire",
        {
            "volume_generation": 0,
            "previous": 30,
            "position": 25,
        },
    )
    result = adapter.handle("commands", acquisition)
    token = result["data"]["token"]
    assert result["ok"] and token
    update = command(data, 2, "volume", {"level": 30, "token": token})
    assert adapter.handle("commands", update)["ok"]
    generation = controller.control_state.volume_generation
    assert controller.control_state.volume_token == token
    controller.dispatch_control(PowerIntent(False))
    assert controller.control_state.volume_token == token
    assert controller.dispatch_control(AcquireVolumeIntent(LOCAL_OWNER, generation, 40, 30)).ok
    assert (
        adapter.handle("commands", command(data, 3, "volume", {"level": 70, "token": token}))[
            "code"
        ]
        == "ownership_conflict"
    )
    assert controller.control_state.volume == 30
    assert adapter.handle("commands", acquisition) == result
    assert controller.control_state.volume_owner == LOCAL_OWNER


def test_invalid_crossing_stale_generation_and_mixer_failure(remote):
    controller, adapter = remote
    data = session(remote)
    for sequence, args, code in [
        (1, {"volume_generation": 0, "previous": 25, "position": 25}, "pickup_required"),
        (2, {"volume_generation": 1, "previous": 30, "position": 25}, "stale_volume"),
    ]:
        assert (
            adapter.handle("commands", command(data, sequence, "volume_acquire", args))["code"]
            == code
        )
    result = adapter.handle(
        "commands",
        command(
            data,
            3,
            "volume_acquire",
            {
                "volume_generation": 0,
                "previous": 30,
                "position": 25,
            },
        ),
    )
    token = result["data"]["token"]
    before = controller.control_state
    controller.alsa_controller.set_volume.return_value = False
    assert (
        adapter.handle("commands", command(data, 4, "volume", {"level": 40, "token": token}))[
            "code"
        ]
        == "command_failed"
    )
    assert controller.control_state is before


def test_replacement_session_cannot_reuse_ownership(remote):
    controller, adapter = remote
    data = session(remote)
    response = adapter.handle(
        "commands",
        command(
            data,
            1,
            "volume_acquire",
            {
                "volume_generation": 0,
                "previous": 30,
                "position": 25,
            },
        ),
    )
    token = response["data"]["token"]
    replacement = session(remote)
    assert replacement["session_id"] != data["session_id"]
    assert controller._control_snapshot().volume_owner is None
    assert (
        adapter.handle("commands", command(data, 2, "volume", {"level": 40, "token": token}))[
            "code"
        ]
        == "stale_session"
    )
    assert (
        adapter.handle(
            "commands", command(replacement, 1, "volume", {"level": 40, "token": token})
        )["code"]
        == "ownership_conflict"
    )


def test_retry_uses_original_snapshot_and_preset_restart_only_once(remote):
    controller, adapter = remote
    data = session(remote)
    request = command(data, 1, "preset", {"index": 2, "preset_revision": adapter.preset_revision})
    original = adapter.handle("commands", request)
    assert original["ok"]
    controller.dispatch_control(VolumeIntent(80))
    assert adapter.handle("commands", request) == original
    controller.mpd.play_index.assert_called_once_with(2)
    controller.display.show_toast.assert_called_once()
    changed = request | {"args": {"index": 3, "preset_revision": adapter.preset_revision}}
    assert adapter.handle("commands", changed)["code"] == "identity_conflict"
    assert adapter.handle("commands", command(data, 2, "preset", request["args"]))["ok"]
    assert controller.mpd.play_index.call_count == 2


def test_pending_retry_recovers_same_execution(remote):
    controller, adapter = remote
    data = session(remote)
    entered, release = threading.Event(), threading.Event()

    def play(_index):
        entered.set()
        assert release.wait(3)
        return True

    controller.mpd.play_index.side_effect = play
    request = command(data, 1, "preset", {"index": 1, "preset_revision": adapter.preset_revision})
    try:
        assert adapter.handle("commands", request)["code"] == "pending"
        assert entered.is_set()
        assert adapter.handle("commands", request)["code"] == "pending"
    finally:
        release.set()
    # FIFO barrier waits for the already-started preset.
    controller.dispatch_control(VolumeIntent(25))
    assert adapter.handle("commands", request)["ok"]
    controller.mpd.play_index.assert_called_once()


def test_stale_instance_mapping_disabled_source_and_standby(remote):
    controller, adapter = remote
    data = session(remote)
    args = {"index": 1, "preset_revision": adapter.preset_revision}
    request = command(data, 1, "preset", args)
    assert (
        adapter.handle("commands", request | {"server_instance": "old"})["code"] == "stale_instance"
    )
    assert (
        adapter.handle("commands", request | {"args": args | {"preset_revision": "old"}})["code"]
        == "stale_presets"
    )
    controller.source_flags["internet_radio"] = False
    assert adapter.handle("commands", command(data, 2, "preset", args))["code"] == "source_disabled"
    controller.dispatch_control(PowerIntent(False))
    assert adapter.handle("commands", command(data, 3, "preset", args))["code"] == "power_off"


def test_local_adapter_stationary_target_change_and_pickup(remote):
    controller, adapter = remote
    local = controller._local_inputs
    for n in range(10):
        local.sample(70, n * 0.1)
    controller.dispatch_control(VolumeIntent(30))
    for n in range(10, 20):
        local.sample(70, n * 0.1)
    assert controller.control_state.volume == 30
    for n in range(20, 60):
        local.sample(max(20, 70 - (n - 20) * 2), n * 0.1)
        if local.ticket:
            local.ticket.wait(1)
    assert controller.control_state.volume_owner == LOCAL_OWNER
    assert controller.control_state.volume < 30
    assert controller.alsa_controller.set_volume.call_args.args[0] <= 30


def test_local_inputs_coalesce_while_backend_pending(remote):
    controller, _ = remote
    entered, release = threading.Event(), threading.Event()

    def play(_index):
        entered.set()
        assert release.wait(3)
        return True

    controller.mpd.play_index.side_effect = play
    from control_state import PresetIntent

    local = controller._local_inputs
    local.edge(PresetIntent(2))
    try:
        local.sample(25, 0)
        assert entered.wait(1)
        ticket = local.ticket
        for n in range(1, 100):
            local.sample(25 + n / 2, n * 0.1)
        assert local.ticket is ticket
        assert len(controller._dispatcher._queue) == 0
    finally:
        release.set()
    assert local.ticket.wait(1).ok


def test_local_fault_recovery_does_not_jump_from_stationary_new_sample(remote):
    controller, _ = remote
    controller.dispatch_control(AcquireVolumeIntent(LOCAL_OWNER, 0, 35, 25))
    local = controller._local_inputs
    local.sample(25, 0)
    local.sample(None, 1)
    for n in range(2, 20):
        local.sample(70, n * 0.1)
        assert local.ticket is None
    assert controller.control_state.volume == 25


def test_local_edge_queue_is_bounded_and_expires_before_late_replay(remote, monkeypatch):
    controller, _ = remote
    local = controller._local_inputs
    now = [100.0]
    monkeypatch.setattr("local_inputs.monotonic", lambda: now[0])
    for _ in range(20):
        local.edge(PowerIntent(False))
    assert len(local.edges) == 16 and local.dropped_edges == 4
    now[0] += 3
    local.sample(25)
    assert not local.edges and local.dropped_edges == 20
    assert controller.power_switch is True


def test_expired_remote_ownership_and_stable_expired_command_result(remote, monkeypatch):
    controller, adapter = remote
    from control_dispatcher import CommandIdentity
    from control_state import PresetIntent

    clock = [100.0]
    controller._dispatcher._clock = lambda: clock[0]
    monkeypatch.setattr("remote_control.monotonic", lambda: clock[0])
    data = session(remote)
    acquired = adapter.handle(
        "commands",
        command(
            data,
            1,
            "volume_acquire",
            {
                "volume_generation": 0,
                "previous": 30,
                "position": 25,
            },
        ),
    )
    assert acquired["ok"]
    token = acquired["data"]["token"]
    clock[0] += 301
    assert not controller._dispatcher.session_active((data["client_id"], data["session_id"]))
    assert controller._control_snapshot().volume_owner is None
    assert (
        adapter.handle("commands", command(data, 2, "volume", {"level": 90, "token": token}))[
            "code"
        ]
        == "stale_session"
    )
    assert controller.control_state.volume == 25


def test_queued_expiry_retains_completion_state(remote):
    controller, adapter = remote
    from control_dispatcher import CommandIdentity
    from control_state import PresetIntent

    clock = [100.0]
    controller._dispatcher._clock = lambda: clock[0]
    data = session(remote)
    entered, release = threading.Event(), threading.Event()

    def play(_index):
        entered.set()
        assert release.wait(3)
        return True

    controller.mpd.play_index.side_effect = play
    blocker = controller._dispatcher.submit(ControlCommand(PresetIntent(1), 110))
    try:
        assert entered.wait(1)
        identity = CommandIdentity(
            data["server_instance"], data["client_id"], data["session_id"], 1, "command-1"
        )
        queued = ControlCommand(PowerIntent(False), 101, identity)
        ticket = controller._dispatcher.submit(queued)
        clock[0] = 102
    finally:
        release.set()
    assert blocker.wait(1).ok
    result = ticket.wait(1)
    assert result.code == "expired"
    assert result.state is not None and result.state.volume == 25
    controller.dispatch_control(VolumeIntent(40))
    assert controller._dispatcher.submit(replace(queued, deadline=110)).wait(1) == result


def test_remote_session_and_request_rate_limits(remote, monkeypatch):
    controller, adapter = remote
    monkeypatch.setattr(adapter.sessions, "take", lambda: False)
    assert (
        adapter.handle(
            "sessions",
            {
                "server_instance": controller.control_state.server_instance,
                "client_id": "remote",
            },
        )["code"]
        == "rate_limited"
    )
    monkeypatch.setattr(adapter.requests, "take", lambda: False)
    assert adapter.handle("state", {})["code"] == "rate_limited"


def test_plain_volume_invalidates_owner_but_failed_write_preserves_it(remote):
    controller, _ = remote
    assert controller.dispatch_control(AcquireVolumeIntent(LOCAL_OWNER, 0, 35, 25)).ok
    before = controller.control_state
    controller.alsa_controller.set_volume.return_value = False
    assert not controller.dispatch_control(VolumeIntent(40)).ok
    assert controller.control_state is before
    assert controller.dispatch_control(VolumeIntent(25)).ok
    assert controller.control_state.volume_owner is None


def test_local_mixer_failure_retries_without_restarting_other_controls(remote):
    controller, _ = remote
    local = controller._local_inputs
    assert controller.dispatch_control(AcquireVolumeIntent(LOCAL_OWNER, 0, 35, 25)).ok
    local.sample(25, 0)
    local.tracking = True
    controller.alsa_controller.set_volume.return_value = False
    local.sample(40, 1)
    assert not local.ticket.wait(1).ok
    assert controller.control_state.volume == 25
    controller.alsa_controller.set_volume.return_value = True
    local.sample(40, 2)
    assert local.ticket.wait(1).ok
    assert controller.control_state.volume > 25
    controller.mpd.play_index.assert_not_called()
