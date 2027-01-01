"""Token Injector Service for Envoy ext_authz HTTP mode (ISS-43, ADR-080).

This service runs alongside the Envoy proxy and:
1. Receives HTTP ext_authz check requests from Envoy on port 9002
2. Authorizes strictly on the ``Host`` header (never ``X-Forwarded-Host``; G1)
3. Enforces generation parity (``x-syn-tools-generation``), allowed methods,
   and normalized path boundaries for external tool routes (``*.tool.syn``)
4. Loads external tool secrets exclusively from regular files under
   ``/run/syn-tool-secrets/`` using ``syn_tools_schema.py`` (fail-closed 403)
5. Runs with bounded worker concurrency and an absolute request-header deadline
6. Never puts a plan login into a request. Claude Code holds that login itself, and the
   request passes with it unchanged, or is refused if it has another one (ADR-024)

Note: GitHub hosts are passthrough. The token injector does NOT handle
GitHub auth. Agents hold a repo-scoped installation token that the setup
phase writes to ~/.git-credentials (git) and ~/.config/gh/hosts.yml (gh;
never $GITHUB_TOKEN). The platform rewrites both every 40 minutes while the
agent runs and revokes every token it issued at teardown. Moving GitHub
auth behind a per-workspace credential sidecar is TODO(#725), Tier 1.

Environment:
    CLAUDE_CODE_OAUTH_TOKEN: Plan login of Claude Code. Only compared, never injected
    ANTHROPIC_API_KEY: Anthropic API key (injected when CLAUDE_CODE_OAUTH_TOKEN not set)
    SYN_TOOLS_CONFIG_PATH: Path to tools.json (default: /etc/syn-tools/tools.json)
    SYN_TOOLS_SECRETS_DIR: Directory containing tool secret files
        (default: /run/syn-tool-secrets)
"""

from __future__ import annotations

import email.parser
import hashlib
import hmac
import http.client
import io
import logging
import os
import re
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import TYPE_CHECKING

# Support both in-container layout (/app/syn_tools_schema.py) and repo layout
# (docker/syn_tools_schema.py imported from docker/token-injector/).
_HERE = Path(__file__).resolve().parent
for _candidate in (_HERE, _HERE.parent):
    if (_candidate / "syn_tools_schema.py").is_file() and str(_candidate) not in sys.path:
        sys.path.insert(0, str(_candidate))
        break

from syn_tools_schema import (  # noqa: E402
    ABSENT_GENERATION,
    DEFAULT_SECRETS_DIR,
    DEFAULT_TOOLS_JSON_PATH,
    GENERATION_HEADER,
    TOOL_HOST_SUFFIX,
    SecretLoadError,
    ToolConfig,
    ToolsManifest,
    format_auth_header_value,
    has_control_chars,
    load_tool_secret,
    load_tools_manifest,
    path_matches_allowed_prefix,
)

if TYPE_CHECKING:
    import socket
    from collections.abc import Callable, Mapping
    from email.message import Message

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
logger = logging.getLogger(__name__)

PORT = 9002
DEFAULT_MAX_WORKERS = 32
DEFAULT_MAX_QUEUED = 32
DEFAULT_HEADER_DEADLINE_SECONDS = 5.0
DEFAULT_SOCKET_TIMEOUT_SECONDS = 5.0
MAX_REQUEST_LINE_BYTES = 8_192
MAX_HEADER_LINES = 100
MAX_HEADER_LINE_BYTES = 8_192
MAX_TOTAL_HEADER_BYTES = 65_536

_PORT_RE = re.compile(r"^[1-9][0-9]{0,4}$")

# ---------------------------------------------------------------------------
# Credential registry and external tool state
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class ServiceEntry:
    service_name: str
    header_name: str
    header_value: str

    def __repr__(self) -> str:
        return (
            f"ServiceEntry(service_name={self.service_name!r}, "
            f"header_name={self.header_name!r}, header_value=<redacted>)"
        )


@dataclass(frozen=True, slots=True)
class PlanLogin:
    """The login of a coding plan, which only the provider's own CLI may send.

    Kept as a digest, so that no log or header can get it from here by mistake. The login itself
    is still in the environment of this service.
    """

    digest: bytes
    service_name: str = "anthropic-plan"

    @classmethod
    def of(cls, token: str) -> PlanLogin:
        return cls(hashlib.sha256(f"Bearer {token}".encode()).digest())

    def is_in(self, headers: Message) -> bool:
        """Whether a request has this login, and no other one next to it."""
        given = headers.get_all("authorization") or []
        # Compared as one value, so a second one can never be the right one either.
        found = hashlib.sha256(",".join(given).encode("utf-8", "replace")).digest()
        return hmac.compare_digest(found, self.digest) and "x-api-key" not in headers


