"""What one trial may still do, and everything it has open."""

from __future__ import annotations

import contextlib
import socket
import threading
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from syn_recipe.evals.model_calls import RefusedError

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator

# Of one trial, at the same time.
_MAX_HELD_BYTES = 16 * 1024 * 1024
_MAX_LOGGED_REFUSALS = 1000


@dataclass(frozen=True)
class Call:
    """One line of the log. No header and no body, because either can hold a secret."""

    at: float
    path: str
    status: int
    tokens: int
    problem: str = ""


@dataclass(frozen=True)
class Limits:
    requests: int
    tokens: int


@dataclass
class Gate:
    limits: Limits
    note: Callable[[Call], None]
    requests: int = 0
    # Spent, or set aside for a request that is running.
    tokens: int = 0
    is_over: bool = False
    # Held to parse one body at a time: as Python objects it can be many times its size.
    parsing: threading.Lock = field(default_factory=threading.Lock)
    _held_bytes: int = 0
    _refusals: int = 0
    _open: set[socket.socket] = field(default_factory=set)
    _turn: threading.RLock = field(default_factory=threading.RLock)

    def _check(self) -> None:
        if self.is_over:
            raise RefusedError("the trial is over")
        if self.requests >= self.limits.requests:
            raise RefusedError("this trial has used all its requests")

    @contextlib.contextmanager
    def room_for(self, size: int) -> Iterator[None]:
        """Before a body is read, so that a trial cannot fill the host's memory."""
        with self._turn:
            self._check()
            if self._held_bytes + size > _MAX_HELD_BYTES:
                raise RefusedError("too many large requests at the same time")
            self._held_bytes += size
        try:
            yield
        finally:
            with self._turn:
                self._held_bytes -= size

    def reserve(self, tokens: int) -> None:
        """The most a request can cost, before it is sent. So the limit always holds."""
        with self._turn:
            self._check()
            if self.tokens + tokens > self.limits.tokens:
                raise RefusedError("this request could cost more tokens than this trial has left")
            self.requests += 1
            self.tokens += tokens

    def settle(self, reserved: int, spent: int) -> None:
        with self._turn:
            self.tokens += spent - reserved

    def refused(self, call: Call) -> None:
        with self._turn:
            self._refusals += 1
            if self._refusals > _MAX_LOGGED_REFUSALS:
                return
        self.note(call)

    @contextlib.contextmanager
    def holding(self, connection: socket.socket) -> Iterator[None]:
        """While it is open, ``end`` can cut it."""
        with self._turn:
            if self.is_over:
                raise RefusedError("the trial is over")
            self._open.add(connection)
        try:
            yield
        finally:
            with self._turn:
                self._open.discard(connection)

    def end(self) -> None:
        with self._turn:
            self.is_over = True
            for connection in self._open:
                # Of the plain socket. The one of TLS would change what another thread is using.
                with contextlib.suppress(OSError):
                    socket.socket.shutdown(connection, socket.SHUT_RDWR)
