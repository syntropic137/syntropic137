"""A real client, forwarder, TLS and proxy, and a fake provider."""

from __future__ import annotations

import http.client
import json
import socket
import ssl
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import TYPE_CHECKING

import pytest

from syn_recipe.evals.login_proxy import Call, Limits, login_from, serve
from syn_recipe.evals.model_calls import CLAUDE, RefusedError, Spending, read_body
from syn_recipe.runtime import forward

if TYPE_CHECKING:
    from collections.abc import Iterator
    from contextlib import AbstractContextManager

    from syn_recipe.runtime.hook_dispatch import JsonObject

pytestmark = pytest.mark.unit

MODEL = "claude-opus-5-6"
REAL = "the-real-login"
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
        self.limits = Limits(requests=100, tokens=100_000)
        world = self

        class Fake(BaseHTTPRequestHandler):
            def do_POST(self) -> None:
                raw = self.rfile.read(int(self.headers["Content-Length"]))
                headers = {k.lower(): v for k, v in self.headers.items()}
                world.received.append((self.path, headers, raw))
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Set-Cookie", "session=secret")
                self.end_headers()
                self.wfile.write(world.answer)

            def log_message(self, format: str, *args: object) -> None:
                pass

        self.provider = ThreadingHTTPServer(("127.0.0.1", 0), Fake)
        threading.Thread(target=self.provider.serve_forever, daemon=True).start()

    def open(self) -> AbstractContextManager[Path]:
        return serve(
            CLAUDE,
            frozenset({MODEL}),
            self.limits,
            lambda: REAL,
            self.place,
            self.calls.append,
            connect=lambda: http.client.HTTPConnection(
                "127.0.0.1", self.provider.server_port, timeout=10
            ),
        )


@pytest.fixture
def world(tmp_path: Path) -> Iterator[World]:
    made = World(tmp_path / "trial")
    yield made
    made.provider.shutdown()
    made.provider.server_close()


def _raw(shown: Path, connect_to: str = "api.anthropic.com:443") -> socket.socket:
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
        said += client.recv(1)
    assert b" 200 " in said.split(b"\r\n")[0]
    context = ssl.create_default_context(cafile=str(shown / "ca.pem"))
    connection = http.client.HTTPConnection("api.anthropic.com")
    connection.sock = context.wrap_socket(client, server_hostname="api.anthropic.com")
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
    sent = {"Authorization": "Bearer placeholder"}
    sent |= {name.replace("_", "-"): value for name, value in headers.items()}
    connection.request(method, path, raw, sent)
    response = connection.getresponse()
    assert response.getheader("Set-Cookie") is None
    return response.status, response.read()


def test_the_provider_gets_the_real_login_and_the_client_never_does(world: World) -> None:
    with world.open() as shown:
        status, said = ask(shown, Cookie="a=b", X_Api_Key="placeholder", Anthropic_Beta="oauth")
        in_the_container = b"".join(p.read_bytes() for p in shown.iterdir() if p.is_file())
    ((path, headers, raw),) = world.received
    assert (status, said, path, json.loads(raw)) == (
        200,
        STREAM + STOP,
        "/v1/messages?beta=true",
        ASK,
    )
    assert headers["authorization"] == f"Bearer {REAL}"
    assert headers["anthropic-beta"] == "oauth"
    assert not {"cookie", "x-api-key"} & set(headers)
    assert "placeholder" not in str(headers)
    assert REAL.encode() not in said + in_the_container
    assert b"PRIVATE KEY" not in in_the_container
    (call,) = world.calls
    assert (call.path, call.status, call.tokens, call.refused) == (path, 200, 22, "")


def _with(**more: object) -> JsonObject:
    return ASK | more  # type: ignore[operator]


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
    assert [call.refused != "" for call in world.calls] == [True]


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
        "https://api.anthropic.com/v1/messages",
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
        "api.anthropic.com:80",
        "api.anthropic.com.x.test:443",
        "169.254.169.254:80",
    ],
)
def test_no_tunnel_leads_elsewhere(world: World, target: str) -> None:
    with world.open() as shown, _raw(shown, target) as client:
        assert b" 403 " in client.recv(4096).split(b"\r\n")[0]
    assert world.received == []


def test_a_trial_cannot_spend_more_than_its_share(world: World) -> None:
    world.limits = Limits(requests=100, tokens=40)
    with world.open() as shown:
        assert [ask(shown)[0] for _ in range(3)] == [200, 200, 403]
    world.limits = Limits(requests=1, tokens=100)
    with world.open() as shown:
        assert [ask(shown)[0] for _ in range(2)] == [200, 403]


def test_an_answer_that_was_cut_off_counts_in_full(world: World) -> None:
    world.answer = STREAM
    with world.open() as shown:
        ask(shown)
    assert world.calls[-1].tokens == 22 + 1000


@pytest.mark.parametrize("size", [1, 7, 10_000])
def test_usage_is_found_wherever_the_answer_is_split(size: int) -> None:
    whole = STREAM + STOP
    spending = Spending(1000)
    for start in range(0, len(whole), size):
        spending.see(whole[start : start + size])
    assert spending.total() == 22


def test_nothing_is_left_of_a_trial(world: World) -> None:
    with world.open() as shown:
        assert (world.place.stat().st_mode & 0o777) == 0o700
        connection = _secure(shown)
    assert not world.place.exists()
    # Also not through a connection that was open already.
    connection.request("POST", "/v1/messages", json.dumps(ASK))
    assert connection.getresponse().status == 403
    assert world.received == []


def test_one_trial_does_not_trust_another(world: World, tmp_path: Path) -> None:
    other = World(tmp_path / "other")
    with world.open() as shown, other.open() as theirs:
        (shown / "ca.pem").write_bytes((theirs / "ca.pem").read_bytes())
        with pytest.raises(ssl.SSLCertVerificationError):
            _secure(shown)
    other.provider.shutdown()
    other.provider.server_close()


def test_a_login_others_can_read_is_not_used(tmp_path: Path) -> None:
    path = tmp_path / "login"
    path.write_text(f"{REAL}\n")
    path.chmod(0o600)
    assert login_from(path)() == REAL
    link = tmp_path / "link"
    link.symlink_to(path)
    with pytest.raises(OSError, match="link"):
        login_from(link)()
    path.chmod(0o640)
    with pytest.raises(PermissionError):
        login_from(path)()
    path.chmod(0o600)
    path.write_text("two\r\nlines")
    with pytest.raises(ValueError, match="one token"):
        login_from(path)()


def test_a_broken_login_says_nothing_about_the_host(world: World, tmp_path: Path) -> None:
    calls: list[Call] = []
    missing = login_from(tmp_path / "private-name")
    models, limits = frozenset({MODEL}), Limits(9, 9)
    with serve(CLAUDE, models, limits, missing, world.place, calls.append) as shown:
        status, said = ask(shown)
    assert (status, b"private-name" in said) == (403, False)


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
request = urllib.request.Request("https://api.anthropic.com/v1/messages", {json.dumps(ASK).encode()!r})
request.add_header("Authorization", "Bearer placeholder")
print(opener.open(request, timeout=20).read().decode())
raise SystemExit(7)
"""
    with world.open() as shown:
        command = [sys.executable, str(Path(forward.__file__)), "model.sock", str(port)]
        started = time.monotonic()
        ran = subprocess.run(
            [*command, sys.executable, "-c", program],
            cwd=shown,
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )
    assert (ran.returncode, "message_stop" in ran.stdout) == (7, True), ran.stderr
    assert time.monotonic() - started < 30
    assert world.received[0][1]["authorization"] == f"Bearer {REAL}"
