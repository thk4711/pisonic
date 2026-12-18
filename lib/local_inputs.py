"""Nonblocking local adapter: one ticket, ordered edges, latest volume sample."""

from __future__ import annotations

from collections import deque
from time import monotonic
from typing import Callable, Optional

from control_dispatcher import CommandTicket, ControlCommand, ControlDispatcher
from control_state import AcquireVolumeIntent, ControlIntent, ControlState, OwnedVolumeIntent
from input_filters import KnobFilter

LOCAL_OWNER = ("local", "panel")


class LocalInputs:
    def __init__(
        self, dispatcher: ControlDispatcher, state: Callable[[], ControlState], ceiling: int
    ) -> None:
        self.dispatcher, self.state, self.ceiling = dispatcher, state, ceiling
        self.knob = KnobFilter()
        self.edges: deque[tuple[ControlIntent, float]] = deque(maxlen=16)
        self.ticket: Optional[CommandTicket] = None
        self.generation = -1
        self.instance = ""
        self.last_submit = -1.0
        self.dropped_edges = 0
        self.tracking = False
        self.last_result = ""

    def edge(self, intent: ControlIntent) -> None:
        if len(self.edges) == self.edges.maxlen:
            self.dropped_edges += 1
            return
        self.edges.append((intent, monotonic() + 2.0))

    def sample(self, position: Optional[float], now: Optional[float] = None) -> None:
        now = monotonic() if now is None else now
        state = self.state()
        if state.server_instance != self.instance or (
            state.volume_generation != self.generation and state.volume_owner != LOCAL_OWNER
        ):
            self.tracking = False
            if position is not None:
                self.knob.seed(position)
            self.instance = state.server_instance
        self.generation = state.volume_generation
        if position is None:
            self.tracking = False
        self.knob.sample(position)
        if self.ticket is not None:
            if not self.ticket.done:
                return
            result = self.ticket.wait(0)
            self.last_result = result.code
            self.ticket = None
            if (
                result.code in {"stale_volume", "ownership_conflict", "stale_session"}
                and position is not None
            ):
                self.tracking = False
                self.knob.seed(position)
        if now - self.last_submit < 0.05:
            return
        intent = None
        deadline = monotonic() + 2.0
        while self.edges and self.edges[0][1] <= monotonic():
            self.edges.popleft()
            self.dropped_edges += 1
        if self.edges:
            intent, deadline = self.edges.popleft()
        elif position is not None and state.volume is not None:
            if state.volume_owner == LOCAL_OWNER:
                if self.knob.pickup(state.volume, self.ceiling) is not None:
                    self.tracking = True
                if self.tracking:
                    level = self.knob.quantize(self.ceiling)
                    if level is not None and level != state.volume:
                        intent = OwnedVolumeIntent(LOCAL_OWNER, state.volume_token, level)
            else:
                crossing = self.knob.pickup(state.volume, self.ceiling)
                if crossing is not None:
                    intent = AcquireVolumeIntent(LOCAL_OWNER, state.volume_generation, *crossing)
        if intent is not None:
            self.last_submit = now
            self.ticket = self.dispatcher.submit(ControlCommand(intent, deadline))