@dataclass(frozen=True, slots=True)
class LoadedToolEntry:
    config: ToolConfig
    inject_headers: dict[str, str]
    unavailable_reason: str | None = None

    def __repr__(self) -> str:
        return (
            f"LoadedToolEntry(name={self.config.name!r}, "
            f"header_keys={sorted(self.inject_headers)!r}, "
            f"unavailable_reason={self.unavailable_reason!r})"
        )


@dataclass(frozen=True, slots=True)
class InjectorState:
    anthropic_registry: dict[str, ServiceEntry | PlanLogin]
    tools_manifest: ToolsManifest
    tools_by_host: dict[str, LoadedToolEntry]

    @property
    def tools_generation_sha256(self) -> str:
        return self.tools_manifest.generation_sha256


_ANTHROPIC_HOSTS = (
    "api.anthropic.com",
    "claude.ai",
    # When agents use ANTHROPIC_BASE_URL=http://envoy-proxy:8081,
    # requests arrive with Host: envoy-proxy (ISS-43).
    "envoy-proxy",
)

# Passthrough hosts — allowed but no credential injection
PASSTHROUGH_HOSTS: frozenset[str] = frozenset(
    {
        # GitHub — agents get installation tokens during setup phase
        "api.github.com",
        "github.com",
        "raw.githubusercontent.com",
        # Package registries
        "pypi.org",
        "files.pythonhosted.org",
        "registry.npmjs.org",
    }
)


def _sanitize_log(value: str, max_len: int = 128) -> str:
    cleaned = "".join("?" if (ord(ch) < 0x20 or ord(ch) == 0x7F) else ch for ch in value)
    if len(cleaned) > max_len:
        return f"{cleaned[:max_len]}..."
    return cleaned


def _build_anthropic_entry(
    env: Mapping[str, str] | None = None,
) -> ServiceEntry | PlanLogin | None:
    """Resolve the Anthropic credential, preferring the plan login over the API key.

    The agent environment has the same order (``agent_env.build_agent_env``). With another one
    here, a run on a plan would be billed to the API key. For the same reason a plan login that
    cannot be used is an error, and never replaced by the key.
    """
    source = os.environ if env is None else env
    api_key = source.get("ANTHROPIC_API_KEY", "").strip()
    configured_login = source.get("CLAUDE_CODE_OAUTH_TOKEN", "")
    if configured_login:
        oauth_token = configured_login.strip()
        if not oauth_token or has_control_chars(oauth_token):
            logger.error(
                "CLAUDE_CODE_OAUTH_TOKEN is blank or contains disallowed control characters; "
                "ignoring"
            )
            return None
        if api_key:
            logger.warning(
                "Both CLAUDE_CODE_OAUTH_TOKEN and ANTHROPIC_API_KEY are set. "
                "Using CLAUDE_CODE_OAUTH_TOKEN."
            )
        return PlanLogin.of(oauth_token)

    if api_key:
        if has_control_chars(api_key):
            logger.error("ANTHROPIC_API_KEY contains disallowed control characters; ignoring")
            return None
        return ServiceEntry("anthropic", "x-api-key", api_key)

    logger.warning("No Anthropic credential (set ANTHROPIC_API_KEY or CLAUDE_CODE_OAUTH_TOKEN)")
    return None


def _build_registry(
    env: Mapping[str, str] | None = None,
) -> dict[str, ServiceEntry | PlanLogin]:
    """Map each Anthropic host to its credential from environment variables."""
    registry: dict[str, ServiceEntry | PlanLogin] = {}

    anthropic_entry = _build_anthropic_entry(env)
    if anthropic_entry:
        for host in _ANTHROPIC_HOSTS:
            registry[host] = anthropic_entry

    return registry


