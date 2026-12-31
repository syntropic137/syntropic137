"""Real Envoy v1.35.10 trust-boundary wire integration tests (ADR-080 D7).

Builds the real ``sidecar-proxy`` and ``token-injector`` Docker images from the
shared ``docker/`` context and verifies every D1-D5 security invariant over real
TCP/HTTP/TLS/UDP sockets against the pinned ``envoyproxy/envoy:v1.35.10`` binary:

- Fresh standalone install against ``docker/docker-compose.syntropic137.yaml``:
  fails closed when ``tools-config/`` and ``tools-secrets/`` are absent
  (``create_host_path: false``), and boots cleanly with zero tools once
  ``predeploy_check.py --ensure-tools-dirs`` creates ``0755`` / ``0700`` dirs
- Agent ``curl --noproxy '' --proxy http://envoy-proxy:8081 http://<tool>.tool.syn/...``
- Client ``Authorization`` / ``X-Api-Key`` / ``Cookie`` stripped pre-injection;
  ``x-syn-tools-generation`` never forwarded upstream
- Bidirectional ``X-Forwarded-Host`` spoofing blocked (G1) across tool,
  Anthropic, GitHub, and unknown hosts
- Staggered-restart generation mismatch fails closed (403) even with forged header
- Local 405 (disallowed method), 404 (disallowed path / sibling prefix), 403 (unknown host)
- Raw-wire smuggling (duplicate Host, CL+TE, conflicting CL, abs-URI mismatch) &
  path normalization (``/v1/health/../../admin`` -> 404, ``/v1%2fhealth`` -> 400)
- ``max_stream_duration`` terminates slow chunked uploads at ``timeout_seconds``
  and ``request_headers_timeout`` terminates slow headers with ``408``
- ``match_typed_subject_alt_names`` accepts matching DNS SAN (positive control)
  and rejects wrong-hostname TLS certificates signed by the same CA (negative)
- Startup DNS SSRF check rejects IMDS/RFC1918/CGNAT/loopback without
  ``--skip-dns-check``; post-startup DNS rebinding to undeclared CGNAT/IMDS is
  blocked by connection-time egress firewall while declared ``tailscale_http``
  succeeds
- ``SYN_PLATFORM_ACCESS_ENABLED=false`` and ``true`` regression checks (ADR-072)
- Worst-case 32-tool / 1,024-path concurrent authenticated forwarding RSS check
  against ``ENVOY_MEMORY_LIMIT`` (80 MiB)
"""

from __future__ import annotations

import concurrent.futures
import hashlib
import json
import os
import re
import secrets
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
from contextlib import nullcontext
from pathlib import Path
from typing import TYPE_CHECKING

import pytest

from syn_recipe.http_manifest import HttpContract
from syn_recipe.jobs.http_call import Attempt, call_http

if TYPE_CHECKING:
    from collections.abc import Iterator

pytestmark = pytest.mark.integration

_REPO_ROOT = Path(__file__).resolve().parents[3]
_DOCKER_DIR = _REPO_ROOT / "docker"
_SIDECAR_IMAGE = "syn-test/sidecar-proxy:adr080"
_INJECTOR_IMAGE = "syn-test/token-injector:adr080"
_IPTABLES_IMAGE = "syn-test/iptables:adr080"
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

        # The last part of the path can ask for another way to end the answer.
        ends = self.path.rsplit("/", 1)[-1]
        self.send_response(204 if ends == "no-content" else 200)
        self.send_header("Content-Type", "application/json")
        if ends == "chunked":
            self.send_header("Transfer-Encoding", "chunked")
            half = len(payload) // 2
            parts = [payload[:half], payload[half:], b""]
            payload = b"".join(b"%x\r\n%s\r\n" % (len(part), part) for part in parts)
        elif ends == "no-content":
            payload = b""
        # Without a length, the end of the connection is the end of the body.
        elif ends != "no-length":
            self.send_header("Content-Length", str(len(payload)))
        self.send_header("Connection", "close")
        # Only Envoy may say this, so it has to be gone from every answer.
        self.send_header("X-Syn-Tools-Refused", "1")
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

# TLS server serving HTTPS on 8443 and a plain hit-counter endpoint on 8444.
_MOCK_TLS_SERVER_SCRIPT = r"""
import json, ssl, sys, threading
from http.server import BaseHTTPRequestHandler, HTTPServer

HITS = 0
LOCK = threading.Lock()

class TlsHandler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        pass
    def do_GET(self):
        global HITS
        with LOCK:
            HITS += 1
        body = b'{"tls":"ok"}'
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

class ControlHandler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        pass
    def do_GET(self):
        with LOCK:
            body = json.dumps({"hits": HITS}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

certfile, keyfile = sys.argv[1], sys.argv[2]
ctrl = HTTPServer(("0.0.0.0", 8444), ControlHandler)
threading.Thread(target=ctrl.serve_forever, daemon=True).start()

httpd = HTTPServer(("0.0.0.0", 8443), TlsHandler)
ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
ctx.load_cert_chain(certfile=certfile, keyfile=keyfile)
httpd.socket = ctx.wrap_socket(httpd.socket, server_side=True)
httpd.serve_forever()
"""

