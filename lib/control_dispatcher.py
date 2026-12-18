"""Bounded, single-writer control execution, independent of hardware and HTTP.

Deadlines limit *starting* work, not the lifetime of a backend call. A timed-out
waiter must retain its ticket/identity: execution is never abandoned in another
thread and repeated. Sessions and results are volatile and instance-scoped.
"""

from __future__ import annotations

import logging
import math
import re
import threading
from collections import OrderedDict, deque
from dataclasses import dataclass
from time import monotonic
from typing import Callable, Deque, Dict, Optional, Tuple
from uuid import uuid4

from appliance_watchdog import WorkerProgress
from control_state import ControlIntent, ControlResult

from radio_web.remote_protocol import TokenBucket

logger = logging.getLogger(__name__)
_IDENTIFIER = re.compile(r"[A-Za-z0-9._:-]{1,128}\Z")


@dataclass(frozen=True)
class CommandIdentity:
    server_instance: str
    client_id: str
    session_id: str
    sequence: int
    command_id: str


@dataclass(frozen=True)
class ControlCommand:
    intent: ControlIntent
    deadline: float
    identity: Optional[CommandIdentity] = None


class CommandTicket:
    """One immutable command and one eventual result, shared by exact retries."""

    def __init__(self, command: ControlCommand) -> None:
        self._command = command
        self._done = threading.Event()
        self._result: Optional[ControlResult] = None
        self.started = False

    @property
    def command(self) -> ControlCommand:
        return self._command

    @property
    def done(self) -> bool:
        return self._done.is_set()

    def wait(self, timeout: Optional[float] = None) -> ControlResult:
        if not self._done.wait(timeout):
            return ControlResult(False, "pending", "Command has not completed; retain identity")
        assert self._result is not None
        return self._result

    def _finish(self, result: ControlResult) -> None:
        self._result = result
        self._done.set()


@dataclass
class _Session:
    session_id: str
    expires: float
    sequence: int = 0
    rate: Optional[TokenBucket] = None


