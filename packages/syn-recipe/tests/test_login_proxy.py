"""A real client, forwarder, TLS and proxy, and a fake provider."""

from __future__ import annotations

import gc
import http.client
import json
import os
import socket
import ssl
import subprocess
import sys
import threading
import time
import traceback
import weakref
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import TYPE_CHECKING

import pytest

from syn_recipe.evals import gate as gates
from syn_recipe.evals import login_proxy
from syn_recipe.evals.gate import Call, Gate, Limits
from syn_recipe.evals.login_proxy import login_from, serve
from syn_recipe.evals.model_calls import CLAUDE, Cost, RefusedError, Spending, read_body
from syn_recipe.runtime import forward

if TYPE_CHECKING:
    from collections.abc import Iterator
    from contextlib import AbstractContextManager

    from syn_recipe.runtime.hook_dispatch import JsonObject

pytestmark = pytest.mark.unit

# Claude's rules at an address that can never exist, so no test can reach the real one.
FAKE = replace(CLAUDE, host="provider.test")
MODEL = "claude-opus-5-6"
EVAL = "the-login-for-evals"
ASK: JsonObject = {
    "model": MODEL,
    "max_tokens": 1000,
    "messages": [{"role": "user", "content": "hello"}],
}
STREAM = (
    b'event: message_start\ndata: {"type":"message_start","message":{"usage":'
    b'{"input_tokens":10,"cache_read_input_tokens":5,"output_tokens":1}}}\n\n'
    b'event: message_delta\ndata: {"type":"message_delta","usage":{"output_tokens":7}}\n\n'
)
STOP = b'event: message_stop\ndata: {"type":"message_stop"}\n\n'


class World:
    """One trial with its proxy, and the provider that it calls."""

    def __init__(self, place: Path) -> None:
        self.place = place
        self.calls: list[Call] = []
        self.received: list[tuple[str, dict[str, str], bytes]] = []
        self.answer = STREAM + STOP
        self.status = 200
        self.promised = 0
        self.arrived, self.may_answer = threading.Event(), threading.Event()
        self.may_answer.set()
        self.limits = Limits(requests=100, tokens=100_000)
        world = self

        class Fake(BaseHTTPRequestHandler):
            def do_POST(self) -> None:
                raw = self.rfile.read(int(self.headers["Content-Length"]))
                headers = {k.lower(): v for k, v in self.headers.items()}
                world.received.append((self.path, headers, raw))
                world.arrived.set()
                world.may_answer.wait(30)
                self.send_response(world.status)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Set-Cookie", "session=secret")
                if world.promised:
                    self.send_header("Content-Length", str(world.promised))
                self.end_headers()
                self.wfile.write(world.answer)

            def log_message(self, format: str, *args: object) -> None:
                pass

        self.provider = ThreadingHTTPServer(("127.0.0.1", 0), Fake)
        threading.Thread(target=self.provider.serve_forever, daemon=True).start()

    def open(self) -> AbstractContextManager[Path]:
        return serve(
            FAKE,
            frozenset({MODEL}),
            self.limits,
            EVAL,
            self.place,
            self.calls.append,
            connect=self.connect,
        )

    def connect(self) -> http.client.HTTPConnection:
        return http.client.HTTPConnection("127.0.0.1", self.provider.server_port, timeout=10)


@pytest.fixture(autouse=True)
def no_real_provider(monkeypatch: pytest.MonkeyPatch) -> None:
    def refuse(host: str) -> None:
        pytest.fail(f"a test wanted to call {host}")

    monkeypatch.setattr(login_proxy, "_to_provider", refuse)


@pytest.fixture
def world(tmp_path: Path) -> Iterator[World]:
    made = World(tmp_path / "trial")
    yield made
    made.provider.shutdown()
    made.provider.server_close()