def _load_tool_entry(tool: ToolConfig, secrets_dir: Path) -> LoadedToolEntry:
    if tool.auth.auth_type == "none":
        return LoadedToolEntry(config=tool, inject_headers={})

    assert tool.auth.secret_file is not None
    assert tool.auth.header_name is not None
    try:
        loaded = load_tool_secret(secrets_dir, tool.auth.secret_file)
        header_value = format_auth_header_value(tool.auth, loaded.value)
    except SecretLoadError as exc:
        # Fail-closed per tool: mark only this tool unavailable; never log values.
        logger.error(
            "External tool unavailable (fail-closed): tool=%s reason=%s",
            tool.name,
            exc.reason,
        )
        return LoadedToolEntry(config=tool, inject_headers={}, unavailable_reason=exc.reason)

    if loaded.insecure_permissions:
        logger.warning(
            "Secret file has overly broad permissions: tool=%s file=%s mode=0o%03o (recommended 0600)",
            tool.name,
            tool.auth.secret_file,
            loaded.mode,
        )
    return LoadedToolEntry(config=tool, inject_headers={tool.auth.header_name: header_value})


def build_injector_state(
    *,
    tools_path: Path | None = None,
    secrets_dir: Path | None = None,
    env: Mapping[str, str] | None = None,
) -> InjectorState:
    """Load Anthropic env credentials + ADR-080 external tool manifest and secrets."""
    source = os.environ if env is None else env
    resolved_tools_path = (
        tools_path
        if tools_path is not None
        else Path(source.get("SYN_TOOLS_CONFIG_PATH") or str(DEFAULT_TOOLS_JSON_PATH))
    )
    resolved_secrets_dir = (
        secrets_dir
        if secrets_dir is not None
        else Path(source.get("SYN_TOOLS_SECRETS_DIR") or str(DEFAULT_SECRETS_DIR))
    )

    anthropic_registry = _build_registry(source)
    manifest = load_tools_manifest(resolved_tools_path)
    tools_by_host = {
        tool.synthetic_host: _load_tool_entry(tool, resolved_secrets_dir) for tool in manifest.tools
    }

    logger.info(
        "Loaded external tools manifest: count=%d tools_json_sha256=%s",
        len(manifest.tools),
        manifest.generation_sha256,
    )
    return InjectorState(
        anthropic_registry=anthropic_registry,
        tools_manifest=manifest,
        tools_by_host=tools_by_host,
    )


STATE = build_injector_state()
REGISTRY = STATE.anthropic_registry


# ---------------------------------------------------------------------------
# Host parsing (G1 defense in depth)
# ---------------------------------------------------------------------------


def _parse_port(port_part: str) -> int | None:
    if not _PORT_RE.fullmatch(port_part):
        return None
    port = int(port_part)
    return port if 1 <= port <= 65535 else None


def _split_host_and_port(raw: str) -> tuple[str, int | None] | None:
    if not raw or has_control_chars(raw) or any(ch.isspace() for ch in raw):
        return None
    if any(ch in raw for ch in ("@", "/", "\\", "[", "]")) or raw.count(":") > 1:
        return None
    if ":" not in raw:
        return raw.lower(), None
    host_part, port_part = raw.split(":", 1)
    port = _parse_port(port_part)
    if not host_part or port is None:
        return None
    return host_part.lower(), port


def _expected_ports_for_host(hostname: str) -> tuple[int | None, ...] | None:
    if hostname == "envoy-proxy":
        return (None, 8081)
    if hostname in ("api.anthropic.com", "claude.ai") or hostname in PASSTHROUGH_HOSTS:
        return (None, 443)
    if hostname.endswith(TOOL_HOST_SUFFIX):
        return (None, 80)
    return None


def parse_authorized_host(raw_hosts: list[str] | None) -> str | None:
    """Validate and normalize the ``Host`` header strictly (ADR-080 D5).

    Rejects missing, duplicate, whitespace, control-char, or malformed Host
    headers. Strips ports ONLY when the port matches the expected port for that
    authority: ``:8081`` for ``envoy-proxy``, ``:443`` for HTTPS hosts, and
    ``:80`` for ``<name>.tool.syn``.
    """
    if not raw_hosts or len(raw_hosts) != 1:
        return None
    parsed = _split_host_and_port(raw_hosts[0])
    if parsed is None:
        return None
    hostname, port = parsed
    allowed_ports = _expected_ports_for_host(hostname)
    if allowed_ports is None or port not in allowed_ports:
        return None
    return hostname


# ---------------------------------------------------------------------------
# Absolute-deadline socket reader
# ---------------------------------------------------------------------------


