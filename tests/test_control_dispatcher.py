"""Deterministic queue/session scenarios: events synchronize, not timing sleeps."""

import threading
from dataclasses import replace

import pytest
from control_dispatcher import CommandIdentity, ControlCommand, ControlDispatcher
from control_state import ControlResult, PowerIntent, PresetIntent, VolumeIntent


class FakeClock:
    def __init__(self):
        self.now = 100.0

    def __call__(self):
        return self.now


@pytest.fixture
def dispatchers():
    opened = []

    def create(apply=None, **kwargs):
        dispatcher = ControlDispatcher(
            apply or (lambda _intent: ControlResult(True, "accepted", "Applied")),
            "test-instance",
            **kwargs,
        )
        opened.append(dispatcher)
        return dispatcher

    yield create
    for dispatcher in opened:
        assert dispatcher.close()


def identified(dispatcher, clock, *, session=None, sequence=1, command_id="command-1"):
    session = session or dispatcher.register_session("test-instance", "remote-1")
    return ControlCommand(
        PresetIntent(2),
        clock() + 2.0,
        CommandIdentity("test-instance", "remote-1", session, sequence, command_id),
    )


def test_retry_after_wait_timeout_recovers_one_execution(dispatchers):
    entered, release = threading.Event(), threading.Event()
    calls = []

    def apply(intent):
        calls.append(intent)
        entered.set()
        assert release.wait(2)
        return ControlResult(True, "accepted", "Original result")

    clock = FakeClock()
    dispatcher = dispatchers(apply, clock=clock)
    command = identified(dispatcher, clock)
    ticket = dispatcher.submit(command)
    try:
        assert entered.wait(1)
        assert ticket.wait(0).code == "pending"
        assert dispatcher.submit(command) is ticket
        assert (
            dispatcher.submit(replace(command, intent=PresetIntent(3))).wait(0).code
            == "identity_conflict"
        )
        clock.now += 10  # a started command is not expired/abandoned
    finally:
        release.set()
    assert ticket.wait(1).message == "Original result"
    assert dispatcher.submit(command) is ticket
    assert calls == [PresetIntent(2)]


def test_fifo_overload_expiry_and_shutdown(dispatchers):
    entered, release = threading.Event(), threading.Event()
    calls = []

    def apply(intent):
        calls.append(intent)
        entered.set()
        assert release.wait(2)
        return ControlResult(True, "accepted", "Applied")

    clock = FakeClock()
    dispatcher = dispatchers(apply, clock=clock, queue_limit=2)
    first = dispatcher.submit(ControlCommand(VolumeIntent(20), 110))
    try:
        assert entered.wait(1)
        expired = dispatcher.submit(ControlCommand(PresetIntent(2), 101))
        final = dispatcher.submit(ControlCommand(VolumeIntent(30), 110))
        assert dispatcher.submit(ControlCommand(PowerIntent(False), 110)).wait(0).code == "busy"
        clock.now = 102
    finally:
        release.set()
    assert first.wait(1).ok
    assert expired.wait(1).code == "expired"
    assert final.wait(1).ok
    assert calls == [VolumeIntent(20), VolumeIntent(30)]
    assert dispatcher.close()
    assert dispatcher.submit(ControlCommand(PresetIntent(1), 110)).wait(0).code == "shutdown"


def test_close_cancels_queued_work_without_abandoning_started_work(dispatchers):
    entered, release = threading.Event(), threading.Event()

    def apply(_intent):
        entered.set()
        assert release.wait(2)
        return ControlResult(True, "accepted", "Applied")

    dispatcher = dispatchers(apply, clock=FakeClock())
    first = dispatcher.submit(ControlCommand(PresetIntent(1), 110))
    try:
        assert entered.wait(1)
        queued = dispatcher.submit(ControlCommand(PresetIntent(2), 110))
        assert not dispatcher.close(0)
        assert queued.wait(0).code == "shutdown"
        assert first.wait(0).code == "pending"
    finally:
        release.set()
    assert first.wait(1).ok
    assert dispatcher.close()


def test_evicted_results_cannot_reexecute_old_sequence(dispatchers):
    clock = FakeClock()
    dispatcher = dispatchers(clock=clock, result_limit=1)
    first = identified(dispatcher, clock)
    assert dispatcher.submit(first).wait(1).ok
    second = replace(first, identity=replace(first.identity, sequence=2, command_id="command-2"))
    assert dispatcher.submit(second).wait(1).ok
    assert dispatcher.submit(first).wait(0).code == "expired_sequence"
    assert (
        dispatcher.submit(replace(first, identity=replace(first.identity, command_id="other")))
        .wait(0)
        .code
        == "expired_sequence"
    )