# Minimal authoritative UDP DNS server with HTTP control endpoint to flip A records (rebinding).
_MOCK_DNS_SERVER_SCRIPT = r"""
import json, socket, struct, sys, threading
from http.server import BaseHTTPRequestHandler, HTTPServer

RECORDS = json.loads(sys.argv[1])  # hostname -> ipv4
LOCK = threading.Lock()

def parse_qname(data, offset):
    labels = []
    while True:
        length = data[offset]
        offset += 1
        if length == 0:
            break
        labels.append(data[offset:offset + length].decode("ascii", errors="ignore"))
        offset += length
    return ".".join(labels).lower(), offset

def build_reply(req):
    txid = req[:2]
    qname, end_qname = parse_qname(req, 12)
    qtype, qclass = struct.unpack("!HH", req[end_qname:end_qname + 4])
    question = req[12:end_qname + 4]
    with LOCK:
        ip = RECORDS.get(qname)
    if ip and qtype == 1:  # A record
        header = txid + struct.pack("!HHHHH", 0x8580, 1, 1, 0, 0)
        answer = struct.pack("!HHHIH", 0xC00C, 1, 1, 1, 4) + socket.inet_aton(ip)
        return header + question + answer
    if ip and qtype == 28:  # AAAA -> NODATA
        header = txid + struct.pack("!HHHHH", 0x8580, 1, 0, 0, 0)
        return header + question
    # NXDOMAIN
    header = txid + struct.pack("!HHHHH", 0x8583, 1, 0, 0, 0)
    return header + question

def dns_loop():
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.bind(("0.0.0.0", 53))
    while True:
        data, addr = sock.recvfrom(1024)
        if len(data) >= 12:
            try:
                sock.sendto(build_reply(data), addr)
            except Exception:
                pass

class Ctrl(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        pass
    def do_POST(self):
        cl = int(self.headers.get("content-length", "0"))
        updates = json.loads(self.rfile.read(cl).decode())
        with LOCK:
            RECORDS.update({k.lower(): v for k, v in updates.items()})
        self.send_response(200)
        self.send_header("Content-Length", "2")
        self.end_headers()
        self.wfile.write(b"ok")

threading.Thread(target=dns_loop, daemon=True).start()
HTTPServer(("0.0.0.0", 8053), Ctrl).serve_forever()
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


def _parse_mem_mib(mem_usage_str: str) -> float:
    """Parse Docker stats MemUsage string (e.g. '47.38MiB / 80MiB') into MiB."""
    used = mem_usage_str.split("/", 1)[0].strip()
    match = re.fullmatch(r"([0-9.]+)\s*(B|KiB|MiB|GiB|kB|MB|GB)", used)
    assert match is not None, f"unparseable docker stats MemUsage: {mem_usage_str!r}"
    val = float(match.group(1))
    unit = match.group(2)
    scale = {
        "B": 1 / (1024 * 1024),
        "KiB": 1 / 1024,
        "kB": 1 / 1024,
        "MiB": 1.0,
        "MB": 1.0,
        "GiB": 1024.0,
        "GB": 1024.0,
    }[unit]
    return val * scale


def _generate_ca_and_leaf(tmp_path: Path, ca_prefix: str, san_dns: str) -> tuple[Path, Path, Path]:
    """Generate a CA cert + leaf cert signed by that CA with ``DNS:<san_dns>``."""
    ca_key = tmp_path / f"{ca_prefix}.key"
    ca_crt = tmp_path / f"{ca_prefix}.crt"
    if not ca_crt.exists():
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
    slug = san_dns.replace(".", "_")
    srv_key = tmp_path / f"{slug}.key"
    srv_csr = tmp_path / f"{slug}.csr"
    srv_crt = tmp_path / f"{slug}.crt"
    ext_cfg = tmp_path / f"{slug}.ext"
    ext_cfg.write_text(f"subjectAltName=DNS:{san_dns}\n", encoding="utf-8")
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
            f"/CN={san_dns}",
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
    return ca_crt, srv_crt, srv_key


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
    with tempfile.TemporaryDirectory(prefix="syn-iptables-img-") as ipt_dir:
        (Path(ipt_dir) / "Dockerfile").write_text(
            "FROM alpine:latest\nRUN apk add --no-cache iptables\n",
            encoding="utf-8",
        )
        _docker("build", "-t", _IPTABLES_IMAGE, ipt_dir)
    return _SIDECAR_IMAGE, _INJECTOR_IMAGE


@pytest.fixture(scope="module")
def wire_stack(built_images: tuple[str, str]) -> Iterator[dict[str, object]]:
    """Run mock upstream + real token-injector + real envoy-proxy on an isolated CGNAT bridge."""
    sidecar_img, injector_img = built_images
    suffix = secrets.token_hex(4)
    net_name = f"syn-adr080-net-{suffix}"
    octet3 = 200 + (int(suffix[:2], 16) % 50)
    subnet = f"100.64.{octet3}.0/24"
    upstream_ip = f"100.64.{octet3}.10"
    injector_ip = f"100.64.{octet3}.20"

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
                {
                    "name": "job-only",
                    "upstream": {"class": "tailscale_http", "url": f"http://{upstream_ip}:7878"},
                    "allowed_paths": ["/v1/jobs"],
                    "allowed_methods": ["GET"],
                    "timeout_seconds": 10,
                    "auth": {"type": "bearer", "secret_file": "build-service"},
                    "access": "broker",
                },
                {
                    "name": "job-without-secret",
                    "upstream": {"class": "tailscale_http", "url": f"http://{upstream_ip}:7878"},
                    "allowed_paths": ["/v1/jobs"],
                    "allowed_methods": ["GET"],
                    "timeout_seconds": 10,
                    "auth": {"type": "bearer", "secret_file": "not-there"},
                    "access": "broker",
                },
            ],
        }
        (tools_dir / "tools.json").write_text(json.dumps(tools_payload), encoding="utf-8")

        created_containers: list[str] = []
        _docker("network", "create", "--driver", "bridge", "--subnet", subnet, net_name)
        try:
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

            _docker(
                "run",
                "-d",
                "--name",
                injector_ctr,
                "--network",
                net_name,
                "--ip",
                injector_ip,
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
                "octet3": octet3,
                "upstream_ip": upstream_ip,
                "injector_ip": injector_ip,
                "upstream_host_port": upstream_host_port,
                "envoy_ctr": envoy_ctr,
                "envoy_proxy_port": envoy_proxy_port,
                "envoy_admin_port": envoy_admin_port,
                "injector_ctr": injector_ctr,
                "tools_dir": tools_dir,
                "secrets_dir": secrets_dir,
                "sidecar_img": sidecar_img,
                "injector_img": injector_img,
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


# ---------------------------------------------------------------------------
# 1. Fresh standalone install & create_host_path: false check (ADR-080 D2, D7)
# ---------------------------------------------------------------------------


def test_published_compose_zero_tool_fresh_install_after_dir_prep(
    built_images: tuple[str, str],
) -> None:
    """Published compose fails without host dirs (create_host_path: false) and boots once prepared."""
    sidecar_img, injector_img = built_images
    project = f"syn_adr080_fresh_{secrets.token_hex(4)}"

    with tempfile.TemporaryDirectory(prefix="syn-fresh-install-") as tmp:
        install_dir = Path(tmp)
        published_copy = install_dir / "docker-compose.syntropic137.yaml"
        shutil.copy(_DOCKER_DIR / "docker-compose.syntropic137.yaml", published_copy)

        # Override only image tags, container names, and ephemeral loopback ports
        # so the published compose's exact bind mounts (`create_host_path: false`)
        # are exercised untouched.
        override = install_dir / "override.yaml"
        override.write_text(
            f"""services:
  envoy-proxy:
    image: {sidecar_img}
    container_name: {project}-envoy
    restart: "no"
    ports:
      - "127.0.0.1::8081"
      - "127.0.0.1::9901"
  token-injector:
    image: {injector_img}
    container_name: {project}-injector
    restart: "no"
