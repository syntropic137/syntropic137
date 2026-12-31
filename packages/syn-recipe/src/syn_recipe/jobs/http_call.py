"""Carry out one operation of a tool that is only a description, over the connector's socket.

The socket is the listener that only the broker reaches (ADR-080, D9). Who listens there adds the
credential and knows the real host, so nothing here holds either of them. One request is sent, once:
no redirect is followed, no proxy variable is read and no cookie is kept.
"""

from __future__ import annotations

import contextlib
import json
import socket
import time
from dataclasses import dataclass
from http import HTTPStatus
from http.client import HTTPConnection, HTTPException
from pathlib import Path
from typing import TYPE_CHECKING
from urllib.parse import quote, urlencode

from syn_recipe.http_manifest import PLAIN_IN_PATH, input_in
from syn_recipe.jobs.http_body import NotWholeError, read_whole
from syn_recipe.manifest import ExitClass, Retry
from syn_recipe.runtime.hook_dispatch import HookFailure, parse_json
from syn_recipe.tools import MAX_OUTPUT_BYTES, ToolResult

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping
    from contextlib import AbstractContextManager
    from http.client import HTTPResponse

    from _typeshed import ReadableBuffer, WriteableBuffer
    from pydantic import JsonValue

    from syn_recipe.http_manifest import HttpContract, HttpOperation
    from syn_recipe.runtime.hook_dispatch import JsonObject

# Where docker-compose.yaml mounts the volume that envoy-proxy and api share. The same path is in
# docker/sidecar-proxy/render_envoy.py.
CONNECTORS = Path("/run/syn-tool-broker/broker.sock")
# On an answer that the connector gave itself, without asking the service.
_CONNECTOR_REFUSED = "x-syn-tools-refused"
# Tells the connector what the contract says about the credential. It refuses if that is not so.
_DELIVERY = "X-Syn-Tools-Delivery"
# How long to look for something after a 204, which has to be the end.
_LOOK_S = 0.2
_LONGEST_HEAD = 64 * 1024
_END_OF_HEAD = b"\r\n\r\n"
_LATE = "its time was over before it was its turn, so nothing was sent; it can be asked again"
_UNREACHED = "the connector cannot be reached, so nothing was sent"


@dataclass
class Attempt:
    """One call of an agent. Whoever takes it makes this first, and nobody makes another."""

    # By the monotonic clock. The time that the contract gives begins here.
    started: float
    # Set when the broker begins to send. Until then nobody can have seen the request. From then on
    # some of it may have left, also if the first write fails.
    is_sent: bool = False


@dataclass(frozen=True)
class _Sent:
    method: str
    target: str
    body: bytes | None


@dataclass(frozen=True)
class _Outcome:
    outcome: ExitClass
    retry: Retry
    detail: str


class _Socket(socket.socket):
    """One deadline for all that is done with it. A timeout alone starts again at every byte."""

    def __init__(self, attempt: Attempt, until: float) -> None:
        super().__init__(socket.AF_UNIX)
        self._attempt, self._end = attempt, until
        # What came first, up to a little more than an answer without a body can have.
        self.start = b""

    def hurry(self, seconds: float) -> None:
        self._end = min(self._end, time.monotonic() + seconds)

    def tick(self) -> None:
        left = self._end - time.monotonic()
        if left <= 0:
            raise TimeoutError
        self.settimeout(left)

    def sendall(self, data: ReadableBuffer, flags: int = 0, /) -> None:
        self.tick()
        self._attempt.is_sent = True
        super().sendall(data, flags)

    def recv_into(self, buffer: WriteableBuffer, nbytes: int = 0, flags: int = 0) -> int:
        self.tick()
        count = super().recv_into(buffer, nbytes, flags)
        if len(self.start) < _LONGEST_HEAD:
            self.start += memoryview(buffer)[:count]
        return count


class _Connection(HTTPConnection):
    """To the synthetic host of a connector, whatever the name would resolve to."""

    def __init__(self, connector: str, place: Path, attempt: Attempt, until: float) -> None:
        super().__init__(f"{connector}.tool.syn")
        self._place = place
        self.wire = _Socket(attempt, until)

    def connect(self) -> None:
        self.sock = self.wire
        self.wire.tick()
        self.wire.connect(str(self._place))

    def close(self) -> None:
        super().close()
        # Also if it was never connected.
        self.wire.close()

    def has_only_a_head(self, response: HTTPResponse) -> bool:
        """Python stops reading after a 204, and says nothing of a head that is cut off."""
        self.wire.hurry(_LOOK_S)
        with contextlib.suppress(TimeoutError):
            response.fp.peek(1)
        start = self.wire.start
        return start.endswith(_END_OF_HEAD) and start.count(_END_OF_HEAD) == 1


def _segment(text: str, inputs: Mapping[str, str]) -> str:
    name = input_in(text)
    if name is None:
        return quote(text, safe=PLAIN_IN_PATH)
    return quote(inputs[name], safe="")


def _filled(value: JsonValue, inputs: Mapping[str, JsonValue]) -> JsonValue:
    if isinstance(value, str):
        name = input_in(value)
        return value if name is None else inputs[name]
    if isinstance(value, list):
        return [_filled(item, inputs) for item in value]
    if isinstance(value, dict):
        return {key: _filled(item, inputs) for key, item in value.items()}
    return value


