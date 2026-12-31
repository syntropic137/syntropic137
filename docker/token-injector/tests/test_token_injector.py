"""Unit and security tests for docker/token-injector/token_injector.py (ISS-1080, ADR-080)."""

from __future__ import annotations

import http.client
import importlib.util
import json
import socket
import sys
import threading
import time
from pathlib import Path
from typing import TYPE_CHECKING

import pytest

if TYPE_CHECKING:
    from collections.abc import Iterator
    from types import ModuleType

pytestmark = pytest.mark.unit

API_KEY = "sk-test-not-a-real-key"
TOOL_SECRET = "build-tool-secret-token-value"
CUSTOM_SECRET = "custom-header-secret-value"

FORWARDED_METHODS = ("GET", "POST", "HEAD", "OPTIONS", "PUT", "PATCH", "DELETE")


@pytest.fixture(scope="module")
def injector(monkeypatch_session: pytest.MonkeyPatch) -> ModuleType:
    """Import token_injector.py by path with a credential in the environment."""
    monkeypatch_session.setenv("ANTHROPIC_API_KEY", API_KEY)
    docker_dir = str(Path(__file__).resolve().parents[2])
    if docker_dir not in sys.path:
        sys.path.insert(0, docker_dir)
    path = Path(__file__).resolve().parents[1] / "token_injector.py"
    spec = importlib.util.spec_from_file_location("token_injector_under_test", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


@pytest.fixture(scope="module")
def monkeypatch_session() -> Iterator[pytest.MonkeyPatch]:
    mp = pytest.MonkeyPatch()
    yield mp
    mp.undo()


@pytest.fixture(scope="module")
def tools_env(tmp_path_factory: pytest.TempPathFactory, injector: ModuleType) -> tuple[object, str]:
    """Create a tools.json + secrets dir with healthy, custom-header, none, and broken tools."""
    tmp_path = tmp_path_factory.mktemp("token-injector-tools")
    tools_dir = tmp_path / "tools-config"
    secrets_dir = tmp_path / "tools-secrets"
    tools_dir.mkdir()
    secrets_dir.mkdir(mode=0o700)

    (secrets_dir / "build-service").write_text(f"{TOOL_SECRET}\n", encoding="utf-8")
    (secrets_dir / "build-service").chmod(0o600)

    (secrets_dir / "docs-search").write_text(f"{CUSTOM_SECRET}\n", encoding="utf-8")
    (secrets_dir / "docs-search").chmod(0o600)

    # Broken secret (symlink) for broken-tool -> must fail closed ONLY for broken-tool.
    target = tmp_path / "outside-secret"
    target.write_text("should-never-load", encoding="utf-8")
    (secrets_dir / "broken-sym").symlink_to(target)

    # Non-ASCII secret for non-ascii-tool -> must fail closed at startup, never 500 on send_header.
    (secrets_dir / "non-ascii-secret").write_text("tokën-秘密\n", encoding="utf-8")
    (secrets_dir / "non-ascii-secret").chmod(0o600)

    tools_json = tools_dir / "tools.json"
    tools_json.write_text(
        json.dumps(
            {
                "version": 1,
                "tools": [
                    {
                        "name": "build-service",
                        "upstream": {"class": "tailscale_http", "url": "http://100.64.0.10:7878"},
                        "allowed_paths": ["/v1/jobs", "/v1/health"],
                        "allowed_methods": ["GET", "POST"],
                        "timeout_seconds": 60,
                        "auth": {"type": "bearer", "secret_file": "build-service"},
                    },
                    {
                        "name": "docs-search",
                        "upstream": {"class": "public_https", "url": "https://api.example.com"},
                        "allowed_paths": ["/v1/search"],
                        "allowed_methods": ["POST"],
                        "timeout_seconds": 15,
                        "auth": {
                            "type": "header",
                            "header_name": "x-docs-token",
                            "scheme": "Token",
                            "secret_file": "docs-search",
                        },
                    },
                    {
                        "name": "broker-tool",
                        "upstream": {"class": "public_https", "url": "https://b.example.com"},
                        "allowed_paths": ["/v1"],
                        "allowed_methods": ["GET"],
                        "timeout_seconds": 10,
                        "auth": {"type": "bearer", "secret_file": "build-service"},
                        "access": "broker",
                    },
                    {
                        "name": "open-broker-tool",
                        "upstream": {"class": "public_https", "url": "https://o.example.com"},
                        "allowed_paths": ["/v1"],
                        "allowed_methods": ["GET"],
                        "timeout_seconds": 10,
                        "auth": {"type": "none"},
                        "access": "broker",
                    },
                    {
                        "name": "open-tool",
                        "upstream": {"class": "public_https", "url": "https://open.example.com"},
                        "allowed_paths": ["/v1/ping"],
                        "allowed_methods": ["GET"],
                        "timeout_seconds": 10,
                        "auth": {"type": "none"},
                    },
                    {
                        "name": "broken-tool",
                        "upstream": {"class": "tailscale_http", "url": "http://100.64.0.11:7878"},
                        "allowed_paths": ["/v1/health"],
                        "allowed_methods": ["GET"],
                        "timeout_seconds": 10,
                        "auth": {"type": "bearer", "secret_file": "broken-sym"},
                    },
                    {
                        "name": "non-ascii-tool",
                        "upstream": {"class": "tailscale_http", "url": "http://100.64.0.12:7878"},
                        "allowed_paths": ["/v1/health"],
                        "allowed_methods": ["GET"],
                        "timeout_seconds": 10,
                        "auth": {"type": "bearer", "secret_file": "non-ascii-secret"},
                    },
                ],
            }
        ),
        encoding="utf-8",
    )

    state = injector.build_injector_state(
        tools_path=tools_json,
        secrets_dir=secrets_dir,
        env={"ANTHROPIC_API_KEY": API_KEY},
    )
    return state, state.tools_generation_sha256


@pytest.fixture(scope="module")
def server(
    injector: ModuleType, tools_env: tuple[object, str]
) -> Iterator[tuple[tuple[str, int], str]]:
    state, generation = tools_env
    httpd = injector.BoundedThreadingHTTPServer(
        ("127.0.0.1", 0),
        injector.TokenInjectorHandler,
        max_workers=8,
        max_queued=8,
        state=state,
    )
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    try:
        yield (httpd.server_address[0], httpd.server_address[1]), generation
    finally:
        httpd.shutdown()
        httpd.server_close()
        thread.join(timeout=5)


def _check(
    addr: tuple[str, int],
    method: str,
    host: str,
    path: str = "/api/hello",
    extra_headers: dict[str, str] | None = None,
) -> http.client.HTTPResponse:
    """Send one ext_authz check request with explicit Host header."""
    conn = http.client.HTTPConnection(*addr, timeout=5)
    headers = {"Host": host}
    if extra_headers:
        headers.update(extra_headers)
    conn.request(method, path, headers=headers)
    return conn.getresponse()


# ---------------------------------------------------------------------------
# Static routes & method-agnostic regression (#1080)
# ---------------------------------------------------------------------------


@pytest.mark.regression
@pytest.mark.parametrize("method", FORWARDED_METHODS)
def test_every_method_gets_the_credential(server: tuple[tuple[str, int], str], method: str) -> None:
    addr, _ = server
    response = _check(addr, method, "envoy-proxy:8081")
    assert response.status == 200
    assert response.getheader("x-api-key") == API_KEY


def test_unknown_method_is_answered(server: tuple[tuple[str, int], str]) -> None:
    addr, _ = server
    response = _check(addr, "PROPFIND", "envoy-proxy:8081")
    assert response.status == 200
    assert response.getheader("x-api-key") == API_KEY


@pytest.mark.parametrize("method", FORWARDED_METHODS)
def test_disallowed_host_is_denied_for_every_method(
    server: tuple[tuple[str, int], str], method: str
) -> None:
    addr, _ = server
    response = _check(addr, method, "evil.example.com")
    assert response.status == 403
    assert response.getheader("x-api-key") is None


def test_head_denial_sends_no_body(server: tuple[tuple[str, int], str]) -> None:
    addr, _ = server
    host, port = addr
    with socket.create_connection((host, port), timeout=5) as sock:
        sock.sendall(b"HEAD /api/hello HTTP/1.0\r\nHost: evil.example.com\r\n\r\n")
        raw = b""
        while chunk := sock.recv(4096):
            raw += chunk

    head, separator, body = raw.partition(b"\r\n\r\n")
    assert separator, f"malformed response: {raw!r}"
    assert head.startswith(b"HTTP/1.0 403"), head
    assert b"Content-Length: " in head
    assert body == b"", f"HEAD response carried {len(body)} bytes of body: {body!r}"


# ---------------------------------------------------------------------------
# G1: Host-only authorization (X-Forwarded-Host never trusted)
# ---------------------------------------------------------------------------


def test_x_forwarded_host_cannot_spoof_anthropic_from_disallowed_host(
    server: tuple[tuple[str, int], str],
) -> None:
    addr, _ = server
    response = _check(
        addr,
        "GET",
        "evil.example.com",
        extra_headers={"X-Forwarded-Host": "envoy-proxy:8081"},
    )
    assert response.status == 403
    assert response.getheader("x-api-key") is None


def test_x_forwarded_host_cannot_spoof_across_tool_and_anthropic(
    server: tuple[tuple[str, int], str],
) -> None:
    addr, generation = server

    # Tool route with spoofed X-Forwarded-Host: api.anthropic.com -> only tool secret, never API_KEY.
    resp1 = _check(
        addr,
        "GET",
        "build-service.tool.syn",
        path="/v1/health",
        extra_headers={
            "x-syn-tools-generation": generation,
            "X-Forwarded-Host": "api.anthropic.com",
        },
    )
    assert resp1.status == 200
    assert resp1.getheader("authorization") == f"Bearer {TOOL_SECRET}"
    assert resp1.getheader("x-api-key") is None

    # Anthropic route with spoofed X-Forwarded-Host: build-service.tool.syn -> only API_KEY.
    resp2 = _check(
        addr,
        "POST",
        "api.anthropic.com",
        path="/v1/messages",
        extra_headers={
            "x-syn-tools-generation": generation,
            "X-Forwarded-Host": "build-service.tool.syn",
        },
    )
    assert resp2.status == 200
    assert resp2.getheader("x-api-key") == API_KEY
    assert resp2.getheader("authorization") is None


@pytest.mark.parametrize(
    "raw_request",
    [
        b"GET /v1/health HTTP/1.0\r\n\r\n",  # missing Host
        b"GET /v1/health HTTP/1.0\r\nHost: api.anthropic.com\r\nHost: evil.example.com\r\n\r\n",
        b"GET /v1/health HTTP/1.0\r\nHost: envoy-proxy:443\r\n\r\n",  # wrong port
        b"GET /v1/health HTTP/1.0\r\nHost: api.anthropic.com:8081\r\n\r\n",  # wrong port
        b"GET /v1/health HTTP/1.0\r\nHost: build-service.tool.syn:443\r\n\r\n",  # wrong port
        b"GET /v1/health HTTP/1.0\r\nHost: api.anthropic.com evil\r\n\r\n",  # whitespace
    ],
)
def test_malformed_duplicate_or_wrong_port_host_is_denied(
    server: tuple[tuple[str, int], str], raw_request: bytes
) -> None:
    addr, _ = server
    with socket.create_connection(addr, timeout=5) as sock:
        sock.sendall(raw_request)
        raw = b""
        while chunk := sock.recv(4096):
            raw += chunk
    assert raw.startswith(b"HTTP/1.0 403"), raw
    assert API_KEY.encode() not in raw
    assert TOOL_SECRET.encode() not in raw


# ---------------------------------------------------------------------------
# External Tool Connectors: generation, method, path, secrets
# ---------------------------------------------------------------------------


def test_external_tool_authorization_happy_paths(server: tuple[tuple[str, int], str]) -> None:
    addr, generation = server

    # Bearer tool with default & explicit :80 port
    for host in ("build-service.tool.syn", "build-service.tool.syn:80"):
        resp = _check(
            addr,
            "POST",
            host,
            path="/v1/jobs/123?wait=true",
            extra_headers={"x-syn-tools-generation": generation},
        )
        assert resp.status == 200
        assert resp.getheader("authorization") == f"Bearer {TOOL_SECRET}"

    # Custom header + scheme tool
    resp_custom = _check(
        addr,
        "POST",
        "docs-search.tool.syn",
        path="/v1/search",
        extra_headers={"x-syn-tools-generation": generation},
    )
    assert resp_custom.status == 200
    assert resp_custom.getheader("x-docs-token") == f"Token {CUSTOM_SECRET}"

    # Unauthenticated ("none") tool
    resp_none = _check(
        addr,
        "GET",
        "open-tool.tool.syn",
        path="/v1/ping",
        extra_headers={"x-syn-tools-generation": generation},
    )
    assert resp_none.status == 200
    assert resp_none.getheader("authorization") is None
    assert resp_none.getheader("x-api-key") is None


def test_external_tool_generation_mismatch_fails_closed(
    server: tuple[tuple[str, int], str],
) -> None:
    addr, _ = server
    # Missing generation header
    resp_missing = _check(addr, "GET", "build-service.tool.syn", path="/v1/health")
    assert resp_missing.status == 403
    assert resp_missing.getheader("authorization") is None

    # Wrong generation digest
    resp_wrong = _check(
        addr,
        "GET",
        "build-service.tool.syn",
        path="/v1/health",
        extra_headers={"x-syn-tools-generation": "0" * 64},
    )
    assert resp_wrong.status == 403
    assert resp_wrong.getheader("authorization") is None


def test_external_tool_method_path_and_broken_secret_fail_closed(
    server: tuple[tuple[str, int], str],
) -> None:
    addr, generation = server

    # Disallowed method
    resp_method = _check(
        addr,
        "DELETE",
        "build-service.tool.syn",
        path="/v1/jobs",
        extra_headers={"x-syn-tools-generation": generation},
    )
    assert resp_method.status == 403
    assert resp_method.getheader("authorization") is None

    # Disallowed / traversal / sibling-prefix paths
    for bad_path in (
        "/admin",
        "/v1/jobs2",
        "/v1/jobs/../admin",
        "/v1/jobs/%2e%2e/admin",
        "/v1%2fjobs",
    ):
        resp = _check(
            addr,
            "GET",
            "build-service.tool.syn",
            path=bad_path,
            extra_headers={"x-syn-tools-generation": generation},
        )
        assert resp.status == 403, f"expected 403 for {bad_path}"
        assert resp.getheader("authorization") is None

    # Broken secrets (symlink, non-ASCII) fail closed ONLY for those tools
    for broken_host in ("broken-tool.tool.syn", "non-ascii-tool.tool.syn"):
        resp_broken = _check(
            addr,
            "GET",
            broken_host,
            path="/v1/health",
            extra_headers={"x-syn-tools-generation": generation},
        )
        assert resp_broken.status == 403
        assert resp_broken.getheader("authorization") is None


@pytest.mark.parametrize("tool", ["broker-tool", "open-broker-tool"])
@pytest.mark.parametrize(
    "said",
    [[], ["workspace"], [""], ["Broker"], ["workspace", "broker"], ["broker", "broker"]],
)
def test_a_brokers_tool_is_denied_on_any_other_listener(
    server: tuple[tuple[str, int], str], tool: str, said: list[str]
) -> None:
    """One wrong route in Envoy is not enough to get its credential (ADR-080 D9)."""
    addr, generation = server
    conn = http.client.HTTPConnection(*addr, timeout=5)
    conn.putrequest("GET", "/v1", skip_host=True)
    conn.putheader("Host", f"{tool}.tool.syn")
    conn.putheader("x-syn-tools-generation", generation)
    # So this cannot be the reason.
    conn.putheader("x-syn-tools-delivery", "none" if "open" in tool else "proxy-injected")
    for value in said:
        conn.putheader("x-syn-tools-listener", value)
    conn.endheaders()
    resp = conn.getresponse()
    assert (resp.status, resp.getheader("authorization")) == (403, None)


@pytest.mark.parametrize("tool", ["broker-tool", "open-broker-tool"])
@pytest.mark.parametrize(
    "said",
    [
        [],
        [""],
        ["None"],
        ["none"],
        ["proxy-injected"],
        ["none", "none"],
        ["proxy-injected", "proxy-injected"],
        ["none", "proxy-injected"],
    ],
)
def test_contract_and_connector_agree_on_the_credential(
    server: tuple[tuple[str, int], str], tool: str, said: list[str]
) -> None:
    addr, generation = server
    conn = http.client.HTTPConnection(*addr, timeout=5)
    conn.putrequest("GET", "/v1", skip_host=True)
    conn.putheader("Host", f"{tool}.tool.syn")
    conn.putheader("x-syn-tools-generation", generation)
    conn.putheader("x-syn-tools-listener", "broker")
    for value in said:
        conn.putheader("x-syn-tools-delivery", value)
    conn.endheaders()
    fits = said == (["none"] if "open" in tool else ["proxy-injected"])
    assert conn.getresponse().status == (200 if fits else 403)


def test_a_brokers_tool_gets_its_credential_on_its_listener(
    server: tuple[tuple[str, int], str],
) -> None:
    addr, generation = server
    ours = {"x-syn-tools-generation": generation, "x-syn-tools-listener": "broker"}
    ours["x-syn-tools-delivery"] = "proxy-injected"
    resp = _check(addr, "GET", "broker-tool.tool.syn", path="/v1/a%20b?q=c%2Fd", extra_headers=ours)
    assert (resp.status, resp.getheader("authorization")) == (200, f"Bearer {TOOL_SECRET}")
    bare = ours | {"x-syn-tools-delivery": "none"}
    resp = _check(addr, "GET", "open-broker-tool.tool.syn", path="/v1", extra_headers=bare)
    assert (resp.status, resp.getheader("authorization")) == (200, None)
    # The other rules hold there too.
    for method, path in (("POST", "/v1"), ("GET", "/v2")):
        resp = _check(addr, method, "broker-tool.tool.syn", path=path, extra_headers=ours)
        assert resp.status == 403


@pytest.mark.parametrize("listener", ["workspace", "broker"])
def test_a_workspaces_tool_does_not_depend_on_the_listener(
    server: tuple[tuple[str, int], str], listener: str
) -> None:
    addr, generation = server
    said = {"x-syn-tools-generation": generation, "x-syn-tools-listener": listener}
    # And nobody asks what it says about the credential.
    said["x-syn-tools-delivery"] = "none"
    resp = _check(addr, "GET", "build-service.tool.syn", path="/v1/health", extra_headers=said)
    assert resp.status == 200


# ---------------------------------------------------------------------------
# Bounded concurrency & absolute request-header wall-clock deadline
# ---------------------------------------------------------------------------


def test_bounded_concurrency_rejects_excess_connections_with_503(
    injector: ModuleType, tools_env: tuple[object, str]
) -> None:
    state, _ = tools_env

    class _ShortDeadlineHandler(injector.TokenInjectorHandler):
        header_deadline_seconds = 2.0

    httpd = injector.BoundedThreadingHTTPServer(
        ("127.0.0.1", 0),
        _ShortDeadlineHandler,
        max_workers=2,
        max_queued=0,
        state=state,
    )
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    addr = (httpd.server_address[0], httpd.server_address[1])
    held_sockets: list[socket.socket] = []
    try:
        # Hold both worker slots open with incomplete requests.
        for _ in range(2):
            s = socket.create_connection(addr, timeout=2)
            s.sendall(b"GET /api/hello HTTP/1.0\r\n")
            held_sockets.append(s)
        time.sleep(0.1)

        # Third concurrent connection exceeds max_workers + max_queued -> immediate 503.
        with socket.create_connection(addr, timeout=2) as overflow:
            overflow.sendall(b"GET /api/hello HTTP/1.0\r\nHost: envoy-proxy:8081\r\n\r\n")
            raw = overflow.recv(4096)
        assert raw.startswith(b"HTTP/1.0 503"), raw
    finally:
        for s in held_sockets:
            s.close()
        httpd.shutdown()
        httpd.server_close()
        thread.join(timeout=5)


def test_absolute_header_deadline_terminates_slowloris_trickle(
    injector: ModuleType, tools_env: tuple[object, str]
) -> None:
    state, _ = tools_env

    class _FastDeadlineHandler(injector.TokenInjectorHandler):
        timeout = 2.0
        header_deadline_seconds = 0.35

    httpd = injector.BoundedThreadingHTTPServer(
        ("127.0.0.1", 0),
        _FastDeadlineHandler,
        max_workers=4,
        max_queued=0,
        state=state,
    )
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    addr = (httpd.server_address[0], httpd.server_address[1])
    try:
        start = time.monotonic()
        with socket.create_connection(addr, timeout=2) as sock:
            sock.settimeout(1.0)
            sock.sendall(b"GET /api/hello HTTP/1.0\r\n")
            # Trickle header bytes faster than per-read timeout (2.0s) but past
            # the absolute wall-clock deadline (0.35s).
            closed = False
            for i in range(15):
                time.sleep(0.08)
                try:
                    sock.sendall(f"X-Slow-{i}: a\r\n".encode())
                except OSError:
                    closed = True
                    break
                # Check if server already closed connection.
                sock.settimeout(0.01)
                try:
                    data = sock.recv(16)
                    if data == b"":
                        closed = True
                        break
                except TimeoutError:
                    pass
                except OSError:
                    closed = True
                    break
                sock.settimeout(1.0)
        elapsed = time.monotonic() - start
        assert closed, "slowloris connection was not closed by absolute header deadline"
        assert elapsed < 1.5, f"deadline took too long: {elapsed:.2f}s"
    finally:
        httpd.shutdown()
        httpd.server_close()
        thread.join(timeout=5)


def test_accept_time_deadline_includes_queue_residence(
    injector: ModuleType, tools_env: tuple[object, str]
) -> None:
    """Queued connections expire against their accept timestamp, not worker start (ADR-080 D5)."""
    state, _ = tools_env

    class _ShortQueueDeadlineHandler(injector.TokenInjectorHandler):
        timeout = 2.0
        header_deadline_seconds = 0.35

    httpd = injector.BoundedThreadingHTTPServer(
        ("127.0.0.1", 0),
        _ShortQueueDeadlineHandler,
        max_workers=1,
        max_queued=1,
        state=state,
    )
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    addr = (httpd.server_address[0], httpd.server_address[1])
    try:
        # Hold the single worker until its 0.35s deadline expires.
        blocker = socket.create_connection(addr, timeout=2)
        blocker.sendall(b"GET /api/hello HTTP/1.0\r\n")
        time.sleep(0.05)

        # Queue a second connection while worker 1 is occupied, keeping its
        # headers INCOMPLETE so the only way it closes before 0.55s is via the
        # accept-time deadline (a bug that reset the deadline at worker start
        # would keep it open until ~0.70s).
        start_queued = time.monotonic()
        queued = socket.create_connection(addr, timeout=2)
        try:
            queued.settimeout(1.0)
            queued.sendall(b"GET /api/hello HTTP/1.0\r\n")
            try:
                data = queued.recv(4096)
            except OSError:
                data = b""
        finally:
            queued.close()
            blocker.close()
        elapsed = time.monotonic() - start_queued
        assert data == b"", f"expected server to close expired queued socket, got {data!r}"
        assert elapsed < 0.55, f"queued connection exceeded accept-time deadline: {elapsed:.2f}s"
    finally:
        httpd.shutdown()
        httpd.server_close()
        thread.join(timeout=5)