""",
            encoding="utf-8",
        )

        compose_cmd = [
            "docker",
            "compose",
            "-p",
            project,
            "-f",
            str(published_copy),
            "-f",
            str(override),
        ]
        try:
            # 1. Without tools-config/ and tools-secrets/, create_host_path: false must fail.
            missing_proc = subprocess.run(
                [*compose_cmd, "up", "-d", "envoy-proxy", "token-injector"],
                cwd=install_dir,
                capture_output=True,
                text=True,
                check=False,
                timeout=60,
            )
            assert missing_proc.returncode != 0, (
                "Published compose unexpectedly booted without tools-config/tools-secrets dirs"
            )
            assert not (install_dir / "tools-config").exists()
            assert not (install_dir / "tools-secrets").exists()

            # 2. Run predeploy_check.py helper to create empty dirs (0755 / 0700).
            sys.path.insert(0, str(_REPO_ROOT))
            from infra.scripts.predeploy_check import ensure_tool_directories

            cfg_dir, sec_dir = ensure_tool_directories(install_dir)
            assert cfg_dir.stat().st_mode & 0o777 == 0o755
            assert sec_dir.stat().st_mode & 0o777 == 0o700

            # 3. Now published compose boots cleanly with zero tools configured.
            subprocess.run(
                [*compose_cmd, "up", "-d", "envoy-proxy", "token-injector"],
                cwd=install_dir,
                check=True,
                capture_output=True,
                text=True,
                timeout=60,
            )
            envoy_ctr = f"{project}-envoy"
            proxy_port = _published_port(envoy_ctr, 8081)
            admin_port = _published_port(envoy_ctr, 9901)
            _wait_ready(envoy_ctr, admin_port)

            status_cfg, _, _ = _raw_http(
                admin_port,
                b"GET /config_dump HTTP/1.1\r\nHost: localhost\r\nConnection: close\r\n\r\n",
            )
            assert status_cfg == 404

            status_403, _, _ = _raw_http(
                proxy_port,
                b"GET / HTTP/1.1\r\nHost: attacker.example.com\r\nConnection: close\r\n\r\n",
            )
            assert status_403 == 403
        finally:
            subprocess.run(
                [*compose_cmd, "down", "-v", "--remove-orphans"],
                cwd=install_dir,
                capture_output=True,
                check=False,
                timeout=60,
            )


# ---------------------------------------------------------------------------
# 2. Agent invocation, header hygiene, and G1 bidirectional spoofing
# ---------------------------------------------------------------------------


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


def _over_the_brokers_socket(
    wire_stack: dict[str, object],
    url: str,
    *more: str,
    delivery: tuple[str, ...] = ("proxy-injected",),
) -> tuple[int, dict[str, str], str]:
    """As the user that the api runs as, who does not own the socket."""
    more += tuple(part for said in delivery for part in ("-H", f"X-Syn-Tools-Delivery: {said}"))
    ran = _docker(
        *("exec", "--user", "1000:1000", str(wire_stack["envoy_ctr"]), "curl", "-sS", "-i"),
        *("--max-time", "15", "--unix-socket", "/run/syn-tool-broker/broker.sock", *more, url),
    )
    # Text mode has made \n of every \r\n.
    head, _, body = ran.stdout.partition("\n\n")
    first, *lines = head.split("\n")
    headers = dict(line.lower().split(": ", 1) for line in lines if ": " in line)
    return int(first.split(" ")[1]), headers, body


def test_a_brokers_tool_is_only_on_its_socket(wire_stack: dict[str, object]) -> None:
    """ADR-080 D9: not on the workspaces' port, whatever a workspace says about itself."""
    status, headers, body = _over_the_brokers_socket(
        wire_stack,
        "http://job-only.tool.syn/v1/jobs/a%20b?q=c%2Fd",
        *("-H", "X-Syn-Tools-Listener: workspace"),
    )
    assert (status, "x-syn-tools-refused" in headers) == (200, False)
    echo = json.loads(body)
    assert echo["path"] == "/v1/jobs/a%20b?q=c%2Fd"
    assert echo["headers"]["authorization"] == [f"Bearer {_TOOL_SECRET}"]
    assert not [name for name in echo["headers"] if name.startswith("x-syn-")]

    port = int(str(wire_stack["envoy_proxy_port"]))
    upstream = int(str(wire_stack["upstream_host_port"]))
    before = _upstream_request_count(upstream)
    for listener in ("", "X-Syn-Tools-Listener: broker\r\n"):
        request = f"GET /v1/jobs HTTP/1.1\r\nHost: job-only.tool.syn\r\n{listener}"
        status, _, reply = _raw_http(port, f"{request}Connection: close\r\n\r\n".encode())
        assert (status, _TOOL_SECRET.encode() in reply) == (403, False)
    assert _upstream_request_count(upstream) == before


@pytest.mark.parametrize("delivery", [(), ("none",), ("proxy-injected", "proxy-injected")])
def test_a_contract_that_does_not_fit_the_connector_is_refused(
    wire_stack: dict[str, object], delivery: tuple[str, ...]
) -> None:
    upstream = int(str(wire_stack["upstream_host_port"]))
    before = _upstream_request_count(upstream)
    status, headers, _ = _over_the_brokers_socket(
        wire_stack, "http://job-only.tool.syn/v1/jobs", delivery=delivery
    )
    assert (status, headers.get("x-syn-tools-refused")) == (403, "1")
    assert _upstream_request_count(upstream) == before


def test_an_answer_without_a_length_gets_an_end(wire_stack: dict[str, object]) -> None:
    """The broker accepts only an answer that says where it ends (ADR-082 D7)."""
    url = "http://job-only.tool.syn/v1/jobs/no-length"
    status, headers, body = _over_the_brokers_socket(wire_stack, url)
    assert (status, headers.get("transfer-encoding")) == (200, "chunked")
    assert json.loads(body)["path"] == "/v1/jobs/no-length"


# Runs beside Envoy, and changes no byte. A socket in a container cannot be opened from outside on
# every machine that these tests run on.
_RELAY = """
import os, socket, threading
envoy = socket.socket(socket.AF_UNIX)
envoy.connect("/run/syn-tool-broker/broker.sock")
def up():
    while data := os.read(0, 65536):
        envoy.sendall(data)
threading.Thread(target=up, daemon=True).start()
with os.fdopen(1, "wb", buffering=0) as out:
    while data := envoy.recv(65536):
        while data:
            data = data[out.write(data):]
"""


# For the relay to end after the broker has its answer.
_RELAY_LIMIT_S = 15.0


class _Relay(threading.Thread):
    """Takes one connection to ``command``, and keeps what comes back as it is."""

    def __init__(self, server: socket.socket, command: list[str]) -> None:
        super().__init__(daemon=True)
        self._server, self._command = server, command
        self._process: subprocess.Popen[bytes] | None = None
        self._status: int | None = None
        self._problem: Exception | None = None
        self.raw = bytearray()

    def run(self) -> None:
        try:
            self._pass_on()
        except Exception as err:  # A thread would only print it.
            self._problem = err

    def _pass_on(self) -> None:
        here, _ = self._server.accept()
        with here, subprocess.Popen(self._command, stdin=here, stdout=subprocess.PIPE) as process:
            self._process = process
            assert process.stdout is not None
            while data := os.read(process.stdout.fileno(), 65536):
                self.raw += data
                here.sendall(data)
            self._status = process.wait()

    def finish(self) -> tuple[bool, int | None, Exception | None]:
        """If it ended in time, its exit status, and what went wrong here."""
        self.join(_RELAY_LIMIT_S)
        is_over = not self.is_alive()
        if not is_over and self._process is not None:
            self._process.kill()
            self.join(_RELAY_LIMIT_S)
        return is_over, self._status, self._problem


