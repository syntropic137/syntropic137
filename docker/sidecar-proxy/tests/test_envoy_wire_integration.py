"""Real Envoy v1.35.10 trust-boundary wire integration tests (ADR-080 D7).

Builds the real ``sidecar-proxy`` and ``token-injector`` Docker images from the
shared ``docker/`` context and verifies every D1-D5 security invariant over real
TCP/HTTP/TLS sockets against the pinned ``envoyproxy/envoy:v1.35.10`` binary:

- Clean zero-tool boot from empty ``tools-config/`` + ``tools-secrets/`` dirs
- Agent ``curl --noproxy '' --proxy http://envoy-proxy:8081 http://<tool>.tool.syn/...``
- Client ``Authorization`` / ``X-Api-Key`` / ``Cookie`` stripped pre-injection;
  ``x-syn-tools-generation`` never forwarded upstream
- Bidirectional ``X-Forwarded-Host`` spoofing blocked (G1)
- Staggered-restart generation mismatch fails closed (403) even with forged header
- Local 405 (disallowed method), 404 (disallowed path / sibling prefix), 403 (unknown host)
- Raw-wire smuggling (duplicate Host, CL+TE, conflicting CL) & path normalization
  (``/v1/health/../../admin`` -> 404, ``/v1%2fhealth`` -> 400 REJECT_REQUEST)
- ``max_stream_duration`` terminates slow chunked uploads at ``timeout_seconds``
- ``match_typed_subject_alt_names`` rejects wrong-hostname TLS certificates
- ``SYN_PLATFORM_ACCESS_ENABLED=false`` and ``true`` regression checks (ADR-072)
- Worst-case 32-tool / 1,024-path config validation and RSS check
"""

from __future__ import annotations

import json
import secrets
import socket
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import TYPE_CHECKING

import pytest

if TYPE_CHECKING:
    from collections.abc import Iterator

pytestmark = pytest.mark.integration

_REPO_ROOT = Path(__file__).resolve().parents[3]
_DOCKER_DIR = _REPO_ROOT / "docker"
_SIDECAR_IMAGE = "syn-test/sidecar-proxy:adr080"
_INJECTOR_IMAGE = "syn-test/token-injector:adr080"
_TOOL_SECRET = "real-wire-tool-secret-token"
_ANTHROPIC_SECRET = "sk-test-wire-anthropic-sentinel"

# Echo HTTP server that records requests on both 7878 (tool) and 8000 (syn-platform api).
_MOCK_UPSTREAM_SCRIPT = r"""
import json, threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

REQUEST_LOG = []
LOCK = threading.Lock()

class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):
        pass

    def _record_and_reply(self):
        # Drain request body (handles chunked or content-length).
        te = self.headers.get("transfer-encoding", "").lower()
        body_len = 0
        if "chunked" in te:
            while True:
                line = self.rfile.readline()
                if not line:
                    break
                size = int(line.strip().split(b";", 1)[0], 16)
                if size == 0:
                    self.rfile.readline()
                    break
                chunk = self.rfile.read(size)
                body_len += len(chunk)
                self.rfile.readline()
        else:
            cl = int(self.headers.get("content-length", "0") or "0")
            if cl > 0:
                body_len = len(self.rfile.read(cl))

        if self.path == "/__requests":
            with LOCK:
                payload = json.dumps({"count": len(REQUEST_LOG), "requests": REQUEST_LOG}).encode()
        else:
            headers_map = {}
            for k, v in self.headers.items():
                headers_map.setdefault(k.lower(), []).append(v)
            entry = {
                "port": self.server.server_port,
                "method": self.command,
                "path": self.path,
                "headers": headers_map,
                "body_len": body_len,
            }
            with LOCK:
                REQUEST_LOG.append(entry)
            payload = json.dumps(entry).encode()

        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.send_header("Connection", "close")
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(payload)

    def __getattr__(self, name):
        if name.startswith("do_"):
            return self._record_and_reply
        raise AttributeError(name)

s1 = ThreadingHTTPServer(("0.0.0.0", 7878), Handler)
s2 = ThreadingHTTPServer(("0.0.0.0", 8000), Handler)
threading.Thread(target=s1.serve_forever, daemon=True).start()
s2.serve_forever()
"""

_MOCK_TLS_SERVER_SCRIPT = r"""
import ssl, sys
from http.server import BaseHTTPRequestHandler, HTTPServer

class Handler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        pass
    def do_GET(self):
        body = b'{"tls":"ok"}'
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

certfile, keyfile = sys.argv[1], sys.argv[2]
httpd = HTTPServer(("0.0.0.0", 8443), Handler)
ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
ctx.load_cert_chain(certfile=certfile, keyfile=keyfile)
httpd.socket = ctx.wrap_socket(httpd.socket, server_side=True)
httpd.serve_forever()
"""