def _raw(shown: Path, connect_to: str = "provider.test:443") -> socket.socket:
    client = socket.socket(socket.AF_UNIX)
    client.settimeout(10)
    # As in the container, where the path is short.
    with pytest.MonkeyPatch.context() as patch:
        patch.chdir(shown)
        client.connect("model.sock")
    client.sendall(f"CONNECT {connect_to} HTTP/1.1\r\nHost: {connect_to}\r\n\r\n".encode())
    return client


def _secure(shown: Path) -> http.client.HTTPConnection:
    client = _raw(shown)
    said = b""
    while not said.endswith(b"\r\n\r\n"):
        part = client.recv(1)
        if not part:
            client.close()
            raise ConnectionResetError
        said += part
    assert b" 200 " in said.split(b"\r\n")[0]
    context = ssl.create_default_context(cafile=str(shown / "ca.pem"))
    connection = http.client.HTTPConnection("provider.test")
    connection.sock = context.wrap_socket(client, server_hostname="provider.test")
    return connection


def ask(
    shown: Path,
    body: JsonObject | bytes = ASK,
    path: str = "/v1/messages?beta=true",
    method: str = "POST",
    **headers: str,
) -> tuple[int, bytes]:
    connection = _secure(shown)
    raw = body if isinstance(body, bytes) else json.dumps(body).encode()
    sent = {"Authorization": f"Bearer {EVAL}"}
    sent |= {name.replace("_", "-"): value for name, value in headers.items()}
    connection.request(method, path, raw, sent)
    response = connection.getresponse()
    assert response.getheader("Set-Cookie") is None
    return response.status, response.read()


BETAS = "oauth-2025-04-20, effort-2025-11-24"


def test_a_request_is_passed_on_with_the_login_it_has(world: World) -> None:
    with world.open() as shown:
        status, said = ask(shown, Anthropic_Beta=BETAS, X_App="cli", X_Smuggled="secret")
        in_the_container = b"".join(p.read_bytes() for p in shown.iterdir() if p.is_file())
    ((path, headers, raw),) = world.received
    assert (status, said, path, json.loads(raw)) == (
        200,
        STREAM + STOP,
        "/v1/messages?beta=true",
        ASK,
    )
    assert headers == {
        "authorization": f"Bearer {EVAL}",
        "anthropic-beta": BETAS,
        "x-app": "cli",
        "accept-encoding": "identity",
        "host": headers["host"],
        "content-length": str(len(raw)),
    }
    assert EVAL.encode() not in in_the_container
    assert b"PRIVATE KEY" not in in_the_container
    (call,) = world.calls
    assert (call.path, call.status, call.tokens, call.problem) == (path, 200, 22, "")


@pytest.mark.parametrize(
    "headers",
    [
        {"Authorization": "Bearer the-login-of-the-agent"},
        {"Authorization": f"Bearer {EVAL}x"},
        {"Authorization": EVAL},
        {"Authorization": ""},
        {"X_Api_Key": "sk-ant-api"},
        {"Cookie": "session=x"},
        {"X_Goog_Api_Key": "x"},
        {"Proxy_Authorization": "Basic x"},
        {"Anthropic_Beta": "oauth-2025-04-20,files-api-2025-04-14"},
        {"Anthropic_Beta": "mcp-client-2025-11-20"},
        {"Anthropic_Beta": "OAUTH-2025-04-20"},
        {"X_App": "a\r\n b"},
        {"User_Agent": "\xe9"},
    ],
)
def test_another_login_or_an_unknown_beta_is_refused(world: World, headers: dict[str, str]) -> None:
    with world.open() as shown:
        assert ask(shown, **headers)[0] == 403
    assert world.received == []