@pytest.mark.parametrize(
    ("ends", "head", "last"),
    [
        ("length", b"\r\ncontent-length: ", b"}"),
        ("chunked", b"\r\ntransfer-encoding: chunked\r\n", b"}\r\n0\r\n\r\n"),
        ("no-length", b"\r\ntransfer-encoding: chunked\r\n", b"}\r\n0\r\n\r\n"),
        ("no-content", b" 204 no content\r\n", b"\r\n\r\n"),
    ],
)
def test_the_broker_itself_reads_what_envoy_sends(
    wire_stack: dict[str, object], ends: str, head: bytes, last: bytes
) -> None:
    """With the code that a job uses. curl hides where an answer ends (ADR-082 D7)."""
    passes = {"class": "pass", "retry": "never"}
    contract = HttpContract.model_validate(
        {
            "id": "example.jobs",
            "version": "1.0.0",
            "implementation": {"version": "1.0.0"},
            "credential": {"ref": "job-only", "delivery": "proxy-injected"},
            "timeout_s": 30,
            "operations": [
                {
                    "name": "show",
                    "effects": "read-only",
                    "http": {"method": "GET", "path": "/v1/jobs/{ends}"},
                    "input": {
                        "type": "object",
                        "additionalProperties": False,
                        "required": ["ends"],
                        "properties": {"ends": {"type": "string", "pattern": "[a-z-]+"}},
                    },
                }
            ],
            "statuses": [{"status": 200, **passes}, {"status": 204, **passes}],
        }
    )
    # As the user that the api runs as, who does not own the socket.
    command = ["docker", "exec", "-i", "--user", "1000:1000", str(wire_stack["envoy_ctr"])]
    command += ["python3", "-c", _RELAY]
    # Not in tmp_path: the path of a socket has room for about 100 bytes.
    with (
        tempfile.TemporaryDirectory(dir="/tmp") as root,
        socket.socket(socket.AF_UNIX) as server,
    ):
        place = Path(root) / "s"
        server.bind(str(place))
        server.listen()
        relay = _Relay(server, command)
        relay.start()
        attempt = Attempt(time.monotonic())
        result = call_http(contract, "show", {"ends": ends}, place, nullcontext, attempt)
        ended = relay.finish()
    # Before anything else: what came through a broken relay shows nothing.
    assert ended == (True, 0, None), result
    raw = bytes(relay.raw)
    assert (result.outcome.value, result.retry.value) == ("pass", "never"), (result, raw)
    # Else this would not show what it is meant to show.
    assert head in raw.partition(b"\r\n\r\n")[0].lower() + b"\r\n"
    assert raw.endswith(last)
    if ends == "no-content":
        assert result.data == {}
        return
    body = result.data["body"]
    assert isinstance(body, dict)
    assert body["path"] == f"/v1/jobs/{ends}"


def test_no_service_can_say_that_envoy_refused(wire_stack: dict[str, object]) -> None:
    """The service of these tests says so in every answer."""
    status, headers, _ = _over_the_brokers_socket(wire_stack, "http://job-only.tool.syn/v1/jobs")
    assert (status, "x-syn-tools-refused" in headers) == (200, False)
    port = int(str(wire_stack["envoy_proxy_port"]))
    request = (
        "GET /v1/health HTTP/1.1\r\nHost: build-service.tool.syn\r\n"
        "X-Syn-Tools-Delivery: none\r\nConnection: close\r\n\r\n"
    )
    status, headers, reply = _raw_http(port, request.encode())
    assert (status, "x-syn-tools-refused" in {name.lower() for name in headers}) == (200, False)
    assert b"x-syn-tools-delivery" not in reply.lower()


def test_the_brokers_socket_has_nothing_else_and_marks_its_refusals(
    wire_stack: dict[str, object],
) -> None:
    """The broker takes no answer of Envoy itself for a word of the service."""
    upstream = int(str(wire_stack["upstream_host_port"]))
    before = _upstream_request_count(upstream)
    for url, method, expected in (
        ("http://build-service.tool.syn/v1/health", "GET", 403),
        ("http://envoy-proxy:8081/v1/messages", "GET", 403),
        ("http://job-only.tool.syn/v2", "GET", 404),
        ("http://job-only.tool.syn/v1/jobs", "DELETE", 405),
        # Envoy has a route for it, and token-injector has no credential.
        ("http://job-without-secret.tool.syn/v1/jobs", "GET", 403),
    ):
        status, headers, _ = _over_the_brokers_socket(wire_stack, url, "-X", method)
        assert (status, headers.get("x-syn-tools-refused")) == (expected, "1"), url
    assert _upstream_request_count(upstream) == before


def test_bidirectional_x_forwarded_host_spoofing_is_blocked(wire_stack: dict[str, object]) -> None:
    """G1: X-Forwarded-Host is stripped by Envoy and ignored across tool, Anthropic, and GitHub."""
    proxy_port = int(wire_stack["envoy_proxy_port"])  # type: ignore[arg-type]
    injector_ctr = str(wire_stack["injector_ctr"])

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

    # Direction B1: actual Anthropic route (envoy-proxy:8081) with X-Forwarded-Host: build-service.tool.syn.
    # Use a distinct marker path so we can verify token-injector authorized ONLY service=anthropic
    # (never tool=build-service) via real Envoy -> ext_authz.
    marker_anth = f"/v1/g1-anth-{secrets.token_hex(4)}"
    _raw_http(
        proxy_port,
        (
            f"GET {marker_anth} HTTP/1.1\r\n"
            "Host: envoy-proxy:8081\r\n"
            "X-Forwarded-Host: build-service.tool.syn\r\n"
            "Connection: close\r\n\r\n"
        ).encode(),
        timeout=3.0,
    )

    # Direction B2: actual GitHub route (api.github.com) with X-Forwarded-Host: build-service.tool.syn.
    marker_gh = f"/g1-gh-{secrets.token_hex(4)}"
    _raw_http(
        proxy_port,
        (
            f"GET {marker_gh} HTTP/1.1\r\n"
            "Host: api.github.com\r\n"
            "X-Forwarded-Host: build-service.tool.syn\r\n"
            "Connection: close\r\n\r\n"
        ).encode(),
        timeout=3.0,
    )

    logs = _docker("logs", injector_ctr).stderr
    assert f"Auth check: host=envoy-proxy path={marker_anth}" in logs
    assert f"Auth check: host=api.github.com path={marker_gh}" in logs
    assert f"host=build-service.tool.syn path={marker_anth}" not in logs
    assert f"host=build-service.tool.syn path={marker_gh}" not in logs
    # Verify neither secret ever appears in token-injector logs.
    assert _TOOL_SECRET not in logs
    assert _ANTHROPIC_SECRET not in logs

    # Direction B3: unknown host with X-Forwarded-Host: build-service.tool.syn -> 403.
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


