"""Where an answer ends, when a call is over, and what is kept of a request that was not sent."""

from __future__ import annotations

import json
import os
import socket
import time
from typing import TYPE_CHECKING, cast

import pytest
from test_http_contract import described
from test_http_tools import (
    _DONE,
    HttpSetup,
    answer,
    comment,
    desk_of,
    is_refused_in_time,
    send,
    service,
    setup,
)

from syn_recipe.evals.broker import RequestRefusedError
from syn_recipe.jobs import http_call
from syn_recipe.jobs.broker import Ask, Desk
from syn_recipe.jobs.registry import Grant, NotSettledError

if TYPE_CHECKING:
    from collections.abc import Callable
    from http.server import BaseHTTPRequestHandler

    from test_http_tools import Service

    from syn_recipe.runtime.hook_dispatch import JsonObject, JsonValue

pytestmark = pytest.mark.unit

__all__ = ["service", "setup"]  # the fixtures

CHUNKS = b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n"

PRIVATE = "private words"
FINE: JsonObject = {"id": "7", "text": PRIVATE}
KEPT = {"tool": "issues", "operation": "comment"}
# What the service says if a test does not change that.
BODY: JsonObject = {"found": []}

# --- where an answer ends -----------------------------------------------------


def _says(service: Service, raw: bytes) -> tuple[str, str]:
    service.say = lambda to: to.wfile.write(raw)
    result = send(service, "comment", _DONE, id="7", text="x")
    return result.outcome.value, result.retry.value


@pytest.mark.parametrize(
    "whole",
    [
        CHUNKS + b"2\r\n{}\r\n0\r\n\r\n",
        CHUNKS + b"2\r\n{}\r\n0\r\nX-Sum: abc\r\nX-B: c\r\n\r\n",
        CHUNKS + b"1;a=b\r\n{\r\n00A\r\n}         \r\n000;c\r\n\r\n",
        # Its value is complete long before its end.
        b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: 12\r\n\r\n{}"
        + b" " * 10,
        b"HTTP/1.1 204 No Content\r\nX-A: b\r\n\r\n",
    ],
    ids=["chunks", "trailer", "extension", "length", "204"],
)
def test_an_answer_that_is_cut_off_anywhere_is_unknown(service: Service, whole: bytes) -> None:
    passed = [
        n for n in range(len(whole)) if _says(service, whole[:n]) != ("unknown", "inspect-first")
    ]
    assert passed == []
    assert len(service.seen) == len(whole)
    assert _says(service, whole) == ("pass", "never")


@pytest.mark.parametrize(
    "raw",
    [
        # Lengths that Python reads as a number, and HTTP does not.
        CHUNKS + b"+2\r\n{}\r\n0\r\n\r\n",
        CHUNKS + b"0x2\r\n{}\r\n0\r\n\r\n",
        CHUNKS + b"0_2\r\n{}\r\n0\r\n\r\n",
        CHUNKS + b"-2\r\n{}\r\n0\r\n\r\n",
        b"HTTP/1.1 200 OK\r\nContent-Length: +2\r\n\r\n{}",
        # Lines and chunks that do not end where they should.
        CHUNKS + b"2\n{}\n0\n\n",
        CHUNKS + b"2\r\n{}  0\r\n\r\n",
        CHUNKS + b"2\r\n{}" + b" \r\n0\r\n\r\n",
        CHUNKS + b"2\r\n{}\r\n0\r\n" + b"X: a\r\n" * 101 + b"\r\n",
        # Two ways to say where it ends that do not agree, or one that is not known.
        b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\nContent-Length: 9\r\n\r\n{}",
        b"HTTP/1.1 200 OK\r\nTransfer-Encoding: gzip, chunked\r\nContent-Length: 2\r\n\r\n{}",
        CHUNKS.replace(b"chunked", b"gzip, chunked") + b"2\r\n{}\r\n0\r\n\r\n",
        b"HTTP/1.1 200 OK\r\nTransfer-Encoding: x\r\nContent-Length: 2\r\n\r\n{}",
    ],
)
def test_an_end_that_is_not_clear_is_unknown(service: Service, raw: bytes) -> None:
    assert _says(service, raw) == ("unknown", "inspect-first")


@pytest.mark.parametrize(
    "raw",
    [
        b"HTTP/1.1 200 OK\r\nContent-Length: " + b"0" * 5000 + b"2\r\n\r\n{}",
        CHUNKS + b"0" * 5000 + b"2\r\n{}\r\n" + b"0" * 5000 + b"\r\n\r\n",
        CHUNKS + b"2\r\n{}\r\n0\r\n" + b"X: a\r\n" * 100 + b"\r\n",
    ],
    ids=["length", "chunks", "trailers"],
)
def test_an_unusual_end_that_is_clear_counts(service: Service, raw: bytes) -> None:
    assert _says(service, raw) == ("pass", "never")