@pytest.mark.parametrize(
    ("name", "values"),
    [
        ("Authorization", [f"Bearer {EVAL}", "Bearer another"]),
        ("Anthropic-Beta", ["oauth-2025-04-20", "files-api-2025-04-14"]),
        ("Content-Encoding", ["identity", "gzip"]),
        ("Content-Encoding", ["identity", "identity"]),
    ],
)
def test_a_header_that_is_there_twice_is_refused(
    world: World, name: str, values: list[str]
) -> None:
    raw = json.dumps(ASK).encode()
    with world.open() as shown:
        connection = _secure(shown)
        connection.putrequest("POST", "/v1/messages")
        if name != "Authorization":
            connection.putheader("Authorization", f"Bearer {EVAL}")
        for value in values:
            connection.putheader(name, value)
        connection.putheader("Content-Length", str(len(raw)))
        connection.endheaders(raw)
        assert connection.getresponse().status == 403
    assert world.received == []


def test_a_request_without_a_login_is_refused(world: World) -> None:
    with world.open() as shown:
        connection = _secure(shown)
        connection.request("POST", "/v1/messages", json.dumps(ASK))
        assert connection.getresponse().status == 403
    assert world.received == []


def test_nothing_the_agent_wrote_gets_into_the_log(world: World) -> None:
    """The log is on the host and is read there, so it could carry a secret out."""
    secret = "s3cret"
    tool, block = {"type": secret, "name": "x"}, {"type": secret}
    with world.open() as shown:
        told = [
            ask(shown, _with(tools=[tool]))[1],
            ask(shown, _with(messages=[{"role": "user", "content": [block]}]))[1],
            ask(shown, _with(**{secret: 1}))[1],
            ask(shown, Anthropic_Beta=secret)[1],
        ]
        ask(shown, path=f"/{secret}?tok={secret}")
        ask(shown, path=f"/v1/messages?tok={secret}", method="GET")
        ask(shown, Host=secret)
        ask(shown, _with(model=secret))
        ask(shown, Authorization=secret)
        with _raw(shown, f"{secret}.test:443") as client:
            assert b" 403 " in client.recv(4096)
    assert len(world.calls) == 10
    assert secret not in str(world.calls)
    assert {call.path for call in world.calls} == {
        "POST /v1/messages?beta=true",
        "POST <refused target>",
        "GET <refused target>",
        "CONNECT <refused target>",
    }
    # The agent may know what was wrong. It wrote it.
    assert all(secret.encode() in answer for answer in told)


def _with(**more: object) -> JsonObject:
    return ASK | more  # type: ignore[operator]


def _nested(depth: int) -> JsonObject:
    block: JsonObject = {"type": "text", "text": "x"}
    for _ in range(depth):
        block = {"type": "tool_result", "tool_use_id": "t", "content": [block]}
    return _with(messages=[{"role": "user", "content": [block]}])


LINK = {"type": "image", "source": {"type": "url", "url": "https://x.test/secret"}}


@pytest.mark.parametrize(
    "body",
    [
        _with(tools=[{"type": "web_search_20260318", "name": "web_search"}]),
        _with(tools=[{"type": "web_fetch_20260318", "name": "web_fetch"}]),
        _with(tools=[{"type": "code_execution_20250825", "name": "code"}]),
        _with(tools={"type": "web_search_20260318"}),
        _with(tools=[{"type": None, "name": "x"}]),
        _with(mcp_servers=[{"type": "url", "url": "https://x.test"}]),
        _with(container="c"),
        _with(output_config={"effort": "high", "format": {"type": "json_schema", "schema": {}}}),
        _with(tools=[{"name": "x", "input_schema": {}, "strict": True}]),
        _with(tools=[{"name": "x", "input_schema": {}, "allowed_callers": ["code_execution"]}]),
        _with(model="claude-fable-5-2"),
        _with(messages=[{"role": "user", "content": [LINK]}]),
        _with(system=[{"type": "document", "source": {"type": "file", "file_id": "f"}}]),
        _with(messages=[{"role": "user", "content": [{"type": "container_upload"}]}]),
        _with(
            messages=[
                {
                    "role": "user",
                    "content": [{"type": "tool_result", "tool_use_id": "t", "content": [LINK]}],
                }
            ]
        ),
        _with(
            messages=[
                {
                    "role": "user",
                    "content": [
                        {"type": "document", "source": {"type": "content", "content": [LINK]}}
                    ],
                }
            ]
        ),
        _with(max_tokens="many"),
        _with(model=[MODEL]),
        _with(model={"a": 1}),
        _with(system=[{"type": "image", "source": {"type": ["url"]}}]),
        _with(system=[{"type": ["text"]}]),
        {k: v for k, v in ASK.items() if k != "max_tokens"},
        _with(context_management={"edits": [{"type": "compact_20260112"}]}),
        json.dumps(ASK).replace('"max_tokens"', '"tools": [], "tools"').encode(),
        b'{"model": NaN}',
        b"[]",
        b"\xff",
        b"[" * 100_000,
    ],
)
def test_what_could_reach_out_at_the_provider_is_refused(
    world: World, body: JsonObject | bytes
) -> None:
    with world.open() as shown:
        status, _ = ask(shown, body)
    assert (status, world.received) == (403, [])
    assert [call.problem != "" for call in world.calls] == [True]