# ---------------------------------------------------------------------------
# 3. Local 405/404/403, raw-wire smuggling, and staggered generation mismatch
# ---------------------------------------------------------------------------


def test_method_405_path_404_and_host_403_never_hit_upstream(wire_stack: dict[str, object]) -> None:
    """Disallowed method -> 405, disallowed path -> 404, unknown host -> 403 locally at Envoy."""
    proxy_port = int(wire_stack["envoy_proxy_port"])  # type: ignore[arg-type]
    upstream_port = int(wire_stack["upstream_host_port"])  # type: ignore[arg-type]
    before = _upstream_request_count(upstream_port)

    s405, _, _ = _raw_http(
        proxy_port,
        b"DELETE /v1/jobs HTTP/1.1\r\nHost: build-service.tool.syn\r\nConnection: close\r\n\r\n",
    )
    assert s405 == 405

    for bad_path in (b"/admin", b"/v1/jobs2", b"/v1/health-extra"):
        s404, _, _ = _raw_http(
            proxy_port,
            b"GET "
            + bad_path
            + b" HTTP/1.1\r\nHost: build-service.tool.syn\r\nConnection: close\r\n\r\n",
        )
        assert s404 == 404, f"expected 404 for {bad_path!r}"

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

    # 1. Duplicate/conflicting and duplicate/identical Host headers -> rejected (400 or 403)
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

    # 6. Absolute-URI vs Host mismatch -> rejected (400/403), never leaks tool secret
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

    injector_gen = hashlib.sha256((tools_dir_orig / "tools.json").read_bytes()).hexdigest()

    stale_ctr = f"syn-adr080-stale-{secrets.token_hex(4)}"
    with tempfile.TemporaryDirectory(prefix="syn-stale-") as tmp:
        stale_tools_dir = Path(tmp) / "tools-config"
        stale_tools_dir.mkdir(mode=0o755)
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


# ---------------------------------------------------------------------------
# 4. Timing bounds: max_stream_duration + request_headers_timeout
# ---------------------------------------------------------------------------


def test_max_stream_duration_terminates_slow_chunked_upload(wire_stack: dict[str, object]) -> None:
    """Slow chunked upload past timeout_seconds=2 is cut off by Envoy max_stream_duration."""
    proxy_port = int(wire_stack["envoy_proxy_port"])  # type: ignore[arg-type]
    start = time.monotonic()
    resp = b""
    with socket.create_connection(("127.0.0.1", proxy_port), timeout=6.0) as sock:
        sock.settimeout(0.25)
        sock.sendall(
            b"POST /v1/slow-upload HTTP/1.1\r\n"
            b"Host: fast-timeout.tool.syn\r\n"
            b"Transfer-Encoding: chunked\r\n"
            b"Connection: close\r\n\r\n"
        )
        terminated = False
        for _ in range(20):
            time.sleep(0.35)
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
    assert terminated, f"slow chunked upload was not terminated: {resp!r}"
    assert not resp.startswith(b"HTTP/1.1 200"), f"upload unexpectedly succeeded: {resp!r}"
    # Must survive initial chunks (not immediate error) and terminate around max_stream_duration=2s.
    assert 1.5 <= elapsed < 5.5, (
        f"max_stream_duration=2s fired outside expected window: {elapsed:.2f}s"
    )


def test_request_headers_timeout_terminates_slow_headers(wire_stack: dict[str, object]) -> None:
    """Envoy HCM request_headers_timeout (10s in envoy.base.json) terminates slowloris headers with 408."""
    proxy_port = int(wire_stack["envoy_proxy_port"])  # type: ignore[arg-type]
    start = time.monotonic()
    resp = b""
    with socket.create_connection(("127.0.0.1", proxy_port), timeout=15.0) as sock:
        sock.settimeout(0.2)
        sock.sendall(b"GET /v1/health HTTP/1.1\r\nHost: build-service.tool.syn\r\n")
        for i in range(16):
            time.sleep(0.8)
            try:
                sock.sendall(f"X-Slow-{i}: trickle\r\n".encode())
            except OSError:
                break
            try:
                chunk = sock.recv(4096)
                if chunk:
                    resp += chunk
                    break
                if chunk == b"":
                    break
            except TimeoutError:
                pass
    elapsed = time.monotonic() - start
    assert b"408 Request Timeout" in resp, f"expected explicit 408 Request Timeout, got {resp!r}"
    assert b"200 OK" not in resp
    assert 8.5 <= elapsed < 14.0, f"request_headers_timeout=10s fired at {elapsed:.2f}s"


# ---------------------------------------------------------------------------
# 5. TLS SAN verification: positive control + wrong-SAN negative control
# ---------------------------------------------------------------------------