def _docker(*args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["docker", *args],
        capture_output=True,
        text=True,
        check=check,
        timeout=120,
    )


def _published_port(container: str, container_port: int) -> int:
    out = _docker("port", container, f"{container_port}/tcp").stdout.strip()
    # Format: 127.0.0.1:54321
    return int(out.splitlines()[0].rsplit(":", 1)[1])


def _wait_ready(container: str, admin_port: int, timeout: float = 20.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            with socket.create_connection(("127.0.0.1", admin_port), timeout=1.0) as sock:
                sock.sendall(b"GET /ready HTTP/1.1\r\nHost: localhost\r\nConnection: close\r\n\r\n")
                resp = sock.recv(4096)
                if b"200 OK" in resp and b"LIVE" in resp:
                    return
        except OSError:
            pass
        state = _docker(
            "inspect", "-f", "{{.State.Running}}", container, check=False
        ).stdout.strip()
        if state == "false":
            logs = _docker("logs", container, check=False)
            pytest.fail(f"Container {container} exited prematurely:\n{logs.stdout}\n{logs.stderr}")
        time.sleep(0.2)
    logs = _docker("logs", container, check=False)
    pytest.fail(f"Container {container} not ready within {timeout}s:\n{logs.stdout}\n{logs.stderr}")


def _raw_http(port: int, payload: bytes, timeout: float = 5.0) -> tuple[int, dict[str, str], bytes]:
    with socket.create_connection(("127.0.0.1", port), timeout=timeout) as sock:
        sock.settimeout(timeout)
        sock.sendall(payload)
        chunks: list[bytes] = []
        while True:
            try:
                chunk = sock.recv(8192)
            except TimeoutError:
                break
            if not chunk:
                break
            chunks.append(chunk)
    raw = b"".join(chunks)
    head, _, body = raw.partition(b"\r\n\r\n")
    lines = head.decode("iso-8859-1").split("\r\n")
    status = int(lines[0].split(" ", 2)[1])
    headers: dict[str, str] = {}
    for line in lines[1:]:
        if ":" in line:
            k, v = line.split(":", 1)
            headers[k.strip().lower()] = v.strip()
    return status, headers, body


@pytest.fixture(scope="module")
def built_images() -> tuple[str, str]:
    """Build sidecar-proxy and token-injector images once from docker/ context."""
    _docker(
        "build",
        "-f",
        str(_DOCKER_DIR / "sidecar-proxy/Dockerfile"),
        "-t",
        _SIDECAR_IMAGE,
        str(_DOCKER_DIR),
    )
    _docker(
        "build",
        "-f",
        str(_DOCKER_DIR / "token-injector/Dockerfile"),
        "-t",
        _INJECTOR_IMAGE,
        str(_DOCKER_DIR),
    )
    return _SIDECAR_IMAGE, _INJECTOR_IMAGE


@pytest.fixture(scope="module")
def wire_stack(built_images: tuple[str, str]) -> Iterator[dict[str, object]]:
    """Run mock upstream + real token-injector + real envoy-proxy on an isolated CGNAT bridge."""
    sidecar_img, injector_img = built_images
    suffix = secrets.token_hex(4)
    net_name = f"syn-adr080-net-{suffix}"
    # Use a deterministic subnet in RFC 6598 100.64.0.0/10 so tailscale_http STATIC works unmodified.
    octet3 = 200 + (int(suffix[:2], 16) % 50)
    subnet = f"100.64.{octet3}.0/24"
    upstream_ip = f"100.64.{octet3}.10"

    upstream_ctr = f"syn-adr080-upstream-{suffix}"
    injector_ctr = f"syn-adr080-injector-{suffix}"
    envoy_ctr = f"syn-adr080-envoy-{suffix}"

    with tempfile.TemporaryDirectory(prefix="syn-adr080-") as tmp:
        tmp_path = Path(tmp)
        tools_dir = tmp_path / "tools-config"
        secrets_dir = tmp_path / "tools-secrets"
        tools_dir.mkdir(mode=0o755)
        secrets_dir.mkdir(mode=0o700)

        (secrets_dir / "build-service").write_text(f"{_TOOL_SECRET}\n", encoding="utf-8")
        (secrets_dir / "build-service").chmod(0o600)

        tools_payload = {
            "version": 1,
            "tools": [
                {
                    "name": "build-service",
                    "upstream": {"class": "tailscale_http", "url": f"http://{upstream_ip}:7878"},
                    "allowed_paths": ["/v1/jobs", "/v1/health"],
                    "allowed_methods": ["GET", "POST"],
                    "timeout_seconds": 30,
                    "auth": {"type": "bearer", "secret_file": "build-service"},
                },
                {
                    "name": "fast-timeout",
                    "upstream": {"class": "tailscale_http", "url": f"http://{upstream_ip}:7878"},
                    "allowed_paths": ["/v1/slow-upload"],
                    "allowed_methods": ["POST"],
                    "timeout_seconds": 2,
                    "auth": {"type": "bearer", "secret_file": "build-service"},
                },
            ],
        }
        (tools_dir / "tools.json").write_text(json.dumps(tools_payload), encoding="utf-8")

        created_containers: list[str] = []
        _docker("network", "create", "--driver", "bridge", "--subnet", subnet, net_name)
        try:
            # 1. Mock upstream (7878 for tool, 8000 for syn-platform api)
            _docker(
                "run",
                "-d",
                "--name",
                upstream_ctr,
                "--network",
                net_name,
                "--ip",
                upstream_ip,
                "--network-alias",
                "api",
                "-p",
                "127.0.0.1::7878",
                "python:3.12-slim",
                "python",
                "-c",
                _MOCK_UPSTREAM_SCRIPT,
            )
            created_containers.append(upstream_ctr)
            upstream_host_port = _published_port(upstream_ctr, 7878)

            # 2. Real token-injector
            _docker(
                "run",
                "-d",
                "--name",
                injector_ctr,
                "--network",
                net_name,
                "--network-alias",
                "token-injector",
                "-e",
                f"ANTHROPIC_API_KEY={_ANTHROPIC_SECRET}",
                "-v",
                f"{tools_dir}:/etc/syn-tools:ro",
                "-v",
                f"{secrets_dir}:/run/syn-tool-secrets:ro",
                injector_img,
            )
            created_containers.append(injector_ctr)
            time.sleep(0.8)

            # 3. Real envoy-proxy (platform access OFF by default)
            _docker(
                "run",
                "-d",
                "--name",
                envoy_ctr,
                "--network",
                net_name,
                "--network-alias",
                "envoy-proxy",
                "-e",
                "SYN_PLATFORM_ACCESS_ENABLED=false",
                "-v",
                f"{tools_dir}:/etc/syn-tools:ro",
                "-p",
                "127.0.0.1::8081",
                "-p",
                "127.0.0.1::9901",
                sidecar_img,
            )
            created_containers.append(envoy_ctr)
            envoy_proxy_port = _published_port(envoy_ctr, 8081)
            envoy_admin_port = _published_port(envoy_ctr, 9901)
            _wait_ready(envoy_ctr, envoy_admin_port)

            yield {
                "net_name": net_name,
                "upstream_ip": upstream_ip,
                "upstream_host_port": upstream_host_port,
                "envoy_ctr": envoy_ctr,
                "envoy_proxy_port": envoy_proxy_port,
                "envoy_admin_port": envoy_admin_port,
                "injector_ctr": injector_ctr,
                "tools_dir": tools_dir,
                "secrets_dir": secrets_dir,
                "sidecar_img": sidecar_img,
            }
        finally:
            for ctr in reversed(created_containers):
                _docker("rm", "-f", ctr, check=False)
            _docker("network", "rm", net_name, check=False)


def _upstream_request_count(upstream_host_port: int) -> int:
    status, _, body = _raw_http(
        upstream_host_port,
        b"GET /__requests HTTP/1.1\r\nHost: localhost\r\nConnection: close\r\n\r\n",
    )
    assert status == 200
    return int(json.loads(body.decode("utf-8"))["count"])


def test_empty_tools_dir_boots_cleanly_and_protects_admin_port(
    built_images: tuple[str, str],
) -> None:
    """Zero-tool default starts cleanly from empty dirs and locks down port 9901."""
    sidecar_img, _ = built_images
    ctr = f"syn-adr080-empty-{secrets.token_hex(4)}"
    with tempfile.TemporaryDirectory(prefix="syn-empty-") as tmp:
        empty_tools = Path(tmp) / "tools-config"
        empty_tools.mkdir(mode=0o755)
        try:
            _docker(
                "run",
                "-d",
                "--name",
                ctr,
                "-v",
                f"{empty_tools}:/etc/syn-tools:ro",
                "-p",
                "127.0.0.1::8081",
                "-p",
                "127.0.0.1::9901",
                sidecar_img,
            )
            proxy_port = _published_port(ctr, 8081)
            admin_port = _published_port(ctr, 9901)
            _wait_ready(ctr, admin_port)

            # Port 9901 serves ONLY /ready.
            status_cfg, _, _ = _raw_http(
                admin_port,
                b"GET /config_dump HTTP/1.1\r\nHost: localhost\r\nConnection: close\r\n\r\n",
            )
            assert status_cfg == 404

            # Unknown host returns local 403.
            status_403, _, _ = _raw_http(
                proxy_port,
                b"GET / HTTP/1.1\r\nHost: attacker.example.com\r\nConnection: close\r\n\r\n",
            )
            assert status_403 == 403
        finally:
            _docker("rm", "-f", ctr, check=False)


def test_agent_curl_proxy_invocation_and_header_hygiene(wire_stack: dict[str, object]) -> None:
    """Exact workspace curl contract injects tool secret and strips client credentials/gen header."""
    envoy_ctr = str(wire_stack["envoy_ctr"])
    upstream_ip = str(wire_stack["upstream_ip"])

    proc = _docker(
        "exec",
        envoy_ctr,
        "curl",
        "-fsS",
        "--noproxy",
        "",
        "--proxy",
        "http://envoy-proxy:8081",
        "-H",
        "Authorization: Bearer client-should-be-stripped",
        "-H",
        "X-Api-Key: client-api-key-should-be-stripped",
        "-H",
        "Cookie: session=should-be-stripped",
        "-H",
        "X-Syn-Tools-Generation: client-forged-generation",
        "http://build-service.tool.syn/v1/health",
    )
    echo = json.loads(proc.stdout)
    headers = echo["headers"]
    assert headers["authorization"] == [f"Bearer {_TOOL_SECRET}"]
    assert headers["host"] == [f"{upstream_ip}:7878"]
    assert "x-api-key" not in headers
    assert "cookie" not in headers
    assert "x-syn-tools-generation" not in headers
    assert "x-forwarded-host" not in headers


def test_bidirectional_x_forwarded_host_spoofing_is_blocked(wire_stack: dict[str, object]) -> None:
    """G1: X-Forwarded-Host is stripped by Envoy and ignored by token-injector."""
    proxy_port = int(wire_stack["envoy_proxy_port"])  # type: ignore[arg-type]

    # Direction A: tool route with X-Forwarded-Host: api.anthropic.com -> only tool secret.
    status, _, body = _raw_http(
        proxy_port,
        (
            b"GET /v1/health HTTP/1.1\r\n"
            b"Host: build-service.tool.syn\r\n"
            b"X-Forwarded-Host: api.anthropic.com\r\n"
            b"Connection: close\r\n\r\n"
        ),
    )
    assert status == 200
    echo = json.loads(body.decode("utf-8"))
    assert echo["headers"]["authorization"] == [f"Bearer {_TOOL_SECRET}"]
    assert "x-api-key" not in echo["headers"]
    assert "x-forwarded-host" not in echo["headers"]
    assert _ANTHROPIC_SECRET not in body.decode("utf-8")

    # Direction B: unknown host with X-Forwarded-Host: build-service.tool.syn -> 403.
    status_b, _, body_b = _raw_http(
        proxy_port,
        (
            b"GET /v1/health HTTP/1.1\r\n"
            b"Host: evil.example.com\r\n"
            b"X-Forwarded-Host: build-service.tool.syn\r\n"
            b"Connection: close\r\n\r\n"
        ),
    )
    assert status_b == 403
    assert _TOOL_SECRET.encode() not in body_b
    assert _ANTHROPIC_SECRET.encode() not in body_b


def test_method_405_path_404_and_host_403_never_hit_upstream(wire_stack: dict[str, object]) -> None:
    """Disallowed method -> 405, disallowed path -> 404, unknown host -> 403 locally at Envoy."""
    proxy_port = int(wire_stack["envoy_proxy_port"])  # type: ignore[arg-type]
    upstream_port = int(wire_stack["upstream_host_port"])  # type: ignore[arg-type]
    before = _upstream_request_count(upstream_port)

    # Disallowed method on allowed path -> 405
    s405, _, _ = _raw_http(
        proxy_port,
        b"DELETE /v1/jobs HTTP/1.1\r\nHost: build-service.tool.syn\r\nConnection: close\r\n\r\n",
    )
    assert s405 == 405

    # Disallowed paths (including sibling prefix /v1/jobs2) -> 404
    for bad_path in (b"/admin", b"/v1/jobs2", b"/v1/health-extra"):
        s404, _, _ = _raw_http(
            proxy_port,
            b"GET "
            + bad_path
            + b" HTTP/1.1\r\nHost: build-service.tool.syn\r\nConnection: close\r\n\r\n",
        )
        assert s404 == 404, f"expected 404 for {bad_path!r}"

    # Unregistered tool host -> 403
    s403, _, _ = _raw_http(
        proxy_port,
        b"GET /v1/health HTTP/1.1\r\nHost: unknown.tool.syn\r\nConnection: close\r\n\r\n",
    )
    assert s403 == 403

    assert _upstream_request_count(upstream_port) == before


def test_raw_wire_smuggling_and_path_normalization(wire_stack: dict[str, object]) -> None:
    """Raw-wire framing smuggling and traversal/escaped-slash bypasses are rejected by Envoy."""
    proxy_port = int(wire_stack["envoy_proxy_port"])  # type: ignore[arg-type]
    upstream_port = int(wire_stack["upstream_host_port"])  # type: ignore[arg-type]
    before = _upstream_request_count(upstream_port)

    # 1. Duplicate/conflicting and duplicate/identical Host headers -> rejected (400 or 403),
    #    never routed to either virtual host and never leaks credentials.
    for dup_hosts in (
        b"Host: build-service.tool.syn\r\nHost: api.anthropic.com\r\n",
        b"Host: build-service.tool.syn\r\nHost: build-service.tool.syn\r\n",
    ):
        s_dup_host, _, body_dup = _raw_http(
            proxy_port,
            b"GET /v1/health HTTP/1.1\r\n" + dup_hosts + b"Connection: close\r\n\r\n",
        )
        assert s_dup_host in (400, 403), f"expected 400/403 for duplicate Host, got {s_dup_host}"
        assert _TOOL_SECRET.encode() not in body_dup
        assert _ANTHROPIC_SECRET.encode() not in body_dup

    # 2. Content-Length + Transfer-Encoding -> 400 (allow_chunked_length: false)
    s_cl_te, _, _ = _raw_http(
        proxy_port,
        (
            b"POST /v1/jobs HTTP/1.1\r\n"
            b"Host: build-service.tool.syn\r\n"
            b"Content-Length: 5\r\n"
            b"Transfer-Encoding: chunked\r\n"
            b"Connection: close\r\n\r\n"
            b"0\r\n\r\n"
        ),
    )
    assert s_cl_te == 400

    # 3. Conflicting Content-Length -> 400
    s_cl_cl, _, _ = _raw_http(
        proxy_port,
        (
            b"POST /v1/jobs HTTP/1.1\r\n"
            b"Host: build-service.tool.syn\r\n"
            b"Content-Length: 5\r\n"
            b"Content-Length: 10\r\n"
            b"Connection: close\r\n\r\n"
            b"hello"
        ),
    )
    assert s_cl_cl == 400

    # 4. Path traversal /v1/health/../../admin -> normalized to /admin -> 404
    s_trav, _, _ = _raw_http(
        proxy_port,
        b"GET /v1/health/../../admin HTTP/1.1\r\nHost: build-service.tool.syn\r\nConnection: close\r\n\r\n",
    )
    assert s_trav == 404

    # 5. Escaped slash /v1%2fhealth -> 400 REJECT_REQUEST
    s_esc, _, _ = _raw_http(
        proxy_port,
        b"GET /v1%2fhealth HTTP/1.1\r\nHost: build-service.tool.syn\r\nConnection: close\r\n\r\n",
    )
    assert s_esc == 400

    # 6. Absolute-URI vs Host mismatch (RFC 9112 §3.2.2: Envoy uses URI host -> unknown -> 403/400)
    s_abs, _, body_abs = _raw_http(
        proxy_port,
        (
            b"GET http://evil.example.com/v1/health HTTP/1.1\r\n"
            b"Host: build-service.tool.syn\r\n"
            b"Connection: close\r\n\r\n"
        ),
    )
    assert s_abs in (400, 403)
    assert _TOOL_SECRET.encode() not in body_abs

    assert _upstream_request_count(upstream_port) == before


def test_staggered_restart_generation_mismatch_fails_closed(wire_stack: dict[str, object]) -> None:
    """Staggered Envoy/token-injector generations return 403 even when client forges the header."""
    net_name = str(wire_stack["net_name"])
    upstream_ip = str(wire_stack["upstream_ip"])
    upstream_port = int(wire_stack["upstream_host_port"])  # type: ignore[arg-type]
    sidecar_img = str(wire_stack["sidecar_img"])
    tools_dir_orig = Path(str(wire_stack["tools_dir"]))

    # Compute token-injector's actual generation hash to prove client cannot forge it.
    import hashlib

    injector_gen = hashlib.sha256((tools_dir_orig / "tools.json").read_bytes()).hexdigest()

    stale_ctr = f"syn-adr080-stale-{secrets.token_hex(4)}"
    with tempfile.TemporaryDirectory(prefix="syn-stale-") as tmp:
        stale_tools_dir = Path(tmp) / "tools-config"
        stale_tools_dir.mkdir(mode=0o755)
        # Different timeout_seconds -> different raw tools.json SHA-256!
        (stale_tools_dir / "tools.json").write_text(
            json.dumps(
                {
                    "version": 1,
                    "tools": [
                        {
                            "name": "build-service",
                            "upstream": {
                                "class": "tailscale_http",
                                "url": f"http://{upstream_ip}:7878",
                            },
                            "allowed_paths": ["/v1/health"],
                            "allowed_methods": ["GET"],
                            "timeout_seconds": 15,
                            "auth": {"type": "bearer", "secret_file": "build-service"},
                        }
                    ],
                }
            ),
            encoding="utf-8",
        )
        try:
            _docker(
                "run",
                "-d",
                "--name",
                stale_ctr,
                "--network",
                net_name,
                "-v",
                f"{stale_tools_dir}:/etc/syn-tools:ro",
                "-p",
                "127.0.0.1::8081",
                "-p",
                "127.0.0.1::9901",
                sidecar_img,
            )
            stale_proxy_port = _published_port(stale_ctr, 8081)
            stale_admin_port = _published_port(stale_ctr, 9901)
            _wait_ready(stale_ctr, stale_admin_port)

            before = _upstream_request_count(upstream_port)
            status, _, body = _raw_http(
                stale_proxy_port,
                (
                    b"GET /v1/health HTTP/1.1\r\n"
                    b"Host: build-service.tool.syn\r\n"
                    + f"X-Syn-Tools-Generation: {injector_gen}\r\n".encode()
                    + b"Connection: close\r\n\r\n"
                ),
            )
            assert status == 403
            assert _TOOL_SECRET.encode() not in body
            assert _upstream_request_count(upstream_port) == before
        finally:
            _docker("rm", "-f", stale_ctr, check=False)


def test_max_stream_duration_terminates_slow_chunked_upload(wire_stack: dict[str, object]) -> None:
    """Slow chunked upload past timeout_seconds=2 is cut off by Envoy max_stream_duration."""
    proxy_port = int(wire_stack["envoy_proxy_port"])  # type: ignore[arg-type]
    start = time.monotonic()
    resp = b""
    with socket.create_connection(("127.0.0.1", proxy_port), timeout=6.0) as sock:
        sock.settimeout(0.5)
        sock.sendall(
            b"POST /v1/slow-upload HTTP/1.1\r\n"
            b"Host: fast-timeout.tool.syn\r\n"
            b"Transfer-Encoding: chunked\r\n"
            b"Connection: close\r\n\r\n"
        )
        terminated = False
        for _ in range(15):
            time.sleep(0.4)
            try:
                sock.sendall(b"4\r\ndata\r\n")
            except OSError:
                terminated = True
                break
            try:
                chunk = sock.recv(4096)
                if chunk:
                    resp += chunk
                    terminated = True
                    break
                if chunk == b"":
                    terminated = True
                    break
            except TimeoutError:
                pass
        if not terminated:
            try:
                sock.sendall(b"0\r\n\r\n")
                resp += sock.recv(4096)
            except OSError:
                terminated = True
    elapsed = time.monotonic() - start
    assert terminated or b"408" in resp or b"504" in resp, f"stream did not terminate: {resp!r}"
    assert elapsed < 5.5, f"max_stream_duration=2s took too long: {elapsed:.2f}s"


def test_tls_san_mismatch_is_rejected_by_envoy(built_images: tuple[str, str]) -> None:
    """match_typed_subject_alt_names rejects a CA-signed cert whose DNS SAN does not match."""
    sidecar_img, _ = built_images
    suffix = secrets.token_hex(4)
    net_name = f"syn-adr080-tls-{suffix}"
    tls_ctr = f"syn-adr080-tls-srv-{suffix}"
    envoy_ctr = f"syn-adr080-tls-envoy-{suffix}"

    with tempfile.TemporaryDirectory(prefix="syn-tls-") as tmp:
        tmp_path = Path(tmp)
        # Generate CA + leaf cert for wrong.example.com (NOT api.example.com) using openssl.
        ca_key = tmp_path / "ca.key"
        ca_crt = tmp_path / "ca.crt"
        srv_key = tmp_path / "srv.key"
        srv_csr = tmp_path / "srv.csr"
        srv_crt = tmp_path / "srv.crt"
        ext_cfg = tmp_path / "ext.cnf"
        ext_cfg.write_text("subjectAltName=DNS:wrong.example.com\n", encoding="utf-8")

        subprocess.run(
            [
                "openssl",
                "req",
                "-x509",
                "-newkey",
                "rsa:2048",
                "-nodes",
                "-keyout",
                str(ca_key),
                "-out",
                str(ca_crt),
                "-days",
                "1",
                "-subj",
                "/CN=TestCA",
            ],
            check=True,
            capture_output=True,
        )
        subprocess.run(
            [
                "openssl",
                "req",
                "-newkey",
                "rsa:2048",
                "-nodes",
                "-keyout",
                str(srv_key),
                "-out",
                str(srv_csr),
                "-subj",
                "/CN=wrong.example.com",
            ],
            check=True,
            capture_output=True,
        )
        subprocess.run(
            [
                "openssl",
                "x509",
                "-req",
                "-in",
                str(srv_csr),
                "-CA",
                str(ca_crt),
                "-CAkey",
                str(ca_key),
                "-CAcreateserial",
                "-out",
                str(srv_crt),
                "-days",
                "1",
                "-extfile",
                str(ext_cfg),
            ],
            check=True,
            capture_output=True,
        )

        # Render Envoy config for public_https tool targeting api.example.com:8443 using our CA.
        sys.path.insert(0, str(_DOCKER_DIR))
        sys.path.insert(0, str(_DOCKER_DIR / "sidecar-proxy"))
        import render_envoy
        import syn_tools_schema as schema

        base = json.loads(
            (_DOCKER_DIR / "sidecar-proxy/envoy.base.json").read_text(encoding="utf-8")
        )
        manifest = schema.parse_tools_json_bytes(
            json.dumps(
                {
                    "version": 1,
                    "tools": [
                        {
                            "name": "san-check",
                            "upstream": {
                                "class": "public_https",
                                "url": "https://api.example.com:8443",
                            },
                            "allowed_paths": ["/v1/check"],
                            "allowed_methods": ["GET"],
                            "timeout_seconds": 10,
                            "auth": {"type": "none"},
                        }
                    ],
                }
            ).encode("utf-8")
        )
        rendered = render_envoy.render_envoy_config(base, manifest, skip_dns_check=True)
        # Point trusted_ca at our ephemeral CA so ONLY the DNS SAN mismatch can fail TLS.
        for cluster in rendered["static_resources"]["clusters"]:
            if cluster["name"] == "tool_san-check":
                cluster["transport_socket"]["typed_config"]["common_tls_context"][
                    "validation_context"
                ]["trusted_ca"]["filename"] = "/tmp/test-ca.crt"
        rendered_path = tmp_path / "envoy.tls.json"
        rendered_path.write_text(json.dumps(rendered), encoding="utf-8")

        _docker("network", "create", net_name)
        try:
            _docker(
                "run",
                "-d",
                "--name",
                tls_ctr,
                "--network",
                net_name,
                "--network-alias",
                "api.example.com",
                "-v",
                f"{tmp_path}:/certs:ro",
                "python:3.12-slim",
                "python",
                "-c",
                _MOCK_TLS_SERVER_SCRIPT,
                "/certs/srv.crt",
                "/certs/srv.key",
            )
            time.sleep(0.6)

            _docker(
                "run",
                "-d",
                "--name",
                envoy_ctr,
                "--network",
                net_name,
                "--entrypoint",
                "/usr/local/bin/envoy",
                "-v",
                f"{rendered_path}:/etc/envoy/test.json:ro",
                "-v",
                f"{ca_crt}:/tmp/test-ca.crt:ro",
                "-p",
                "127.0.0.1::8081",
                "-p",
                "127.0.0.1::9901",
                sidecar_img,
                "-c",
                "/etc/envoy/test.json",
                "--log-level",
                "info",
                "--concurrency",
                "2",
            )
            proxy_port = _published_port(envoy_ctr, 8081)
            admin_port = _published_port(envoy_ctr, 9901)
            _wait_ready(envoy_ctr, admin_port)

            status, _, _ = _raw_http(
                proxy_port,
                b"GET /v1/check HTTP/1.1\r\nHost: san-check.tool.syn\r\nConnection: close\r\n\r\n",
            )
            assert status == 503, f"expected 503 on TLS SAN mismatch, got {status}"
        finally:
            _docker("rm", "-f", envoy_ctr, check=False)
            _docker("rm", "-f", tls_ctr, check=False)
            _docker("network", "rm", net_name, check=False)


def test_platform_access_switch_false_and_true(wire_stack: dict[str, object]) -> None:
    """Regression: SYN_PLATFORM_ACCESS_ENABLED=false blocks, =true forwards with ingress header."""
    # 1. Default wire_stack envoy has SYN_PLATFORM_ACCESS_ENABLED=false -> /syn-platform/health is 404.
    proxy_port_off = int(wire_stack["envoy_proxy_port"])  # type: ignore[arg-type]
    status_off, _, _ = _raw_http(
        proxy_port_off,
        b"GET /syn-platform/health HTTP/1.1\r\nHost: envoy-proxy:8081\r\nConnection: close\r\n\r\n",
    )
    assert status_off == 404

    # 2. Envoy with SYN_PLATFORM_ACCESS_ENABLED=true forwards to api:8000 with x-syn-workspace-ingress: envoy.
    net_name = str(wire_stack["net_name"])
    tools_dir = str(wire_stack["tools_dir"])
    sidecar_img = str(wire_stack["sidecar_img"])
    ctr_on = f"syn-adr080-plat-on-{secrets.token_hex(4)}"
    try:
        _docker(
            "run",
            "-d",
            "--name",
            ctr_on,
            "--network",
            net_name,
            "-e",
            "SYN_PLATFORM_ACCESS_ENABLED=true",
            "-v",
            f"{tools_dir}:/etc/syn-tools:ro",
            "-p",
            "127.0.0.1::8081",
            "-p",
            "127.0.0.1::9901",
            sidecar_img,
        )
        port_on = _published_port(ctr_on, 8081)
        admin_on = _published_port(ctr_on, 9901)
        _wait_ready(ctr_on, admin_on)

        status_on, _, body_on = _raw_http(
            port_on,
            (
                b"GET /syn-platform/health HTTP/1.1\r\n"
                b"Host: envoy-proxy:8081\r\n"
                b"Authorization: Bearer workspace-platform-token\r\n"
                b"X-Syn-Workspace-Ingress: forged\r\n"
                b"Connection: close\r\n\r\n"
            ),
        )
        assert status_on == 200
        echo = json.loads(body_on.decode("utf-8"))
        assert echo["port"] == 8000
        assert echo["path"] == "/health"
        assert echo["headers"]["x-syn-workspace-ingress"] == ["envoy"]
        assert echo["headers"]["authorization"] == ["Bearer workspace-platform-token"]
    finally:
        _docker("rm", "-f", ctr_on, check=False)


def test_worst_case_32_tools_1024_paths_validates_and_fits_memory_limit(
    built_images: tuple[str, str],
) -> None:
    """Max-scale manifest (32 tools x 32 paths = 1,024 paths) validates and stays within ENVOY_MEMORY_LIMIT."""
    sidecar_img, _ = built_images
    ctr = f"syn-adr080-maxscale-{secrets.token_hex(4)}"
    with tempfile.TemporaryDirectory(prefix="syn-maxscale-") as tmp:
        tools_dir = Path(tmp) / "tools-config"
        tools_dir.mkdir(mode=0o755)
        tools = [
            {
                "name": f"tool-{i:02d}",
                "upstream": {"class": "tailscale_http", "url": f"http://100.64.0.{10 + i}:7878"},
                "allowed_paths": [f"/v1/res-{j:02d}" for j in range(32)],
                "allowed_methods": ["GET", "POST", "PUT", "DELETE"],
                "timeout_seconds": 30,
                "auth": {"type": "bearer", "secret_file": f"tool-{i:02d}"},
            }
            for i in range(32)
        ]
        (tools_dir / "tools.json").write_text(
            json.dumps({"version": 1, "tools": tools}), encoding="utf-8"
        )
        try:
            _docker(
                "run",
                "-d",
                "--name",
                ctr,
                "--memory",
                "80m",
                "-v",
                f"{tools_dir}:/etc/syn-tools:ro",
                "-p",
                "127.0.0.1::8081",
                "-p",
                "127.0.0.1::9901",
                sidecar_img,
            )
            proxy_port = _published_port(ctr, 8081)
            admin_port = _published_port(ctr, 9901)
            _wait_ready(ctr, admin_port)

            # Exercise local 404/405 routes across multiple vhosts to warm stats/routers.
            for idx in (0, 15, 31):
                s404, _, _ = _raw_http(
                    proxy_port,
                    f"GET /nope HTTP/1.1\r\nHost: tool-{idx:02d}.tool.syn\r\nConnection: close\r\n\r\n".encode(),
                )
                assert s404 == 404
                s405, _, _ = _raw_http(
                    proxy_port,
                    f"PATCH /v1/res-00 HTTP/1.1\r\nHost: tool-{idx:02d}.tool.syn\r\nConnection: close\r\n\r\n".encode(),
                )
                assert s405 == 405

            mem_usage = _docker(
                "stats", "--no-stream", "--format", "{{.MemUsage}}", ctr
            ).stdout.strip()
            print(f"\n[ADR-080 D7] 32-tool / 1,024-path Envoy RSS: {mem_usage}")
            assert mem_usage, "could not read docker stats MemUsage"
            # Verify container stayed healthy and was not OOM-killed under 80m cap.
            oom = _docker("inspect", "-f", "{{.State.OOMKilled}}", ctr).stdout.strip()
            assert oom == "false", f"Envoy OOM-killed at 32 tools / 1,024 paths ({mem_usage})"
        finally:
            _docker("rm", "-f", ctr, check=False)
