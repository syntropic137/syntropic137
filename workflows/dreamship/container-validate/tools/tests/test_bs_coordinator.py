"""Unit tests for the build-service coordinator HTTP client and connector defaults."""

from __future__ import annotations

import http.server
import importlib.util
import sys
import threading
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING

import pytest

if TYPE_CHECKING:
    from collections.abc import Iterator
    from types import ModuleType

pytestmark = pytest.mark.unit

_TOOLS = Path(__file__).resolve().parents[1]


def _load(name: str) -> ModuleType:
    spec = importlib.util.spec_from_file_location(name, _TOOLS / f"{name}.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


contract = _load("bs_contract")
coord = _load("bs_coordinator")


@dataclass
class _FakeServer:
    status: int = 200
    body: bytes = b'{"cancelled":1}'
    requests: list[tuple[str, str, str | None, str | None, str | None]] = field(
        default_factory=list
    )


@pytest.fixture
def server() -> Iterator[tuple[_FakeServer, int]]:
    fake = _FakeServer()

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_DELETE(self) -> None:
            h = self.headers
            fake.requests.append(
                ("DELETE", self.path, h.get("Host"), h.get("Authorization"), h.get("X-Syn-Run"))
            )
            self.send_response(fake.status)
            self.end_headers()
            self.wfile.write(fake.body)

        def log_message(self, format: str, *args: object) -> None:
            return

    httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    port = httpd.server_address[1]
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    try:
        yield fake, port
    finally:
        httpd.shutdown()
        httpd.server_close()


def test_with_connector_defaults_applies_when_unconfigured_and_preserves_explicit(
    tmp_path: Path,
) -> None:
    env = coord.with_connector_defaults({"PATH": "/usr/bin"}, tmp_path)
    assert env["BS_COORDINATOR"] == "http://envoy-proxy:8081"
    assert env["BS_HOST"] == "build-service.tool.syn"
    assert env["BS_AUTH"] == "proxy"

    explicit = coord.with_connector_defaults({"BS_COORDINATOR": "http://127.0.0.1:9"}, tmp_path)
    assert explicit == {"BS_COORDINATOR": "http://127.0.0.1:9"}

    cfg = tmp_path / ".config" / "bs"
    cfg.mkdir(parents=True)
    (cfg / "coordinator").write_text("http://custom:8080\n")
    assert "BS_COORDINATOR" not in coord.with_connector_defaults({}, tmp_path)


def test_from_env_reads_settings_files_token_and_proxy_mode(tmp_path: Path) -> None:
    cfg = tmp_path / ".config" / "bs"
    cfg.mkdir(parents=True)
    (cfg / "coordinator").write_text("127.0.0.1:8081\n")
    (cfg / "host").write_text("bs.internal\n")
    (cfg / "token").write_text("secret-tok\n")

    c = coord.Coordinator.from_env({}, tmp_path)
    assert (c.host, c.port, c.host_header, c.bearer) == (
        "127.0.0.1",
        8081,
        "bs.internal",
        "secret-tok",
    )
    assert c.base_uri == "http://bs.internal"

    proxy_c = coord.Coordinator.from_env({"BS_AUTH": "proxy"}, tmp_path)
    assert proxy_c.bearer is None

    with pytest.raises(contract.RefusedArgs):
        coord.Coordinator.from_env({"BS_COORDINATOR": "http://127.0.0.1:notaport"}, tmp_path)
    with pytest.raises(contract.RefusedArgs):
        coord.Coordinator.from_env({}, tmp_path / "empty")


@pytest.mark.parametrize(
    ("status", "expected"),
    [
        (200, coord.RemoteCancel.CANCELLED),
        (204, coord.RemoteCancel.CANCELLED),
        (409, coord.RemoteCancel.REMOTE_STILL_RUNNING),
        (404, coord.RemoteCancel.NOT_FOUND),
        (500, coord.RemoteCancel.FAILED),
    ],
)
def test_cancel_maps_http_status_and_sends_headers(
    server: tuple[_FakeServer, int], status: int, expected: object
) -> None:
    fake, port = server
    fake.status = status
    c = coord.Coordinator("127.0.0.1", port, "bs.tool.syn", "tok1")
    outcome, _ = c.cancel("abc123")
    assert outcome is expected
    assert fake.requests == [("DELETE", "/v1/jobs/abc123", "bs.tool.syn", "Bearer tok1", None)]


@pytest.mark.parametrize(
    ("status", "body", "expected"),
    [
        (200, b'{"cancelled":2}', coord.RemoteCancel.CANCELLED),
        (200, b'{"cancelled":0}', coord.RemoteCancel.NO_JOB),
        (405, b"method not allowed", coord.RemoteCancel.NO_JOB),
        (503, b"busy", coord.RemoteCancel.FAILED),
    ],
)
def test_cancel_run_maps_status_and_cancelled_count(
    server: tuple[_FakeServer, int], status: int, body: bytes, expected: object
) -> None:
    fake, port = server
    fake.status = status
    fake.body = body
    c = coord.Coordinator("127.0.0.1", port, None, None)
    outcome, _ = c.cancel_run("syn:exec-1")
    assert outcome is expected
    assert fake.requests == [("DELETE", "/v1/jobs", f"127.0.0.1:{port}", None, "syn:exec-1")]


def test_cancel_network_error_returns_failed() -> None:
    c = coord.Coordinator("127.0.0.1", 1, None, None)
    outcome, detail = c.cancel("job1", timeout_s=0.5)
    assert outcome is coord.RemoteCancel.FAILED
    assert detail.startswith("HTTP 0:")
