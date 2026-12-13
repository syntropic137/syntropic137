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
    body: bytes = b'{"cancelled": 1}'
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
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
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
    assert env["BS_AUTH"] == "proxy"
    assert coord.with_connector_defaults({"BS_COORDINATOR": "http://127.0.0.1:9"}, tmp_path) == {
        "BS_COORDINATOR": "http://127.0.0.1:9"
    }
    cfg = tmp_path / ".config" / "bs"
    cfg.mkdir(parents=True)
    (cfg / "coordinator").write_text("http://custom:8080\n")
    assert "BS_COORDINATOR" not in coord.with_connector_defaults({}, tmp_path)


def test_from_env_scheme_ipv6_token_file_and_auth_validation(tmp_path: Path) -> None:
    cfg = tmp_path / ".config" / "bs"
    cfg.mkdir(parents=True)
    (cfg / "coordinator").write_text("https://[::1]\n")
    (cfg / "token").write_text("cfg-tok\n")
    c = coord.Coordinator.from_env({}, tmp_path)
    assert (c.scheme, c.host, c.port, c.bearer) == ("https", "::1", 443, "cfg-tok")
    assert c.base_uri == "https://[::1]:443"

    alt_tok = tmp_path / "alt.tok"
    alt_tok.write_text("env-tok\n")
    c2 = coord.Coordinator.from_env({"BS_TOKEN_FILE": str(alt_tok)}, tmp_path)
    assert c2.bearer == "env-tok"

    assert coord.Coordinator.from_env({"BS_AUTH": "proxy"}, tmp_path).bearer is None
    empty_tok = tmp_path / "empty.tok"
    empty_tok.write_text("  \n")

    for bad_env in (
        {"BS_COORDINATOR": "ftp://127.0.0.1:8081", "BS_AUTH": "proxy"},
        {"BS_COORDINATOR": "http://127.0.0.1:0", "BS_AUTH": "proxy"},
        {"BS_COORDINATOR": "http://127.0.0.1:notaport", "BS_AUTH": "proxy"},
        {"BS_AUTH": "bogus"},
        {"BS_TOKEN_FILE": str(tmp_path / "missing-token")},
        {"BS_TOKEN_FILE": str(empty_tok)},
    ):
        with pytest.raises(contract.RefusedArgs):
            coord.Coordinator.from_env(bad_env, tmp_path)


@pytest.mark.parametrize(
    ("status", "body", "expected"),
    [
        (200, b"{}", coord.RemoteCancel.CANCELLED),
        (204, b"", coord.RemoteCancel.CANCELLED),
        (
            409,
            b"job is running: only a queued job can be cancelled",
            coord.RemoteCancel.REMOTE_STILL_RUNNING,
        ),
        (409, b"conflict", coord.RemoteCancel.REMOTE_STILL_RUNNING),
        (409, b"job is done: only a queued job can be cancelled", coord.RemoteCancel.NOT_NEEDED),
        (409, b"job is failed: only a queued job can be cancelled", coord.RemoteCancel.NOT_NEEDED),
        (409, b'{"state":"failed"}', coord.RemoteCancel.NOT_NEEDED),
        (404, b"not found", coord.RemoteCancel.NOT_FOUND),
        (500, b"boom", coord.RemoteCancel.FAILED),
    ],
)
def test_cancel_maps_http_status_and_terminal_409(
    server: tuple[_FakeServer, int], status: int, body: bytes, expected: object
) -> None:
    fake, port = server
    fake.status, fake.body = status, body
    c = coord.Coordinator("127.0.0.1", port, "bs.tool.syn", "tok1")
    outcome, _ = c.cancel("abc123")
    assert outcome is expected
    assert fake.requests == [("DELETE", "/v1/jobs/abc123", "bs.tool.syn", "Bearer tok1", None)]


@pytest.mark.parametrize(
    ("status", "body", "expected"),
    [
        (200, b'{"cancelled": 2}', coord.RemoteCancel.CANCELLED),
        (200, b'{"pad":"' + b"x" * 600 + b'","cancelled": 1}', coord.RemoteCancel.CANCELLED),
        (200, b'{"cancelled": 0}', coord.RemoteCancel.NO_JOB),
        (200, b"", coord.RemoteCancel.FAILED),
        (200, b"{}", coord.RemoteCancel.FAILED),
        (200, b'{"cancelled": true}', coord.RemoteCancel.FAILED),
        (200, b'{"cancelled": "1"}', coord.RemoteCancel.FAILED),
        (200, b'{"cancelled": 1.5}', coord.RemoteCancel.FAILED),
        (200, b'{"cancelled": -1}', coord.RemoteCancel.FAILED),
        (200, b"{not-json", coord.RemoteCancel.FAILED),
        (400, b"bad tag", coord.RemoteCancel.FAILED),
        (405, b"method not allowed", coord.RemoteCancel.NO_JOB),
        (503, b"busy", coord.RemoteCancel.FAILED),
    ],
)
def test_cancel_run_parses_json_count_and_fails_400(
    server: tuple[_FakeServer, int], status: int, body: bytes, expected: object
) -> None:
    fake, port = server
    fake.status, fake.body = status, body
    c = coord.Coordinator("127.0.0.1", port, None, None)
    outcome, _ = c.cancel_run("syn:exec-1")
    assert outcome is expected
    assert fake.requests == [("DELETE", "/v1/jobs", f"127.0.0.1:{port}", None, "syn:exec-1")]


def test_https_ipv6_host_header_and_network_error_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen: list[tuple[str, int, str]] = []

    class _FakeHTTPS:
        def __init__(self, host: str, port: int, timeout: float = 15.0) -> None:
            self.host, self.port = host, port

        def request(self, _m: str, _p: str, headers: dict[str, str]) -> None:
            seen.append((self.host, self.port, headers["Host"]))
            raise OSError("refused")

        def close(self) -> None:
            return

    monkeypatch.setattr(coord.http.client, "HTTPSConnection", _FakeHTTPS)
    c = coord.Coordinator("::1", 8443, None, "tok", scheme="https")
    outcome, detail = c.cancel("job1", timeout_s=0.5)
    assert seen == [("::1", 8443, "[::1]:8443")]
    assert outcome is coord.RemoteCancel.FAILED and detail.startswith("HTTP 0:")