# --- when a call is over ------------------------------------------------------


def _slow(on: type, name: str) -> Callable[[pytest.MonkeyPatch], None]:
    """Makes one step take longer than the whole call may."""

    def patch(monkeypatch: pytest.MonkeyPatch) -> None:
        real = getattr(on, name)

        def late(*args: object) -> object:
            time.sleep(1.1)
            return real(*args)

        monkeypatch.setattr(on, name, late)

    return patch


def _slow_reading(monkeypatch: pytest.MonkeyPatch) -> None:
    real = Ask.read

    def late(request: JsonObject) -> Ask:
        time.sleep(1.1)
        return real(request)

    monkeypatch.setattr(Ask, "read", late)


def _slow_after_connecting(monkeypatch: pytest.MonkeyPatch) -> None:
    real = http_call._Socket.connect

    def late(self: http_call._Socket, place: str) -> None:
        real(self, place)
        time.sleep(1.1)

    monkeypatch.setattr(http_call._Socket, "connect", late)


# Waiting for the lock is in test_http_tools.py.
@pytest.mark.parametrize(
    "slow",
    [
        _slow_reading,
        _slow(Desk, "_problem"),
        _slow(Desk, "_carry_out"),
        _slow(Grant, "check"),
        _slow(http_call._Connection, "connect"),
        _slow_after_connecting,
    ],
    ids=["reading", "input checks", "between", "registration", "before connect", "after connect"],
)
def test_every_step_counts(
    setup: HttpSetup,
    service: Service,
    monkeypatch: pytest.MonkeyPatch,
    slow: Callable[[pytest.MonkeyPatch], None],
) -> None:
    setup.describe(described(timeout_s=1))
    setup.sign(allows=["mutating"])
    desk = desk_of(setup, service)
    slow(monkeypatch)
    is_refused_in_time(setup, service, desk)


def _slow_parsing(monkeypatch: pytest.MonkeyPatch) -> None:
    real = http_call.parse_json

    def late(raw: bytes, what: str) -> JsonValue:
        time.sleep(1.1)
        return real(raw, what)

    monkeypatch.setattr(http_call, "parse_json", late)


def _slow_second_check(monkeypatch: pytest.MonkeyPatch) -> None:
    waits = iter([0, 1.1])
    monkeypatch.setattr(Grant, "check", lambda _: time.sleep(next(waits)))


@pytest.mark.parametrize("slow", [_slow_parsing, _slow_second_check])
def test_an_answer_in_time_keeps_its_class_if_our_own_work_is_slow(
    setup: HttpSetup,
    service: Service,
    monkeypatch: pytest.MonkeyPatch,
    slow: Callable[[pytest.MonkeyPatch], None],
) -> None:
    """The change is known to be done."""
    setup.describe(described(timeout_s=1))
    setup.sign(allows=["mutating"])
    desk = desk_of(setup, service)
    slow(monkeypatch)
    said, record = comment(desk, FINE)
    assert (said["outcome"], said["retry"], said["data"]) == ("pass", "never", {"body": BODY})
    assert cast("float", record["seconds"]) > 1


def test_an_answer_whose_last_byte_is_late_is_unknown(setup: HttpSetup, service: Service) -> None:
    def say(to: BaseHTTPRequestHandler) -> None:
        to.wfile.write(b"HTTP/1.1 200 OK\r\nContent-Length: 3\r\n\r\n{}")
        time.sleep(1.3)
        to.wfile.write(b" ")

    service.say = say
    setup.describe(described(timeout_s=1))
    setup.sign(allows=["mutating"])
    said, _ = comment(desk_of(setup, service), FINE)
    assert (said["outcome"], said["retry"]) == ("unknown", "inspect-first")


# --- what is kept -------------------------------------------------------------


def _of_the_request(record: JsonObject) -> JsonObject:
    return {name: record[name] for name in ("tool", "operation", "inputs") if name in record}


@pytest.mark.parametrize(
    "inputs",
    [
        {"text": PRIVATE},
        FINE | {"more": PRIVATE},
        {"id": 7, "text": PRIVATE},
        {"id": "..", "text": PRIVATE},
        [PRIVATE],
        PRIVATE,
    ],
)
def test_inputs_that_are_refused_are_not_kept(
    setup: HttpSetup, service: Service, inputs: JsonValue
) -> None:
    setup.sign(allows=["mutating"])
    said, record = comment(desk_of(setup, service), inputs)
    assert (said["outcome"], record["outcome"], record["status"]) == ("refused", "refused", None)
    assert _of_the_request(record) == KEPT
    assert PRIVATE not in json.dumps(record)