def _build(operation: HttpOperation, inputs: Mapping[str, JsonValue]) -> _Sent:
    http = operation.http
    kinds = operation.input.properties
    texts = {name: kinds[name].as_text(value) for name, value in inputs.items()}
    target = "/" + "/".join(_segment(text, texts) if text else "" for text in http.segments)
    if http.query:
        # Each value is filled by itself, so none can add a second parameter.
        pairs = [(key, _filled(value, texts)) for key, value in http.query.items()]
        target += "?" + urlencode(pairs, quote_via=quote, safe="")
    if http.json_ is None:
        return _Sent(http.method, target, None)
    # Only here does a number stay a number.
    values = {name: kinds[name].as_json(value) for name, value in inputs.items()}
    return _Sent(http.method, target, json.dumps(_filled(http.json_, values)).encode())


def _unknown(detail: str) -> _Outcome:
    """The service may have done it, so "try again" would be bad advice."""
    return _Outcome(ExitClass.UNKNOWN, Retry.INSPECT_FIRST, detail)


def _meaning(contract: HttpContract, status: int) -> _Outcome:
    for listed in contract.statuses:
        if listed.status == status:
            return _Outcome(listed.class_, listed.retry, listed.meaning)
    return _unknown("the contract does not declare this status")


def call_http(
    contract: HttpContract,
    operation: str,
    inputs: Mapping[str, JsonValue],
    connectors: Path,
    starting: Callable[[float], AbstractContextManager[object]],
    attempt: Attempt,
) -> ToolResult:
    """The caller has checked ``inputs`` against the contract.

    ``starting`` is held until the request is sent, and raises if it may not be. It gets the end of
    the whole call, by the monotonic clock, and raises TimeoutError if it has to wait longer.

    The call ends when the whole answer is here. What is known then stays true, however long our own
    work on it takes, so the time is not looked at again.
    """

    def result(
        what: _Outcome, status: int | None = None, data: JsonObject | None = None
    ) -> ToolResult:
        name = f"{contract.id}@{contract.version}"
        said = (what.outcome, what.retry, None, what.detail, data or {}, status)
        return ToolResult(name, operation, *said)

    asked = next(o for o in contract.operations if o.name == operation)
    sent = _build(asked, inputs)
    until = attempt.started + contract.timeout_s
    connection = _Connection(contract.credential.ref, connectors, attempt, until)
    with contextlib.closing(connection):
        try:
            with starting(until):
                _send(connection, sent, contract.credential.delivery)
            return result(*_answer(connection, contract))
        except TimeoutError:
            detail = f"no answer within {contract.timeout_s} s"
            unsent = _Outcome(ExitClass.REFUSED, Retry.AFTER_CHANGE, _LATE)
        except (OSError, HTTPException):
            detail = "the connection ended without a whole answer"
            unsent = _Outcome(ExitClass.NO_VERDICT, Retry.INSPECT_FIRST, _UNREACHED)
        return result(_unknown(detail) if attempt.is_sent else unsent)


def _send(connection: _Connection, sent: _Sent, delivery: str) -> None:
    # Asked for as it is: a small compressed answer could become a very long one.
    headers = {"Accept": "application/json", "Accept-Encoding": "identity", "Connection": "close"}
    headers[_DELIVERY] = delivery
    if sent.body is not None:
        headers["Content-Type"] = "application/json"
    connection.request(sent.method, sent.target, sent.body, headers)


def _answer(
    connection: _Connection, contract: HttpContract
) -> tuple[_Outcome, int, JsonObject | None]:
    with contextlib.closing(connection.getresponse()) as response:
        return _read(connection, response, contract)


def _read(
    connection: _Connection, response: HTTPResponse, contract: HttpContract
) -> tuple[_Outcome, int, JsonObject | None]:
    status = response.status
    if response.getheader(_CONNECTOR_REFUSED) is not None:
        # Its 404 is about its own list of paths, and no word of the service.
        detail = "the connector did not let this request through; its operator has to look"
        return _Outcome(ExitClass.NO_VERDICT, Retry.INSPECT_FIRST, detail), status, None
    meaning = _meaning(contract, status)
    if status == HTTPStatus.NO_CONTENT:
        has_length = response.getheader("Content-Length", "0").strip() != "0"
        if has_length or not connection.has_only_a_head(response):
            return _unknown("a 204 has to end after its head, and this one does not"), status, None
        return meaning, status, None
    what, data = _with_body(response, meaning)
    return what, status, data


def _with_body(response: HTTPResponse, meaning: _Outcome) -> tuple[_Outcome, JsonObject | None]:
    """The meaning of the status counts only with a body that is one whole JSON value."""
    if response.getheader("Content-Encoding", "identity").strip().lower() != "identity":
        return _unknown("the answer is compressed, which was not asked for"), None
    try:
        raw = read_whole(response, MAX_OUTPUT_BYTES)
    except NotWholeError as err:
        return _unknown(str(err)), None
    try:
        # Any value can be the answer, and a result needs an object: so always under one name.
        return meaning, {"body": parse_json(raw, "the answer")}
    except HookFailure:
        # Also for a status that is listed: a proxy on the way says 429 or 503 as well.
        detail = f"{meaning.detail}; the answer was not one valid JSON value"
        return _unknown(detail.removeprefix("; ")), None