def test_tls_san_verification_accepts_exact_match_and_rejects_mismatch(
    built_images: tuple[str, str],
) -> None:
    """match_typed_subject_alt_names allows matching SAN (200) and rejects wrong SAN (503, 0 hits)."""
    sidecar_img, _ = built_images
    suffix = secrets.token_hex(4)
    net_name = f"syn-adr080-tls-{suffix}"
    good_ctr = f"syn-adr080-tls-good-{suffix}"
    bad_ctr = f"syn-adr080-tls-bad-{suffix}"
    envoy_ctr = f"syn-adr080-tls-envoy-{suffix}"

    with tempfile.TemporaryDirectory(prefix="syn-tls-") as tmp:
        tmp_path = Path(tmp)
        ca_crt, good_crt, good_key = _generate_ca_and_leaf(tmp_path, "ca", "good.example.com")
        _, bad_crt, bad_key = _generate_ca_and_leaf(tmp_path, "ca", "wrong.example.com")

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
                            "name": "san-good",
                            "upstream": {
                                "class": "public_https",
                                "url": "https://good.example.com:8443",
                            },
                            "allowed_paths": ["/v1/check"],
                            "allowed_methods": ["GET"],
                            "timeout_seconds": 10,
                            "auth": {"type": "none"},
                        },
                        {
                            "name": "san-bad",
                            "upstream": {
                                "class": "public_https",
                                "url": "https://bad.example.com:8443",
                            },
                            "allowed_paths": ["/v1/check"],
                            "allowed_methods": ["GET"],
                            "timeout_seconds": 10,
                            "auth": {"type": "none"},
                        },
                    ],
                }
            ).encode("utf-8")
        )
        rendered = render_envoy.render_envoy_config(base, manifest, skip_dns_check=True)
        for cluster in rendered["static_resources"]["clusters"]:
            if cluster["name"] in ("tool_san-good", "tool_san-bad"):
                cluster["transport_socket"]["typed_config"]["common_tls_context"][
                    "validation_context"
                ]["trusted_ca"]["filename"] = "/tmp/test-ca.crt"
        rendered_path = tmp_path / "envoy.tls.json"
        rendered_path.write_text(json.dumps(rendered), encoding="utf-8")

        _docker("network", "create", net_name)
        try:
            # Positive control server: SAN == good.example.com
            _docker(
                "run",
                "-d",
                "--name",
                good_ctr,
                "--network",
                net_name,
                "--network-alias",
                "good.example.com",
                "-v",
                f"{tmp_path}:/certs:ro",
                "-p",
                "127.0.0.1::8444",
                "python:3.12-slim",
                "python",
                "-c",
                _MOCK_TLS_SERVER_SCRIPT,
                f"/certs/{good_crt.name}",
                f"/certs/{good_key.name}",
            )
            # Negative control server: same CA, alias bad.example.com, cert SAN == wrong.example.com
            _docker(
                "run",
                "-d",
                "--name",
                bad_ctr,
                "--network",
                net_name,
                "--network-alias",
                "bad.example.com",
                "-v",
                f"{tmp_path}:/certs:ro",
                "-p",
                "127.0.0.1::8444",
                "python:3.12-slim",
                "python",
                "-c",
                _MOCK_TLS_SERVER_SCRIPT,
                f"/certs/{bad_crt.name}",
                f"/certs/{bad_key.name}",
            )
            good_ctrl_port = _published_port(good_ctr, 8444)
            bad_ctrl_port = _published_port(bad_ctr, 8444)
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

            # Positive control MUST succeed (200) -> proves CA, TLS, DNS, and routing work.
            s_good, _, body_good = _raw_http(
                proxy_port,
                b"GET /v1/check HTTP/1.1\r\nHost: san-good.tool.syn\r\nConnection: close\r\n\r\n",
            )
            assert s_good == 200, f"positive TLS SAN control failed: {s_good} {body_good!r}"
            assert json.loads(body_good.decode()) == {"tls": "ok"}
            _, _, good_hits_body = _raw_http(
                good_ctrl_port, b"GET / HTTP/1.1\r\nHost: localhost\r\nConnection: close\r\n\r\n"
            )
            assert json.loads(good_hits_body.decode())["hits"] == 1

            # Negative control MUST fail TLS verification (503, 0 upstream hits, TLS error detail).
            s_bad, _, body_bad = _raw_http(
                proxy_port,
                b"GET /v1/check HTTP/1.1\r\nHost: san-bad.tool.syn\r\nConnection: close\r\n\r\n",
            )
            assert s_bad == 503, f"expected 503 on TLS SAN mismatch, got {s_bad}"
            assert b"CERTIFICATE_VERIFY_FAILED" in body_bad or b"TLS" in body_bad.upper(), (
                f"503 response did not report TLS verification failure: {body_bad!r}"
            )
            _, _, bad_hits_body = _raw_http(
                bad_ctrl_port, b"GET / HTTP/1.1\r\nHost: localhost\r\nConnection: close\r\n\r\n"
            )
            assert json.loads(bad_hits_body.decode())["hits"] == 0
        finally:
            _docker("rm", "-f", envoy_ctr, check=False)
            _docker("rm", "-f", bad_ctr, check=False)
            _docker("rm", "-f", good_ctr, check=False)
            _docker("network", "rm", net_name, check=False)


# ---------------------------------------------------------------------------
# 6. SSRF: startup DNS rejection + post-startup rebinding + egress firewall (D3/D7)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "forbidden_ip",
    ["169.254.169.254", "10.0.0.5", "100.64.0.10", "127.0.0.1"],
)
def test_public_https_startup_dns_rejects_non_public_ips_in_real_container(
    built_images: tuple[str, str], forbidden_ip: str
) -> None:
    """Real sidecar-proxy entrypoint fails closed when public_https resolves to private/IMDS/CGNAT."""
    sidecar_img, _ = built_images
    with tempfile.TemporaryDirectory(prefix="syn-ssrf-startup-") as tmp:
        tools_dir = Path(tmp) / "tools-config"
        tools_dir.mkdir(mode=0o755)
        (tools_dir / "tools.json").write_text(
            json.dumps(
                {
                    "version": 1,
                    "tools": [
                        {
                            "name": "ssrf-tool",
                            "upstream": {
                                "class": "public_https",
                                "url": "https://ssrf.example.com",
                            },
                            "allowed_paths": ["/v1/test"],
                            "allowed_methods": ["GET"],
                            "timeout_seconds": 10,
                            "auth": {"type": "none"},
                        }
                    ],
                }
            ),
            encoding="utf-8",
        )
        proc = _docker(
            "run",
            "--rm",
            "--add-host",
            f"ssrf.example.com:{forbidden_ip}",
            "-v",
            f"{tools_dir}:/etc/syn-tools:ro",
            sidecar_img,
            check=False,
        )
        assert proc.returncode != 0, (
            f"sidecar-proxy unexpectedly started for public_https -> {forbidden_ip}"
        )
        combined = proc.stdout + proc.stderr
        assert "non-public address" in combined, combined