def test_retry_ignores_transport_deadline_and_keeps_original(dispatchers):
    clock = FakeClock()
    dispatcher = dispatchers(clock=clock)
    command = identified(dispatcher, clock)
    ticket = dispatcher.submit(command)
    assert ticket.wait(1).ok
    assert dispatcher.submit(replace(command, deadline=clock() + 100)) is ticket
    assert ticket.command.deadline == command.deadline


def test_command_rate_limit_does_not_consume_sequence_or_block_retry(dispatchers):
    clock = FakeClock()
    dispatcher = dispatchers(clock=clock)
    first = identified(dispatcher, clock)
    for sequence in range(1, 6):
        request = replace(
            first,
            identity=replace(first.identity, sequence=sequence, command_id=f"command-{sequence}"),
        )
        assert dispatcher.submit(request).wait(1).ok
    sixth = replace(first, identity=replace(first.identity, sequence=6, command_id="command-6"))
    assert dispatcher.submit(sixth).wait(1).code == "rate_limited"
    assert dispatcher.submit(first).wait(1).ok
    clock.now += 0.1
    assert dispatcher.submit(sixth).wait(1).ok


def test_renewal_cannot_resurrect_expired_session(dispatchers):
    clock = FakeClock()
    dispatcher = dispatchers(clock=clock, session_ttl=1)
    identifier = dispatcher.register_session("test-instance", "remote")
    clock.now += 1
    with pytest.raises(ValueError, match="stale_session"):
        dispatcher.register_session("test-instance", "remote", identifier)
    assert not dispatcher.session_active(("remote", identifier))


def test_registration_is_non_mutating_bounded_and_instance_scoped(dispatchers):
    calls = []
    clock = FakeClock()
    dispatcher = dispatchers(calls.append, clock=clock, session_limit=1, session_ttl=5)
    old = identified(dispatcher, clock)
    with pytest.raises(RuntimeError, match="session_limit"):
        dispatcher.register_session("test-instance", "another-remote")
    new = identified(dispatcher, clock)
    assert new.identity.session_id != old.identity.session_id
    assert dispatcher.submit(old).wait(0).code == "stale_session"
    stale = replace(new, identity=replace(new.identity, server_instance="previous-boot"))
    assert dispatcher.submit(stale).wait(0).code == "stale_instance"
    with pytest.raises(ValueError, match="stale_instance"):
        dispatcher.register_session("previous-boot", "remote-1")
    clock.now += 5
    assert dispatcher.submit(new).wait(0).code == "stale_session"
    assert dispatcher.register_session("test-instance", "another-remote")
    assert calls == []


def test_replacement_cancels_old_queued_session(dispatchers):
    entered, release = threading.Event(), threading.Event()

    def apply(_intent):
        entered.set()
        assert release.wait(2)
        return ControlResult(True, "accepted", "Applied")

    clock = FakeClock()
    dispatcher = dispatchers(apply, clock=clock)
    blocker = dispatcher.submit(ControlCommand(VolumeIntent(10), 110))
    try:
        assert entered.wait(1)
        queued = dispatcher.submit(identified(dispatcher, clock))
        dispatcher.register_session("test-instance", "remote-1")
        assert queued.wait(0).code == "stale_session"
    finally:
        release.set()
    assert blocker.wait(1).ok


@pytest.mark.parametrize("deadline", [float("nan"), float("inf"), True, "later"])
def test_invalid_deadlines_fail_without_execution(dispatchers, deadline):
    dispatcher = dispatchers(clock=FakeClock())
    assert (
        dispatcher.submit(ControlCommand(PresetIntent(1), deadline)).wait(0).code
        == "invalid_deadline"
    )


@pytest.mark.parametrize("sequence", [True, 0, -1, 2**63, "1"])
def test_invalid_sequence_is_rejected(dispatchers, sequence):
    clock = FakeClock()
    dispatcher = dispatchers(clock=clock)
    command = identified(dispatcher, clock, sequence=sequence)
    assert dispatcher.submit(command).wait(0).code == "invalid_identity"


def test_worker_survives_backend_exception(dispatchers):
    def apply(intent):
        if intent == PresetIntent(1):
            raise OSError("backend unavailable")
        return ControlResult(True, "accepted", "Applied")

    dispatcher = dispatchers(apply, clock=FakeClock())
    assert dispatcher.submit(ControlCommand(PresetIntent(1), 110)).wait(1).code == "internal_error"
    assert dispatcher.submit(ControlCommand(PresetIntent(2), 110)).wait(1).ok