class ControlDispatcher:
    """One FIFO worker with bounded sessions, pending work, and completed results.

    Registering/replacing a session does not submit any appliance control. A
    replacement cancels old queued work, but cannot undo work already started.
    HTTP framing and volume ownership stay in their respective adapters.
    """

    def __init__(
        self,
        apply: Callable[[ControlIntent], ControlResult],
        server_instance: str,
        *,
        queue_limit: int = 32,
        result_limit: int = 128,
        session_limit: int = 4,
        session_ttl: float = 300.0,
        clock: Callable[[], float] = monotonic,
        snapshot: Optional[Callable[[ControlResult], ControlResult]] = None,
    ) -> None:
        if min(queue_limit, result_limit, session_limit) < 1:
            raise ValueError("Dispatcher limits must be positive")
        if not math.isfinite(session_ttl) or session_ttl <= 0:
            raise ValueError("Session lifetime must be finite and positive")
        self.server_instance = server_instance
        self._apply = apply
        self._clock = clock
        self._snapshot = snapshot
        self._queue_limit = queue_limit
        self._result_limit = result_limit
        self._session_limit = session_limit
        self._session_ttl = session_ttl
        self._condition = threading.Condition()
        self._queue: Deque[CommandTicket] = deque()
        self._sessions: Dict[str, _Session] = {}
        self._pending: Dict[Tuple[str, str, str], CommandTicket] = {}
        self._completed: OrderedDict[Tuple[str, str, str], CommandTicket] = OrderedDict()
        self._closed = False
        self.progress = WorkerProgress()
        self._thread = threading.Thread(target=self._run, name="radio-controls", daemon=True)
        self._thread.start()

    def register_session(
        self, server_instance: str, client_id: str, session_id: Optional[str] = None
    ) -> str:
        if server_instance != self.server_instance:
            raise ValueError("stale_instance")
        if not isinstance(client_id, str) or not _IDENTIFIER.fullmatch(client_id):
            raise ValueError("invalid_client")
        if session_id is not None and (
            not isinstance(session_id, str) or not _IDENTIFIER.fullmatch(session_id)
        ):
            raise ValueError("invalid_session")
        with self._condition:
            if self._closed:
                raise RuntimeError("shutdown")
            now = self._clock()
            self._expire_sessions(now)
            current = self._sessions.get(client_id)
            if current is not None and current.session_id == session_id:
                current.expires = now + self._session_ttl
                return current.session_id
            if session_id is not None:
                raise ValueError("stale_session")
            if client_id not in self._sessions and len(self._sessions) >= self._session_limit:
                raise RuntimeError("session_limit")
            self._discard_session(client_id)
            session_id = str(uuid4())
            self._sessions[client_id] = _Session(
                session_id, now + self._session_ttl, rate=TokenBucket(25, 5, self._clock)
            )
            return session_id

    def session_active(self, owner: Tuple[str, str]) -> bool:
        with self._condition:
            self._expire_sessions(self._clock())
            session = self._sessions.get(owner[0])
            return not self._closed and session is not None and session.session_id == owner[1]

    def _discard_session(self, client_id: str) -> None:
        self._sessions.pop(client_id, None)
        for ticket in tuple(self._queue):
            identity = ticket.command.identity
            if identity is not None and identity.client_id == client_id:
                self._queue.remove(ticket)
                self._finish(ticket, ControlResult(False, "stale_session", "Session ended"))
        for key in tuple(self._completed):
            if key[0] == client_id:
                del self._completed[key]

    def _expire_sessions(self, now: float) -> None:
        for client_id, session in tuple(self._sessions.items()):
            if session.expires <= now:
                self._discard_session(client_id)

    @staticmethod
    def _key(identity: CommandIdentity) -> Tuple[str, str, str]:
        return identity.client_id, identity.session_id, identity.command_id

    def submit(self, command: ControlCommand) -> CommandTicket:
        ticket = CommandTicket(command)

        def reject(code: str) -> CommandTicket:
            ticket._finish(ControlResult(False, code, "Command not admitted"))
            return ticket

        if type(command.deadline) not in (int, float) or not math.isfinite(command.deadline):
            return reject("invalid_deadline")
        identity = command.identity
        if identity is not None:
            if (
                type(identity.sequence) is not int
                or not 1 <= identity.sequence <= 2**63 - 1
                or any(
                    not isinstance(value, str) or not _IDENTIFIER.fullmatch(value)
                    for value in (
                        identity.server_instance,
                        identity.client_id,
                        identity.session_id,
                        identity.command_id,
                    )
                )
            ):
                return reject("invalid_identity")
        with self._condition:
            if self._closed:
                return reject("shutdown")
            now = self._clock()
            self._expire_sessions(now)
            session = None
            if identity is not None:
                if identity.server_instance != self.server_instance:
                    return reject("stale_instance")
                session = self._sessions.get(identity.client_id)
                if session is None or session.session_id != identity.session_id:
                    return reject("stale_session")
                key = self._key(identity)
                previous = self._pending.get(key) or self._completed.get(key)
                if previous is not None:
                    # Deadlines are assigned on first admission, not by the HTTP
                    # client. A retry must retain that deadline, not refresh it.
                    if (
                        previous.command.identity != command.identity
                        or previous.command.intent != command.intent
                    ):
                        return reject("identity_conflict")
                    session.expires = now + self._session_ttl
                    return previous
                if identity.sequence <= session.sequence:
                    return reject("expired_sequence")
            if command.deadline <= now:
                return reject("expired")
            if len(self._queue) >= self._queue_limit:
                return reject("busy")
            if identity is not None and session is not None:
                if session.rate is not None and not session.rate.take():
                    return reject("rate_limited")
                session.sequence = identity.sequence
                session.expires = now + self._session_ttl
                self._pending[self._key(identity)] = ticket
            self._queue.append(ticket)
            self._condition.notify()
            return ticket

    def _finish(self, ticket: CommandTicket, result: ControlResult) -> None:
        if result.state is None and self._snapshot is not None:
            result = self._snapshot(result)
        identity = ticket.command.identity
        if identity is not None:
            key = self._key(identity)
            self._pending.pop(key, None)
            session = self._sessions.get(identity.client_id)
            if session is not None and session.session_id == identity.session_id:
                self._completed[key] = ticket
                while len(self._completed) > self._result_limit:
                    self._completed.popitem(last=False)
        ticket._finish(result)

    def _run(self) -> None:
        while True:
            with self._condition:
                self.progress.waiting()
                self._condition.wait_for(lambda: self._closed or bool(self._queue))
                self.progress.working()
                if self._closed:
                    return
                self._expire_sessions(self._clock())
                if not self._queue:
                    continue
                ticket = self._queue.popleft()
                if ticket.command.deadline <= self._clock():
                    self._finish(ticket, ControlResult(False, "expired", "Start deadline elapsed"))
                    continue
                ticket.started = True
            try:
                result = self._apply(ticket.command.intent)
                if not isinstance(result, ControlResult):
                    raise TypeError("Control handler must return ControlResult")
            except Exception:
                logger.exception("Control worker failed to apply command")
                result = ControlResult(False, "internal_error", "Control application failed")
            with self._condition:
                self._finish(ticket, result)

    def close(self, timeout: float = 2.0) -> bool:
        """Reject new work, cancel queued work, and wait boundedly for the worker.

        False means a backend is still running. Do not clean up/reuse its hardware
        until it returns; Python cannot safely interrupt a stuck native call.
        """
        with self._condition:
            self._closed = True
            while self._queue:
                self._finish(
                    self._queue.popleft(), ControlResult(False, "shutdown", "Command cancelled")
                )
            self._condition.notify_all()
        self._thread.join(timeout)
        return not self._thread.is_alive()