def test_a_request_that_is_nested_too_deeply_is_refused(world: World) -> None:
    with world.open() as shown:
        assert ask(shown, _nested(20))[0] == 200
        status, said = ask(shown, _nested(450))
    assert (status, b"nested too deeply" in said) == (403, True)
    assert [call.status for call in world.calls] == [200, 403]


def test_the_agents_own_tools_may_look_like_anything(world: World) -> None:
    use = {"type": "tool_use", "id": "t", "name": "Read", "input": {"source": LINK["source"]}}
    body = _with(
        tools=[{"name": "Read", "input_schema": {}}, {"type": "custom", "name": "Edit"}],
        messages=[{"role": "assistant", "content": [use]}],
    )
    with world.open() as shown:
        assert ask(shown, body)[0] == 200


@pytest.mark.parametrize(
    "path",
    [
        "/v1/messages/batches",
        "/v1/messages/",
        "/v1/messages?beta=true&x=1",
        "/v1/files",
        "/v1/oauth/token",
        "/api/oauth/usage",
        "/v1/messages/../files",
        "/v1/messages%2f..%2ffiles",
        "https://provider.test/v1/messages",
    ],
)
def test_other_paths_are_refused(world: World, path: str) -> None:
    with world.open() as shown:
        assert ask(shown, path=path)[0] == 403
    assert world.received == []


@pytest.mark.parametrize("method", ["GET", "PUT", "DELETE", "OPTIONS"])
def test_other_methods_are_refused(world: World, method: str) -> None:
    with world.open() as shown:
        assert ask(shown, method=method)[0] == 403
    assert world.received == []


@pytest.mark.parametrize(
    "headers",
    [
        {"Host": "platform.claude.com"},
        {"Content_Encoding": "gzip"},
        {"Transfer_Encoding": "chunked"},
        {"Content_Length": "999999999"},
        {"Content_Length": "-1"},
    ],
)
def test_a_request_that_can_be_read_in_two_ways_is_refused(
    world: World, headers: dict[str, str]
) -> None:
    with world.open() as shown:
        assert ask(shown, **headers)[0] == 403
    assert world.received == []


@pytest.mark.parametrize(
    "target",
    [
        "github.com:443",
        "provider.test:80",
        "provider.test.x.test:443",
        "169.254.169.254:80",
    ],
)
def test_no_tunnel_leads_elsewhere(world: World, target: str) -> None:
    with world.open() as shown, _raw(shown, target) as client:
        assert b" 403 " in client.recv(4096).split(b"\r\n")[0]
    assert world.received == []


# What the request can cost at most, as the proxy sees it.
MOST = len(json.dumps(ASK)) + 5_000 + 1_000