def test_post_startup_dns_rebinding_blocked_by_egress_firewall_while_declared_tailscale_allowed(
    wire_stack: dict[str, object],
) -> None:
    """Controlled DNS rebinding to undeclared CGNAT/IMDS is blocked by ADR-080 D3 egress firewall."""
    octet3 = int(wire_stack["octet3"])  # type: ignore[arg-type]
    sidecar_img = str(wire_stack["sidecar_img"])
    injector_img = str(wire_stack["injector_img"])
    secrets_dir = Path(str(wire_stack["secrets_dir"]))

    suffix = secrets.token_hex(4)
    rb_octet = (octet3 + 2) % 250 or 12
    rb_net = f"syn-adr080-rebind-net-{suffix}"
    rb_subnet = f"100.64.{rb_octet}.0/24"
    declared_ip = f"100.64.{rb_octet}.10"
    rebind_injector_ip = f"100.64.{rb_octet}.20"
    dns_ip = f"100.64.{rb_octet}.53"
    forbidden_ip = f"100.64.{rb_octet}.99"

    declared_ctr = f"syn-adr080-decl-{suffix}"
    dns_ctr = f"syn-adr080-dns-{suffix}"
    forbidden_ctr = f"syn-adr080-forbid-{suffix}"
    rebind_injector_ctr = f"syn-adr080-rebind-inj-{suffix}"
    rebind_envoy_ctr = f"syn-adr080-rebind-envoy-{suffix}"

    with tempfile.TemporaryDirectory(prefix="syn-rebind-") as tmp:
        tmp_path = Path(tmp)
        tools_dir = tmp_path / "tools-config"
        tools_dir.mkdir(mode=0o755)
        tools_payload = {
            "version": 1,
            "tools": [
                {
                    "name": "build-service",
                    "upstream": {"class": "tailscale_http", "url": f"http://{declared_ip}:7878"},
                    "allowed_paths": ["/v1/health"],
                    "allowed_methods": ["GET"],
                    "timeout_seconds": 10,
                    "auth": {"type": "bearer", "secret_file": "build-service"},
                },
                {
                    "name": "rebind-tool",
                    "upstream": {"class": "public_https", "url": "https://rebind.example.com:7878"},
                    "allowed_paths": ["/v1/probe"],
                    "allowed_methods": ["GET"],
                    "timeout_seconds": 5,
                    "auth": {"type": "none"},
                },
            ],
        }
        (tools_dir / "tools.json").write_text(json.dumps(tools_payload), encoding="utf-8")

        created: list[str] = []
        _docker("network", "create", "--driver", "bridge", "--subnet", rb_subnet, rb_net)
        try:
            # 1. Declared tailscale_http upstream at .10 (MUST remain reachable)
            _docker(
                "run",
                "-d",
                "--name",
                declared_ctr,
                "--network",
                rb_net,
                "--ip",
                declared_ip,
                "python:3.12-slim",
                "python",
                "-c",
                _MOCK_UPSTREAM_SCRIPT,
            )
            created.append(declared_ctr)

            # 2. Undeclared CGNAT listener at .99 (MUST never receive rebound traffic)
            _docker(
                "run",
                "-d",
                "--name",
                forbidden_ctr,
                "--network",
                rb_net,
                "--ip",
                forbidden_ip,
                "-p",
                "127.0.0.1::7878",
                "python:3.12-slim",
                "python",
                "-c",
                _MOCK_UPSTREAM_SCRIPT,
            )
            created.append(forbidden_ctr)
            forbidden_host_port = _published_port(forbidden_ctr, 7878)

            # 3. Controlled DNS server: starts with public IP 93.184.216.34 for rebind.example.com
            initial_records = {
                "rebind.example.com": "93.184.216.34",
                "token-injector": rebind_injector_ip,
            }
            _docker(
                "run",
                "-d",
                "--name",
                dns_ctr,
                "--network",
                rb_net,
                "--ip",
                dns_ip,
                "-p",
                "127.0.0.1::8053",
                "python:3.12-slim",
                "python",
                "-c",
                _MOCK_DNS_SERVER_SCRIPT,
                json.dumps(initial_records),
            )
            created.append(dns_ctr)
            dns_ctrl_port = _published_port(dns_ctr, 8053)

            # 4. Dedicated token-injector loaded with the exact same tools.json generation
            _docker(
                "run",
                "-d",
                "--name",
                rebind_injector_ctr,
                "--network",
                rb_net,
                "--ip",
                rebind_injector_ip,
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
            created.append(rebind_injector_ctr)
            time.sleep(0.6)

            # 5. Real sidecar-proxy with controlled DNS (NO --skip-dns-check): startup passes!
            _docker(
                "run",
                "-d",
                "--name",
                rebind_envoy_ctr,
                "--network",
                rb_net,
                "--dns",
                dns_ip,
                "-v",
                f"{tools_dir}:/etc/syn-tools:ro",
                "-p",
                "127.0.0.1::8081",
                "-p",
                "127.0.0.1::9901",
                sidecar_img,
            )
            created.append(rebind_envoy_ctr)
            proxy_port = _published_port(rebind_envoy_ctr, 8081)
            admin_port = _published_port(rebind_envoy_ctr, 9901)
            _wait_ready(rebind_envoy_ctr, admin_port)

            # 6. Apply ADR-080 D3 connection-time egress firewall inside envoy's network namespace.
            fw_script = (
                "iptables -A OUTPUT -o lo -j ACCEPT && "
                "iptables -A OUTPUT -m conntrack --ctstate ESTABLISHED,RELATED -j ACCEPT && "
                f"iptables -A OUTPUT -p udp -d {dns_ip} --dport 53 -j ACCEPT && "
                f"iptables -A OUTPUT -p tcp -d {rebind_injector_ip} --dport 9002 -j ACCEPT && "
                f"iptables -A OUTPUT -p tcp -d {declared_ip} --dport 7878 -j ACCEPT && "
                "for cidr in 10.0.0.0/8 172.16.0.0/12 192.168.0.0/16 "
                "169.254.0.0/16 100.64.0.0/10 0.0.0.0/8; do "
                "  iptables -A OUTPUT -m conntrack --ctstate NEW -d $cidr -j REJECT --reject-with icmp-net-prohibited; "
                "done"
            )
            _docker(
                "run",
                "--rm",
                "--network",
                f"container:{rebind_envoy_ctr}",
                "--cap-add",
                "NET_ADMIN",
                _IPTABLES_IMAGE,
                "sh",
                "-c",
                fw_script,
            )

            # 7. Flip controlled DNS to rebind rebind.example.com -> undeclared CGNAT .99
            rebind_body = json.dumps({"rebind.example.com": forbidden_ip}).encode()
            status_flip, _, _ = _raw_http(
                dns_ctrl_port,
                (
                    b"POST / HTTP/1.1\r\nHost: localhost\r\n"
                    + f"Content-Length: {len(rebind_body)}\r\n".encode()
                    + b"Connection: close\r\n\r\n"
                    + rebind_body
                ),
            )
            assert status_flip == 200
            # Wait past Envoy's default LOGICAL_DNS 5s dns_refresh_rate so Envoy re-resolves to .99.
            time.sleep(5.5)

            # Rebound public_https tool MUST fail (503/504) and NEVER reach undeclared .99!
            s_rebind, _, _ = _raw_http(
                proxy_port,
                b"GET /v1/probe HTTP/1.1\r\nHost: rebind-tool.tool.syn\r\nConnection: close\r\n\r\n",
                timeout=10.0,
            )
            assert s_rebind in (503, 504), (
                f"expected 503/504 on rebound CGNAT egress, got {s_rebind}"
            )
            assert _upstream_request_count(forbidden_host_port) == 0

            # Confirm iptables actually rejected packets to 100.64.0.0/10 (proves Envoy hit the rule).
            counters = _docker(
                "run",
                "--rm",
                "--network",
                f"container:{rebind_envoy_ctr}",
                "--cap-add",
                "NET_ADMIN",
                _IPTABLES_IMAGE,
                "iptables",
                "-L",
                "OUTPUT",
                "-v",
                "-n",
            ).stdout
            cgnat_lines = [line for line in counters.splitlines() if "100.64.0.0/10" in line]
            assert cgnat_lines and int(cgnat_lines[0].split()[0]) > 0, (
                f"expected >0 rejected packets on 100.64.0.0/10 rule:\n{counters}"
            )

            # Direct egress probes from envoy netns to IMDS and undeclared CGNAT MUST fail!
            for blocked_url in (
                "http://169.254.169.254/latest/meta-data/",
                f"http://{forbidden_ip}:7878/v1/probe",
            ):
                probe = _docker(
                    "exec",
                    rebind_envoy_ctr,
                    "curl",
                    "-sf",
                    "--connect-timeout",
                    "2",
                    blocked_url,
                    check=False,
                )
                assert probe.returncode != 0, f"egress firewall failed to block {blocked_url}"
            assert _upstream_request_count(forbidden_host_port) == 0

            # Declared tailscale_http endpoint MUST still succeed (200) with injected Bearer token!
            s_ok, _, body_ok = _raw_http(
                proxy_port,
                b"GET /v1/health HTTP/1.1\r\nHost: build-service.tool.syn\r\nConnection: close\r\n\r\n",
            )
            assert s_ok == 200
            assert json.loads(body_ok.decode())["headers"]["authorization"] == [
                f"Bearer {_TOOL_SECRET}"
            ]
        finally:
            for ctr in reversed(created):
                _docker("rm", "-f", ctr, check=False)
            _docker("network", "rm", rb_net, check=False)


# ---------------------------------------------------------------------------
# 7. ADR-072 platform route regression (SYN_PLATFORM_ACCESS_ENABLED false/true)
# ---------------------------------------------------------------------------


def test_platform_access_switch_false_and_true(wire_stack: dict[str, object]) -> None:
    """Regression: SYN_PLATFORM_ACCESS_ENABLED=false blocks, =true forwards with ingress header."""
    proxy_port_off = int(wire_stack["envoy_proxy_port"])  # type: ignore[arg-type]
    status_off, _, _ = _raw_http(
        proxy_port_off,
        b"GET /syn-platform/health HTTP/1.1\r\nHost: envoy-proxy:8081\r\nConnection: close\r\n\r\n",
    )
    assert status_off == 404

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


# ---------------------------------------------------------------------------
# 8. Worst-case 32-tool / 1,024-path concurrent authenticated RSS check (D7)
# ---------------------------------------------------------------------------


def test_worst_case_32_tools_1024_paths_concurrent_forwarding_and_rss(
    wire_stack: dict[str, object],
) -> None:
    """Max-scale manifest (32 tools x 32 paths) forwards concurrently under 80 MiB limit."""
    sidecar_img = str(wire_stack["sidecar_img"])
    injector_img = str(wire_stack["injector_img"])
    upstream_ip = str(wire_stack["upstream_ip"])
    secrets_dir = Path(str(wire_stack["secrets_dir"]))
    octet3 = int(wire_stack["octet3"])  # type: ignore[arg-type]

    suffix = secrets.token_hex(4)
    net_name = f"syn-adr080-max-{suffix}"
    max_subnet = f"100.64.{(octet3 + 1) % 250 or 10}.0/24"
    max_up_ip = f"100.64.{(octet3 + 1) % 250 or 10}.10"
    up_ctr = f"syn-adr080-max-up-{suffix}"
    inj_ctr = f"syn-adr080-max-inj-{suffix}"
    envoy_ctr = f"syn-adr080-max-envoy-{suffix}"

    with tempfile.TemporaryDirectory(prefix="syn-maxscale-") as tmp:
        tools_dir = Path(tmp) / "tools-config"
        tools_dir.mkdir(mode=0o755)
        tools = [
            {
                "name": f"tool-{i:02d}",
                "upstream": {"class": "tailscale_http", "url": f"http://{max_up_ip}:7878"},
                "allowed_paths": [f"/v1/res-{j:02d}" for j in range(32)],
                "allowed_methods": ["GET", "POST", "PUT", "DELETE"],
                "timeout_seconds": 30,
                "auth": {"type": "bearer", "secret_file": "build-service"},
            }
            for i in range(32)
        ]
        (tools_dir / "tools.json").write_text(
            json.dumps({"version": 1, "tools": tools}), encoding="utf-8"
        )
        del upstream_ip  # isolated subnet uses max_up_ip

        _docker("network", "create", "--driver", "bridge", "--subnet", max_subnet, net_name)
        try:
            _docker(
                "run",
                "-d",
                "--name",
                up_ctr,
                "--network",
                net_name,
                "--ip",
                max_up_ip,
                "python:3.12-slim",
                "python",
                "-c",
                _MOCK_UPSTREAM_SCRIPT,
            )
            _docker(
                "run",
                "-d",
                "--name",
                inj_ctr,
                "--network",
                net_name,
                "--network-alias",
                "token-injector",
                "-v",
                f"{tools_dir}:/etc/syn-tools:ro",
                "-v",
                f"{secrets_dir}:/run/syn-tool-secrets:ro",
                injector_img,
            )
            time.sleep(0.7)

            _docker(
                "run",
                "-d",
                "--name",
                envoy_ctr,
                "--network",
                net_name,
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
            proxy_port = _published_port(envoy_ctr, 8081)
            admin_port = _published_port(envoy_ctr, 9901)
            _wait_ready(envoy_ctr, admin_port)

            # Concurrently forward authenticated requests across all 32 tools (ext_authz + upstream).
            def _call_tool(idx: int) -> None:
                status, _, body = _raw_http(
                    proxy_port,
                    (
                        f"GET /v1/res-{idx:02d}/item HTTP/1.1\r\n"
                        f"Host: tool-{idx:02d}.tool.syn\r\n"
                        "Connection: close\r\n\r\n"
                    ).encode(),
                    timeout=10.0,
                )
                assert status == 200, f"tool-{idx:02d} returned {status}: {body!r}"
                assert json.loads(body.decode())["headers"]["authorization"] == [
                    f"Bearer {_TOOL_SECRET}"
                ]

            with concurrent.futures.ThreadPoolExecutor(max_workers=16) as pool:
                list(pool.map(_call_tool, range(32)))

            mem_usage = _docker(
                "stats", "--no-stream", "--format", "{{.MemUsage}}", envoy_ctr
            ).stdout.strip()
            used_mib = _parse_mem_mib(mem_usage)
            print(
                f"\n[ADR-080 D7] 32-tool / 1,024-path concurrent authenticated Envoy RSS: {mem_usage} ({used_mib:.2f} MiB)"
            )
            oom = _docker("inspect", "-f", "{{.State.OOMKilled}}", envoy_ctr).stdout.strip()
            assert oom == "false", f"Envoy OOM-killed at 32 tools / 1,024 paths ({mem_usage})"
            assert used_mib < 70.0, (
                f"Envoy RSS ({used_mib:.2f} MiB) leaves <10 MiB headroom under 80m ENVOY_MEMORY_LIMIT"
            )
        finally:
            _docker("rm", "-f", envoy_ctr, check=False)
            _docker("rm", "-f", inj_ctr, check=False)
            _docker("rm", "-f", up_ctr, check=False)
            _docker("network", "rm", net_name, check=False)