def test_an_operation_that_is_not_allowed_is_kept_without_inputs(
    setup: HttpSetup, service: Service
) -> None:
    said, record = comment(desk_of(setup, service), FINE)
    assert "does not allow" in str(said["detail"])
    assert _of_the_request(record) == KEPT


def test_a_name_that_no_operation_has_is_not_kept(setup: HttpSetup, service: Service) -> None:
    desk = desk_of(setup, service)
    for tool in ("issues", PRIVATE):
        desk.answer({"tool": tool, "operation": PRIVATE, "inputs": FINE})
    ours, unknown = map(json.loads, desk.record.read_text().splitlines())
    assert (_of_the_request(ours), _of_the_request(unknown)) == ({"tool": "issues"}, {})
    assert PRIVATE not in desk.record.read_text()


def _too_late(desk: Desk, _: pytest.MonkeyPatch) -> None:
    desk.submission.door._lock.acquire()


def _job_is_over(desk: Desk, _: pytest.MonkeyPatch) -> None:
    desk.submission.door.close(RequestRefusedError("the job is over"))


def _tool_changed(_: Desk, monkeypatch: pytest.MonkeyPatch) -> None:
    def check(_: Grant) -> None:
        msg = "is not what was registered"
        raise NotSettledError(msg)

    monkeypatch.setattr(Grant, "check", check)


def _job_is_broken(desk: Desk, _: pytest.MonkeyPatch) -> None:
    desk.broken = NotSettledError("another tool changed")


def _no_connector(desk: Desk, _: pytest.MonkeyPatch) -> None:
    desk.connectors = desk.connectors.with_name("none")


@pytest.mark.parametrize(
    ("stop", "outcome"),
    [
        (_too_late, "refused"),
        (_job_is_over, "refused"),
        (_tool_changed, "unknown"),
        (_job_is_broken, "unknown"),
        (_no_connector, "no-verdict"),
    ],
)
def test_inputs_that_were_not_sent_are_not_kept(
    setup: HttpSetup,
    service: Service,
    monkeypatch: pytest.MonkeyPatch,
    stop: Callable[[Desk, pytest.MonkeyPatch], None],
    outcome: str,
) -> None:
    setup.describe(described(timeout_s=1))
    setup.sign(allows=["mutating"])
    desk = desk_of(setup, service)
    stop(desk, monkeypatch)
    said, record = comment(desk, FINE)
    assert (said["outcome"], record["outcome"], service.seen) == (outcome, outcome, [])
    assert _of_the_request(record) == KEPT
    assert PRIVATE not in json.dumps(record)


def _is_no(to: BaseHTTPRequestHandler) -> None:
    answer(to, 409, b"{}")


def _hangs_up(_: BaseHTTPRequestHandler) -> None:
    """Without an answer."""


@pytest.mark.parametrize(("say", "outcome"), [(_is_no, "refused"), (_hangs_up, "unknown")])
def test_what_was_sent_is_kept(
    setup: HttpSetup, service: Service, say: Callable[[BaseHTTPRequestHandler], None], outcome: str
) -> None:
    """Also if the service refused it, or nobody knows what became of it."""
    no: JsonObject = {"status": 409, "class": "refused", "retry": "never"}
    setup.describe(described(statuses=[no]))
    setup.sign(allows=["mutating"])
    service.say = say
    _, record = comment(desk_of(setup, service), FINE)
    assert record["outcome"] == outcome
    assert _of_the_request(record) == KEPT | {"inputs": FINE}


def test_inputs_are_kept_if_the_first_write_fails(
    setup: HttpSetup, service: Service, monkeypatch: pytest.MonkeyPatch
) -> None:
    """From when the broker begins to send, nobody can say that nothing has left."""

    def connect(self: http_call._Socket, _: str) -> None:
        ours, theirs = socket.socketpair()
        os.dup2(ours.fileno(), self.fileno())
        ours.close()
        theirs.close()

    monkeypatch.setattr(http_call._Socket, "connect", connect)
    setup.sign(allows=["mutating"])
    said, record = comment(desk_of(setup, service), FINE)
    assert (said["outcome"], said["retry"]) == ("unknown", "inspect-first")
    assert _of_the_request(record) == KEPT | {"inputs": FINE}


def test_what_was_sent_is_kept_if_the_tool_changed_meanwhile(
    setup: HttpSetup, service: Service
) -> None:
    def say(to: BaseHTTPRequestHandler) -> None:
        (setup.installed / "more").touch()
        answer(to, 200, b"{}")

    setup.sign(allows=["mutating"])
    service.say = say
    said, record = comment(desk_of(setup, service), FINE)
    assert said["detail"] == "the broker failed"
    assert _of_the_request(record) == KEPT | {"inputs": FINE}
