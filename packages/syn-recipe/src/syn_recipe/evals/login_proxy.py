"""Let an agent without a network and without a login call its one model.

The agent's container holds a placeholder login. This proxy runs outside, on a Unix socket of one
trial. It ends the client's TLS, checks the request, replaces the login and calls the provider.
What is not allowed here explicitly is refused.
"""

from __future__ import annotations

import contextlib
import http.client
import json
import os
import re
import shutil
import ssl
import stat
import threading
import time
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler
from typing import TYPE_CHECKING, cast

from syn_recipe.evals.model_calls import RefusedError, Spending, read_body
from syn_recipe.evals.sockets import listen
from syn_recipe.evals.trial_certificates import TrialCertificates

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator
    from pathlib import Path

    from syn_recipe.evals.model_calls import Provider

MAX_BODY_BYTES = 32 * 1024 * 1024
_CLIENT_TIMEOUT_S = 60
_UPSTREAM_TIMEOUT_S = 600
_LINGER_S = 5
# The login the client sent, and what is about one connection only.
_NOT_FORWARDED = frozenset(
    (
        *("authorization", "cookie", "x-api-key", "x-goog-api-key", "forwarded", "via"),
        *("connection", "keep-alive", "te", "trailer", "upgrade", "expect", "transfer-encoding"),
        *("host", "content-length", "content-encoding", "accept-encoding"),
    )
)
_NOT_RETURNED = frozenset(
    ("connection", "keep-alive", "transfer-encoding", "content-length", "set-cookie", "trailer")
)


@dataclass(frozen=True)
class Call:
    """One line of the log. No header and no body, because either can hold a secret."""

    at: float
    path: str
    status: int
    tokens: int
    refused: str = ""


@dataclass(frozen=True)
class Limits:
    """Checked before each request, so requests that run at the same time can exceed ``tokens``."""

    requests: int
    tokens: int


@dataclass
class Gate:
    """What one trial may do, and what it did."""

    provider: Provider
    models: frozenset[str]
    limits: Limits
    # Read for every request, because the host may renew it.
    login: Callable[[], str] = field(repr=False)
    note: Callable[[Call], None]
    connect: Callable[[], http.client.HTTPConnection]
    is_over: threading.Event = field(default_factory=threading.Event)
    requests: int = 0
    tokens: int = 0
    _turn: threading.Lock = field(default_factory=threading.Lock)

    def admit(self) -> None:
        with self._turn:
            if self.is_over.is_set():
                raise RefusedError("the trial is over")
            if self.requests >= self.limits.requests:
                raise RefusedError("this trial has used all its requests")
            if self.tokens >= self.limits.tokens:
                raise RefusedError("this trial has used all its tokens")
            self.requests += 1

    def spend(self, tokens: int) -> None:
        with self._turn:
            self.tokens += tokens


def login_from(path: Path) -> Callable[[], str]:
    """A login file that only its owner can read. Anything else is an error, not a warning."""

    def read() -> str:
        descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(descriptor) as file:
            found = os.fstat(descriptor)
            if not stat.S_ISREG(found.st_mode) or stat.S_IMODE(found.st_mode) & 0o077:
                msg = "the login file has to be a regular file that only its owner can read"
                raise PermissionError(msg)
            token = file.read(16_384).strip()
        if not re.fullmatch(r"[\x21-\x7e]+", token):
            msg = "the login file does not hold one token"
            raise ValueError(msg)
        return token

    return read


def _to_provider(host: str) -> Callable[[], http.client.HTTPConnection]:
    context = ssl.create_default_context()
    context.minimum_version = ssl.TLSVersion.TLSv1_3
    return lambda: http.client.HTTPSConnection(
        host, 443, timeout=_UPSTREAM_TIMEOUT_S, context=context
    )


class _Quiet(BaseHTTPRequestHandler):
    timeout = _CLIENT_TIMEOUT_S
    gate: Gate

    def log_message(self, format: str, *args: object) -> None:
        """The gate keeps the record. The default one would print the request line."""

    def refuse(self, why: str) -> None:
        shown = "".join(c if c.isprintable() else "?" for c in self.path[:200])
        self.gate.note(Call(time.time(), f"{self.command} {shown}", 403, 0, why))
        body = json.dumps(
            {"type": "error", "error": {"type": "permission_error", "message": f"eval: {why}"}}
        ).encode()
        self.close_connection = True
        self.send_response(403)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(body)
        self._let_it_finish()

    def _let_it_finish(self) -> None:
        """A client that is still sending would only see a broken connection, and not why."""
        end = time.monotonic() + _LINGER_S
        self.connection.settimeout(1)
        with contextlib.suppress(OSError):
            while time.monotonic() < end and self.connection.recv(65_536):
                pass

    def _no(self) -> None:
        self.refuse("this method is not allowed")

    do_GET = do_HEAD = do_PUT = do_PATCH = do_DELETE = do_OPTIONS = do_TRACE = _no
    do_POST = do_CONNECT = _no