class _DeadlineRawIO(io.RawIOBase):
    """Wrap a socket so all reads share a single absolute wall-clock deadline."""

    def __init__(self, sock: socket.socket, deadline: float) -> None:
        self._sock = sock
        self._deadline = deadline

    def reset_deadline(self, deadline: float) -> None:
        self._deadline = deadline

    def readable(self) -> bool:
        return True

    def readinto(self, b: bytearray | memoryview) -> int:  # type: ignore[override]
        remaining = self._deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError("request header deadline exceeded")
        self._sock.settimeout(remaining)
        return self._sock.recv_into(b)


# ---------------------------------------------------------------------------
# Bounded-concurrency HTTP server & handler
# ---------------------------------------------------------------------------


class BoundedThreadingHTTPServer(ThreadingHTTPServer):
    """Threaded HTTP server with bounded worker pool and bounded pending queue."""

    daemon_threads = True
    allow_reuse_address = True
    request_queue_size = 64

    def __init__(
        self,
        server_address: tuple[str, int],
        handler_class: type[BaseHTTPRequestHandler],
        *,
        max_workers: int = DEFAULT_MAX_WORKERS,
        max_queued: int = DEFAULT_MAX_QUEUED,
        state: InjectorState | None = None,
    ) -> None:
        if max_workers < 1:
            raise ValueError("max_workers must be >= 1")
        if max_queued < 0:
            raise ValueError("max_queued must be >= 0")
        self.max_workers = max_workers
        self.max_queued = max_queued
        self.state = STATE if state is None else state
        self.header_deadline_seconds = float(
            handler_class.header_deadline_seconds
            if issubclass(handler_class, TokenInjectorHandler)
            else DEFAULT_HEADER_DEADLINE_SECONDS
        )
        self._deadline_lock = threading.Lock()
        self._request_deadlines: dict[int, float] = {}
        self._slot_semaphore = threading.BoundedSemaphore(max_workers + max_queued)
        self._executor = ThreadPoolExecutor(
            max_workers=max_workers,
            thread_name_prefix="token-injector",
        )
        super().__init__(server_address, handler_class)

    def pop_request_deadline(self, request: socket.socket) -> float | None:
        with self._deadline_lock:
            return self._request_deadlines.pop(id(request), None)

    def process_request(  # type: ignore[override]
        self, request: socket.socket, client_address: tuple[str, int]
    ) -> None:
        accepted_deadline = time.monotonic() + self.header_deadline_seconds
        if not self._slot_semaphore.acquire(blocking=False):
            logger.warning("Token injector concurrency limit reached; rejecting connection")
            self._reject_overloaded(request)
            self.shutdown_request(request)
            return
        with self._deadline_lock:
            self._request_deadlines[id(request)] = accepted_deadline
        try:
            self._executor.submit(self._run_worker, request, client_address, accepted_deadline)
        except Exception:
            self.pop_request_deadline(request)
            self._slot_semaphore.release()
            self.shutdown_request(request)

    def _reject_overloaded(self, request: socket.socket) -> None:
        try:
            request.settimeout(0.2)
            request.sendall(
                b"HTTP/1.0 503 Service Unavailable\r\n"
                b"Content-Type: text/plain\r\n"
                b"Content-Length: 11\r\n"
                b"Connection: close\r\n\r\n"
                b"overloaded\n"
            )
        except OSError:
            pass

    def _run_worker(
        self,
        request: socket.socket,
        client_address: tuple[str, int],
        accepted_deadline: float,
    ) -> None:
        try:
            if time.monotonic() >= accepted_deadline:
                logger.warning("Queued connection expired past header deadline; closing")
                return
            self.finish_request(request, client_address)
        except Exception:
            self.handle_error(request, client_address)
        finally:
            self.pop_request_deadline(request)
            self.shutdown_request(request)
            self._slot_semaphore.release()

    def server_close(self) -> None:
        self._executor.shutdown(wait=False, cancel_futures=True)
        super().server_close()