def test_a_trial_cannot_spend_more_than_its_share(world: World) -> None:
    # The first call really costs 22, so the second still fits, and the third does not.
    world.limits = Limits(requests=100, tokens=MOST + 22)
    with world.open() as shown:
        assert [ask(shown)[0] for _ in range(3)] == [200, 200, 403]
    world.limits = Limits(requests=100, tokens=MOST - 1)
    with world.open() as shown:
        assert ask(shown)[0] == 403
    world.limits = Limits(requests=1, tokens=MOST * 9)
    with world.open() as shown:
        assert [ask(shown)[0] for _ in range(2)] == [200, 403]


def test_two_calls_at_once_do_not_share_the_last_tokens(world: World) -> None:
    world.limits = Limits(requests=100, tokens=MOST * 2 - 1)
    world.may_answer.clear()
    with world.open() as shown, ThreadPoolExecutor() as pool:
        first = pool.submit(ask, shown)
        assert world.arrived.wait(10)
        assert ask(shown)[0] == 403
        world.may_answer.set()
        assert first.result(10)[0] == 200


SAID = Cost(input=500, output=1000)


@pytest.mark.parametrize(
    ("answer", "status", "tokens"),
    [
        (STREAM + STOP, 200, 22),
        # The input is known by then, the output is not.
        (STREAM, 200, 15 + 1000),
        (b"", 200, 1500),
        (b"", 500, 1500),
        (b'{"type":"error"}', 429, 0),
        (b'{"type":"message","usage":{"input_tokens":3,"output_tokens":4}}', 200, 7),
    ],
)
def test_what_an_answer_does_not_say_counts_in_full(
    answer: bytes, status: int, tokens: int
) -> None:
    spending = Spending(SAID)
    assert spending.total() == 0
    spending.starts()
    assert spending.total() == 1500
    spending.answered(status)
    spending.see(answer)
    assert spending.total() == tokens


@pytest.mark.parametrize("size", [1, 7, 10_000])
def test_usage_is_found_wherever_the_answer_is_split(size: int) -> None:
    whole = STREAM + STOP
    spending = Spending(SAID)
    spending.starts()
    for start in range(0, len(whole), size):
        spending.see(whole[start : start + size])
    assert spending.total() == 22


def test_a_small_attachment_can_cost_a_lot() -> None:
    def cost(kind: str) -> int:
        block = {"type": kind, "source": {"type": "base64", "data": "aa"}}
        inside = {"type": "tool_result", "tool_use_id": "t", "content": [block]}
        body = _with(messages=[{"role": "user", "content": [inside]}])
        return CLAUDE.check("/v1/messages", body, 100, frozenset({MODEL})).input

    assert (cost("image"), cost("document")) == (15_100, 1_005_100)


def test_counting_tokens_is_free(world: World) -> None:
    world.limits = Limits(requests=100, tokens=0)
    with world.open() as shown:
        assert ask(shown, path="/v1/messages/count_tokens")[0] == 200


def test_the_end_of_a_trial_cuts_a_call_that_is_running(world: World) -> None:
    world.may_answer.clear()
    with ThreadPoolExecutor() as pool:
        with world.open() as shown:
            running = pool.submit(ask, shown)
            assert world.arrived.wait(10)
            started = time.monotonic()
        assert time.monotonic() - started < 10
        # The call is in the log by now, at the most it can have cost.
        (call,) = world.calls
        assert (call.status, call.tokens, call.problem) == (
            502,
            MOST,
            "no answer from the provider",
        )
        world.may_answer.set()
        with pytest.raises((OSError, http.client.HTTPException)):
            running.result(10)


def test_an_answer_that_was_cut_off_does_not_look_complete(world: World) -> None:
    world.promised = len(world.answer) + 1
    with world.open() as shown, pytest.raises((OSError, http.client.HTTPException)):
        ask(shown)
    assert [(call.status, call.problem) for call in world.calls] == [(200, "cut off")]