class _Inside(_Quiet):
    """Requests within the client's TLS connection."""

    protocol_version = "HTTP/1.1"

    def _body(self) -> bytes:
        lengths = self.headers.get_all("Content-Length") or []
        if "Transfer-Encoding" in self.headers or len(lengths) != 1:
            raise RefusedError("a request needs exactly one Content-Length")
        if not re.fullmatch(r"[0-9]{1,9}", lengths[0]) or int(lengths[0]) > MAX_BODY_BYTES:
            raise RefusedError("the request is too large")
        if self.headers.get("Content-Encoding", "identity").lower() != "identity":
            raise RefusedError("turn compression of requests off: it cannot be checked")
        raw = self.rfile.read(int(lengths[0]))
        if len(raw) != int(lengths[0]):
            raise RefusedError("the request ended early")
        return raw

    def do_POST(self) -> None:
        gate = self.gate
        try:
            if self.headers.get_all("Host") not in (
                [gate.provider.host],
                [f"{gate.provider.host}:443"],
            ):
                raise RefusedError("this host is not allowed")
            if self.path not in gate.provider.targets:
                raise RefusedError("this path is not allowed")
            raw = self._body()
            most = gate.provider.check(read_body(raw), gate.models)
            gate.admit()
        except RefusedError as err:
            self.refuse(str(err))
            return
        self._forward(raw, most)

    def _forward(self, raw: bytes, most: int) -> None:
        gate = self.gate
        spending = Spending(most)
        status = 502
        headers = {k: v for k, v in self.headers.items() if k.lower() not in _NOT_FORWARDED}
        upstream = gate.connect()
        try:
            login = gate.provider.login_header(gate.login())
            headers |= {**login, "Accept-Encoding": "identity"}
            upstream.request("POST", self.path, body=raw, headers=headers)
            response = upstream.getresponse()
            status = response.status
            self._return(response, spending)
        except (OSError, ValueError, http.client.HTTPException):
            # What went wrong can name the login file, so the client only sees that it ended.
            self.close_connection = True
            if status == 502:
                self.refuse("no answer from the provider")
        finally:
            upstream.close()
            tokens = spending.total() if status == 200 else 0
            gate.spend(tokens)
            gate.note(Call(time.time(), self.path, status, tokens))

    def _return(self, response: http.client.HTTPResponse, spending: Spending) -> None:
        self.send_response(response.status)
        for name, value in response.getheaders():
            if name.lower() not in _NOT_RETURNED:
                self.send_header(name, value)
        self.send_header("Transfer-Encoding", "chunked")
        self.end_headers()
        while part := response.read1(65_536):
            if self.gate.is_over.is_set():
                self.close_connection = True
                return
            spending.see(part)
            self.wfile.write(b"%x\r\n%b\r\n" % (len(part), part))
        # Only now does the client know that nothing is missing.
        self.wfile.write(b"0\r\n\r\n")


def _outside(gate: Gate, context: ssl.SSLContext) -> type[_Quiet]:
    inside = cast("type[_Inside]", type("Inside", (_Inside,), {"gate": gate}))

    class Outside(_Quiet):
        def do_CONNECT(self) -> None:
            if self.path != f"{gate.provider.host}:443":
                self.refuse("this host is not allowed")
                return
            self.close_connection = True
            self.send_response(200)
            self.end_headers()
            # A client that does not trust the trial's certificate, or leaves in the middle.
            with (
                contextlib.suppress(OSError),
                context.wrap_socket(self.connection, server_side=True) as secure,
            ):
                inside(secure, self.client_address, self.server)

    Outside.gate = gate
    return Outside


@contextlib.contextmanager
def serve(
    provider: Provider,
    models: frozenset[str],
    limits: Limits,
    login: Callable[[], str],
    place: Path,
    note: Callable[[Call], None],
    connect: Callable[[], http.client.HTTPConnection] | None = None,
) -> Iterator[Path]:
    """Yields the directory to mount into the container: the socket and the certificate to trust.

    ``place`` must not exist yet. It is closed to other users of the host. The directory in it is
    not, because the container's user is another one.
    """
    place.mkdir(mode=0o700)
    try:
        shown = place / "shown"
        shown.mkdir()
        shown.chmod(0o755)
        certificates = TrialCertificates.create(provider.host)
        (shown / "ca.pem").write_bytes(certificates.authority)
        (shown / "ca.pem").chmod(0o644)
        gate = Gate(provider, models, limits, login, note, connect or _to_provider(provider.host))
        path = shown / "model.sock"
        server = listen(path, _outside(gate, certificates.context), mode=0o666)
        # The end of a trial does not wait for a client that says nothing.
        server.daemon_threads = True
        threading.Thread(target=server.serve_forever, daemon=True).start()
        try:
            yield shown
        finally:
            gate.is_over.set()
            path.unlink(missing_ok=True)
            server.shutdown()
            server.server_close()
    finally:
        shutil.rmtree(place)