class TokenInjectorHandler(BaseHTTPRequestHandler):
    """Handle ext_authz check requests from Envoy."""

    timeout = DEFAULT_SOCKET_TIMEOUT_SECONDS
    header_deadline_seconds = DEFAULT_HEADER_DEADLINE_SECONDS
    max_request_line_bytes = MAX_REQUEST_LINE_BYTES
    max_header_lines = MAX_HEADER_LINES
    max_header_line_bytes = MAX_HEADER_LINE_BYTES
    max_total_header_bytes = MAX_TOTAL_HEADER_BYTES

    def setup(self) -> None:
        self.connection = self.request
        self.connection.settimeout(self.timeout)
        deadline: float | None = None
        if isinstance(self.server, BoundedThreadingHTTPServer):
            deadline = self.server.pop_request_deadline(self.connection)
        if deadline is None:
            deadline = time.monotonic() + self.header_deadline_seconds
        self._deadline_raw = _DeadlineRawIO(self.connection, deadline)
        self.rfile = io.BufferedReader(self._deadline_raw, buffer_size=4096)  # type: ignore[assignment]
        self.wfile = self.connection.makefile("wb", self.wbufsize)

    def _state(self) -> InjectorState:
        if isinstance(self.server, BoundedThreadingHTTPServer):
            return self.server.state
        return STATE

    def log_message(self, fmt: str, *args: object) -> None:
        # Route access logs through Python logger
        logger.debug(fmt, *args)

    def _read_bounded_headers(self) -> http.client.HTTPMessage | None:
        header_lines: list[bytes] = []
        total_bytes = 0
        while True:
            line = self.rfile.readline(self.max_header_line_bytes + 1)
            if len(line) > self.max_header_line_bytes:
                self.send_error(431, "Header line too long")
                return None
            if line in (b"\r\n", b"\n", b""):
                break
            total_bytes += len(line)
            if total_bytes > self.max_total_header_bytes:
                self.send_error(431, "Headers too large")
                return None
            header_lines.append(line)
            if len(header_lines) > self.max_header_lines:
                self.send_error(431, "Too many headers")
                return None

        hstring = b"".join(header_lines).decode("iso-8859-1")
        parsed = email.parser.Parser(_class=http.client.HTTPMessage).parsestr(hstring)
        return parsed  # type: ignore[return-value]

    def parse_request(self) -> bool:
        """Parse request line and bounded headers under the absolute deadline."""
        self.command = ""
        self.request_version = self.default_request_version
        self.close_connection = True

        requestline = str(self.raw_requestline, "iso-8859-1").rstrip("\r\n")
        self.requestline = requestline
        words = requestline.split()
        if len(words) == 0:
            return False

        if len(words) >= 3:
            version = words[-1]
            if not version.startswith("HTTP/"):
                self.send_error(400, "Bad request version")
                return False
            self.request_version = version
            self.command, self.path = words[0], words[1]
            if len(words) != 3:
                self.send_error(400, "Bad request syntax")
                return False
        elif len(words) == 2:
            self.command, self.path = words
        else:
            self.send_error(400, "Bad request syntax")
            return False

        headers = self._read_bounded_headers()
        if headers is None:
            return False
        self.headers = headers
        return True

    def handle_one_request(self) -> None:
        try:
            self.raw_requestline = self.rfile.readline(self.max_request_line_bytes + 1)
            if len(self.raw_requestline) > self.max_request_line_bytes:
                self.requestline = ""
                self.request_version = ""
                self.command = ""
                self.send_error(414)
                return
            if not self.raw_requestline:
                self.close_connection = True
                return
            if not self.parse_request():
                return
            mname = "do_" + self.command
            if not hasattr(self, mname):
                self.send_error(501, f"Unsupported method ({self.command!r})")
                return
            method = getattr(self, mname)
            method()
            self.wfile.flush()
        except TimeoutError:
            logger.warning("Request timed out waiting for headers; closing connection")
            self.close_connection = True
        except OSError:
            self.close_connection = True

    def __getattr__(self, name: str) -> Callable[[], None]:
        """Answer an ext_authz check for any HTTP method.

        ``http.server`` dispatches a request by looking up ``do_<METHOD>`` and
        replies 501 when it finds nothing. Envoy maps a 5xx from the check
        server to ``CheckStatus::Error``, which with ``failure_mode_allow:
        false`` becomes a bodyless 403 for the agent — and envoy forwards the
        DOWNSTREAM method on the check request, so the method the agent used is
        the method that has to be found here.

        Static routes remain method-agnostic by construction. External tool
        routes (``*.tool.syn``) enforce per-tool ``allowed_methods`` inside
        ``_handle_check`` using the shared ``syn_tools_schema.py`` contract
        (ADR-080).
        """
        if name.startswith("do_"):
            return self._handle_check
        raise AttributeError(name)

    def _handle_external_tool(self, host: str, state: InjectorState) -> None:
        tool_entry = state.tools_by_host.get(host)
        if tool_entry is None:
            logger.warning("Unknown external tool host: %s", _sanitize_log(host))
            self._deny("External tool not allowed")
            return

        gen_headers = self.headers.get_all(GENERATION_HEADER)
        if (
            not gen_headers
            or len(gen_headers) != 1
            or state.tools_generation_sha256 == ABSENT_GENERATION
            or not hmac.compare_digest(gen_headers[0], state.tools_generation_sha256)
        ):
            logger.warning(
                "External tool generation mismatch: tool=%s",
                tool_entry.config.name,
            )
            self._deny("External tool generation mismatch")
            return

        if self.command not in tool_entry.config.allowed_methods:
            logger.warning(
                "External tool method denied: tool=%s method=%s",
                tool_entry.config.name,
                _sanitize_log(self.command),
            )
            self._deny("External tool method not allowed")
            return

        if not path_matches_allowed_prefix(self.path, tool_entry.config.allowed_paths):
            logger.warning(
                "External tool path denied: tool=%s path=%s",
                tool_entry.config.name,
                _sanitize_log(self.path),
            )
            self._deny("External tool path not allowed")
            return

        if tool_entry.unavailable_reason is not None:
            logger.warning(
                "External tool unavailable (fail-closed): tool=%s reason=%s",
                tool_entry.config.name,
                tool_entry.unavailable_reason,
            )
            self._deny("External tool credential unavailable")
            return

        logger.info("Auth approved: host=%s tool=%s", host, tool_entry.config.name)
        self._allow(tool_entry.inject_headers)

    def _handle_check(self) -> None:
        # Authorize strictly on Host; never trust X-Forwarded-Host (ADR-080 G1).
        raw_hosts = self.headers.get_all("host")
        host = parse_authorized_host(raw_hosts)
        if host is None:
            logger.warning(
                "Malformed or disallowed Host header: count=%d",
                0 if not raw_hosts else len(raw_hosts),
            )
            self._deny("Host not allowed")
            return

        logger.info("Auth check: host=%s path=%s", host, _sanitize_log(self.path))
        state = self._state()

        if host.endswith(TOOL_HOST_SUFFIX):
            self._handle_external_tool(host, state)
            return

        if host in PASSTHROUGH_HOSTS:
            logger.info("Passthrough: %s", host)
            self._allow({})
            return

        entry = state.anthropic_registry.get(host)
        if entry is None:
            logger.warning("Host not in allowlist: %s", host)
            self._deny(f"Host not allowed: {host}")
            return

        if isinstance(entry, PlanLogin):
            if not entry.is_in(self.headers):
                logger.warning("Not the plan login of this deployment: host=%s", host)
                self._deny("Not the login of this deployment")
                return
            logger.info("Passed with its own login: host=%s service=%s", host, entry.service_name)
            self._allow({})
            return

        if "authorization" in self.headers:
            # A session that began with a plan login. Envoy would keep that header and add the
            # key to it, and the plan's work would be billed to the key.
            logger.warning("A login where only the API key is used: host=%s", host)
            self._deny("This deployment uses an API key, not a login")
            return

        logger.info("Auth approved: host=%s service=%s", host, entry.service_name)
        self._allow({entry.header_name: entry.header_value})

    def _allow(self, inject_headers: dict[str, str]) -> None:
        self.send_response(200)
        for key, value in inject_headers.items():
            self.send_header(key, value)
        self.end_headers()

    def _deny(self, message: str) -> None:
        body = message.encode()
        self.send_response(403)
        self.send_header("Content-Type", "text/plain")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        # A response to HEAD carries the headers of the equivalent GET and no
        # body (RFC 9110 s9.3.2). Envoy would discard a stray one today, but
        # only because this server speaks HTTP/1.0 and closes the connection
        # after every response; on a kept-alive connection its HTTP/1 codec
        # reads those bytes as the start of the next response.
        if self.command != "HEAD":
            self.wfile.write(body)


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------

if __name__ == "__main__":
    logger.info("Token injector starting on port %d", PORT)
    logger.info(
        "Loaded %d static service entries and %d external tools (tools_json_sha256=%s)",
        len(STATE.anthropic_registry),
        len(STATE.tools_by_host),
        STATE.tools_generation_sha256,
    )
    server = BoundedThreadingHTTPServer(
        ("0.0.0.0", PORT),
        TokenInjectorHandler,
        max_workers=DEFAULT_MAX_WORKERS,
        max_queued=DEFAULT_MAX_QUEUED,
        state=STATE,
    )
    server.serve_forever()