def test_the_end_of_a_trial_does_not_wait_for_a_connection(world: World, tmp_path: Path) -> None:
    connecting, may_connect = threading.Event(), threading.Event()
    calls: list[Call] = []

    class Slow(http.client.HTTPConnection):
        def connect(self) -> None:
            connecting.set()
            may_connect.wait(30)
            super().connect()

    models, limits = frozenset({MODEL}), Limits(9, MOST)
    port = world.provider.server_port
    with ThreadPoolExecutor() as pool:
        with serve(
            FAKE,
            models,
            limits,
            EVAL,
            tmp_path / "slow",
            calls.append,
            connect=lambda: Slow("127.0.0.1", port, timeout=10),
        ) as shown:
            running = pool.submit(ask, shown)
            assert connecting.wait(10)
            started = time.monotonic()
        assert time.monotonic() - started < 10
        may_connect.set()
        with pytest.raises((OSError, http.client.HTTPException)):
            running.result(10)
    assert [(call.status, call.tokens) for call in calls] == [(502, 0)]
    assert world.received == []


def test_nothing_of_a_refused_body_is_left_while_the_client_is_told(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    class Body(dict[str, object]):
        pass

    bodies: list[weakref.ref[Body]] = []
    left: list[object] = []

    def read(raw: bytes) -> Body:
        body = Body(read_body(raw))
        bodies.append(weakref.ref(body))
        return body

    def refuse(handler: login_proxy._Quiet, why: RefusedError) -> None:
        left.extend(body() for body in bodies)
        left.append(why.__context__ or why.__traceback__)
        left.append(handler.gate._held_bytes)
        told(handler, why)

    told = login_proxy._Quiet.refuse
    monkeypatch.setattr(login_proxy, "read_body", read)
    monkeypatch.setattr(login_proxy._Quiet, "refuse", refuse)
    with world.open() as shown:
        assert ask(shown, _with(model="another"))[0] == 403
        assert ask(shown, b"no JSON")[0] == 403
    assert left == [None, None, 0] * 2


def test_nothing_of_a_call_is_left_when_there_is_no_connection(
    world: World, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    spendings: list[weakref.ref[Spending]] = []

    def spending(cost: Cost) -> Spending:
        made = Spending(cost)
        spendings.append(weakref.ref(made))
        return made

    class Broken(http.client.HTTPConnection):
        def connect(self) -> None:
            raise ConnectionRefusedError

    monkeypatch.setattr(login_proxy, "Spending", spending)
    calls: list[Call] = []
    models, limits = frozenset({MODEL}), Limits(9, MOST)
    place = tmp_path / "broken"
    # What only the collector would find counts as left.
    gc.disable()
    try:
        with serve(
            FAKE, models, limits, EVAL, place, calls.append, connect=lambda: Broken("x.test")
        ) as shown:
            assert [ask(shown)[0] for _ in range(3)] == [502] * 3
        assert [made() for made in spendings] == [None] * 3
    finally:
        gc.enable()


def test_a_bug_does_not_fill_the_hosts_log(
    world: World, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str]
) -> None:
    def read(raw: bytes) -> None:
        raise TypeError(raw)

    monkeypatch.setattr(login_proxy, "read_body", read)
    with world.open() as shown, pytest.raises((OSError, http.client.HTTPException)):
        ask(shown)
    assert [(call.status, call.problem) for call in world.calls] == [(500, "a bug: TypeError")]
    assert "Traceback" not in capfd.readouterr().err


def test_more_clients_than_allowed_are_turned_away(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(login_proxy, "MAX_CONNECTIONS", 2)
    with world.open() as shown:
        held = [_secure(shown) for _ in range(2)]
        with pytest.raises(ConnectionError):
            _secure(shown)
        for connection in held:
            connection.close()


def test_large_requests_do_not_add_up(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(gates, "_MAX_HELD_BYTES", 100)
    calls: list[Call] = []
    gate = Gate(Limits(9, 9), calls.append)
    with gate.room_for(60), pytest.raises(RefusedError), gate.room_for(60):
        pass
    with gate.room_for(60):
        pass


def test_a_trial_cannot_fill_the_log(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(gates, "_MAX_LOGGED_REFUSALS", 2)
    calls: list[Call] = []
    gate = Gate(Limits(9, 9), calls.append)
    for _ in range(5):
        gate.refused(Call(0, "GET /", 403, 0, "no"))
    assert len(calls) == 2


def test_nothing_is_left_of_a_trial(world: World) -> None:
    with world.open() as shown:
        assert (world.place.stat().st_mode & 0o777) == 0o700
        connection = _secure(shown)
    assert not world.place.exists()
    # Also not through a connection that was open already.
    with pytest.raises((OSError, http.client.HTTPException)):
        connection.request("POST", "/v1/messages", json.dumps(ASK))
        connection.getresponse()
    assert world.received == []


def test_one_trial_does_not_trust_another(world: World, tmp_path: Path) -> None:
    other = World(tmp_path / "other")
    with world.open() as shown, other.open() as theirs:
        (shown / "ca.pem").write_bytes((theirs / "ca.pem").read_bytes())
        with pytest.raises(ssl.SSLCertVerificationError):
            _secure(shown)
    other.provider.shutdown()
    other.provider.server_close()


@pytest.mark.parametrize("end", [b"\xff", b" more"])
def test_a_login_file_that_is_refused_is_not_printed(tmp_path: Path, end: bytes) -> None:
    path = tmp_path / "login"
    path.write_bytes(b"placeholder-of-a-login" + end)
    path.chmod(0o600)
    with pytest.raises(ValueError, match="one token") as caught:
        login_proxy.login_from(path)
    frames = [frame for frame, _ in traceback.walk_tb(caught.value.__traceback__)]
    known = [f.f_locals for f in frames if f.f_code.co_name == "login_from"]
    assert known != []
    assert "placeholder" not in repr(known) + repr(caught.value)


def test_a_login_others_can_read_is_not_used(tmp_path: Path) -> None:
    path = tmp_path / "login"
    path.write_text(f"{EVAL}\n")
    path.chmod(0o600)
    assert login_from(path) == EVAL
    link = tmp_path / "link"
    link.symlink_to(path)
    with pytest.raises(OSError, match="link"):
        login_from(link)
    path.chmod(0o640)
    with pytest.raises(PermissionError):
        login_from(path)
    path.chmod(0o600)
    path.write_text("two\r\nlines")
    with pytest.raises(ValueError, match="one token"):
        login_from(path)


def test_the_proxy_does_not_keep_the_login(world: World) -> None:
    trial = world.open()
    with trial as shown:
        assert ask(shown)[0] == 200
        known = trial.gen.gi_frame.f_locals  # type: ignore[attr-defined]
        assert "access" in known
        assert EVAL not in repr(known)


@pytest.mark.parametrize(("model", "status"), [(MODEL, 200), ("another", 403)])
def test_an_open_connection_does_not_keep_the_login(
    world: World, monkeypatch: pytest.MonkeyPatch, model: str, status: int
) -> None:
    seen: list[tuple[bool, str]] = []
    post = login_proxy._Inside.do_POST

    def do_post(handler: login_proxy._Inside) -> None:
        had_it = EVAL in str(handler.headers)
        post(handler)
        seen.append((had_it, str(handler.headers)))

    monkeypatch.setattr(login_proxy._Inside, "do_POST", do_post)
    with world.open() as shown:
        connection = _secure(shown)
        for _ in range(2 if status == 200 else 1):
            login = {"Authorization": f"Bearer {EVAL}"}
            connection.request("POST", "/v1/messages", json.dumps(_with(model=model)), login)
            response = connection.getresponse()
            assert (response.status, response.read() != b"") == (status, True)
        connection.close()
    assert [had_it for had_it, _ in seen] == [True] * len(seen) != []
    assert all(left.strip() == "" for _, left in seen)


def test_claude_is_called_at_its_real_address() -> None:
    assert CLAUDE.host == "api.anthropic.com"


def test_a_name_twice_is_refused_at_any_depth() -> None:
    with pytest.raises(RefusedError):
        read_body(b'{"a": [{"b": 1, "b": 2}]}')


def test_a_program_that_only_knows_ports_gets_through(world: World) -> None:
    with socket.create_server(("127.0.0.1", 0)) as free:
        port = free.getsockname()[1]
    program = f"""
import json, os, ssl, urllib.request
context = ssl.create_default_context(cafile="ca.pem")
opener = urllib.request.build_opener(
    urllib.request.ProxyHandler({{"https": "http://127.0.0.1:{port}"}}),
    urllib.request.HTTPSHandler(context=context),
)
request = urllib.request.Request("https://provider.test/v1/messages", {json.dumps(ASK).encode()!r})
request.add_header("Authorization", "Bearer {EVAL}")
print(opener.open(request, timeout=20).read().decode())
raise SystemExit(7)
"""
    with world.open() as shown:
        command = [sys.executable, str(Path(forward.__file__)), "model.sock", str(port)]
        started = time.monotonic()
        ran = subprocess.run(
            [*command, sys.executable, "-c", program],
            cwd=shown,
            # Without NO_PROXY and its relatives.
            env={"PATH": os.environ["PATH"]},
            input="LOGIN=placeholder\n",
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )
    assert (ran.returncode, "message_stop" in ran.stdout) == (7, True), ran.stderr
    assert time.monotonic() - started < 30
    assert world.received[0][1]["authorization"] == f"Bearer {EVAL}"


class Clients:
    """Stands in for the listening socket of the forwarder."""

    def __init__(self, *found: socket.socket | OSError) -> None:
        self.found = list(found)

    def accept(self) -> tuple[socket.socket, None]:
        if not self.found:
            raise KeyboardInterrupt
        client = self.found.pop(0)
        if isinstance(client, OSError):
            raise client
        return client, None


def _forward(clients: Clients, path: str) -> None:
    with pytest.raises(KeyboardInterrupt):
        forward._accept(clients, path)  # type: ignore[arg-type]


def test_the_forwarder_turns_away_more_clients_than_the_proxy_takes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert forward.MAX_CONNECTIONS == login_proxy.MAX_CONNECTIONS
    monkeypatch.setattr(forward, "MAX_CONNECTIONS", 2)
    may_end = threading.Event()
    monkeypatch.setattr(forward, "_join", lambda *_: may_end.wait(10))
    pairs = [socket.socketpair() for _ in range(3)]
    before = threading.active_count()
    _forward(Clients(*(theirs for _, theirs in pairs)), "x")
    try:
        assert threading.active_count() - before == 2
        ours = pairs[2][0]
        ours.settimeout(5)
        assert ours.recv(1) == b""
    finally:
        may_end.set()
        for ours, _ in pairs:
            ours.close()


def test_the_forwarder_goes_on_when_there_are_no_threads_left(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The agent can use up its own container. It gets its place back afterwards."""
    monkeypatch.setattr(forward, "MAX_CONNECTIONS", 1)
    served = threading.Event()
    monkeypatch.setattr(forward, "_join", lambda *_: served.set())
    start, failures = threading.Thread.start, [1, 1]

    def broken(thread: threading.Thread) -> None:
        if failures:
            failures.pop()
            raise RuntimeError("can't start new thread")
        start(thread)

    monkeypatch.setattr(threading.Thread, "start", broken)
    pairs = [socket.socketpair() for _ in range(3)]
    first, second, third = (theirs for _, theirs in pairs)
    _forward(Clients(first, OSError(24, "too many open files"), second, third), "x")
    assert served.wait(5)
    for ours, _ in pairs:
        ours.close()
