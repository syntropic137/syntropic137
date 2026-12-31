"""Let an agent without a network call its one model, and nothing else.

The agent's own program holds the login of an account that is only for evals. This proxy runs
outside, on a Unix socket of one trial. It ends the client's TLS, checks the request and passes it
on with the same login. What is not allowed here explicitly is refused.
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
from dataclasses import dataclass
from email.message import Message
from http.server import BaseHTTPRequestHandler
from typing import TYPE_CHECKING, cast

from syn_recipe.evals.gate import Call, Gate, Limits
from syn_recipe.evals.model_calls import RefusedError, Spending, read_body
from syn_recipe.evals.request_head import checked_head, digest
from syn_recipe.evals.sockets import holding, listen
from syn_recipe.evals.trial_certificates import TrialCertificates

if TYPE_CHECKING:
    import socket
    from collections.abc import Callable, Iterator
    from pathlib import Path

    from syn_recipe.evals.model_calls import Cost, Provider

MAX_BODY_BYTES = 8 * 1024 * 1024
MAX_CONNECTIONS = 32
_CLIENT_TIMEOUT_S = 60
_CONNECT_TIMEOUT_S = 15
_ANSWER_TIMEOUT_S = 600
_LINGER_S = 5
_NOT_RETURNED = frozenset(
    ("connection", "keep-alive", "transfer-encoding", "content-length", "set-cookie", "trailer")
)


@dataclass(frozen=True)
class Access:
    """The one model of a trial, and the login for it."""

    provider: Provider
    models: frozenset[str]
    # Only a digest: the proxy has to know the login when it sees it, and never to hold it.
    login: bytes
    connect: Callable[[], http.client.HTTPConnection]


def login_from(path: Path) -> str:
    """A login file that only its owner can read. Anything else is an error, not a warning.

    Read before a trial, and renewed before it if need be. Nothing renews a login during one.
    """
    descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    # Any byte can be read as latin-1. An error about one that cannot would show the whole file.
    with os.fdopen(descriptor, encoding="latin-1") as file:
        found = os.fstat(descriptor)
        if not stat.S_ISREG(found.st_mode) or stat.S_IMODE(found.st_mode) & 0o077:
            msg = "the login file has to be a regular file that only its owner can read"
            raise PermissionError(msg)
        token = file.read(16_384).strip()
    if not re.fullmatch(r"[\x21-\x7e]+", token):
        # An error keeps this function's variables, and tools print them.
        del token
        msg = "the login file does not hold one token"
        raise ValueError(msg)
    return token


def _to_provider(host: str) -> Callable[[], http.client.HTTPConnection]:
    context = ssl.create_default_context()
    context.minimum_version = ssl.TLSVersion.TLSv1_3
    return lambda: http.client.HTTPSConnection(
        host, 443, timeout=_CONNECT_TIMEOUT_S, context=context
    )


def _connected(upstream: http.client.HTTPConnection, gate: Gate) -> http.client.HTTPConnection:
    """Connects in a thread of its own, because nothing can interrupt a name lookup.

    If the trial ends first, that thread may stay a little longer. It knows nothing of the call.
    """
    done, is_open, is_unwanted = threading.Event(), threading.Event(), threading.Event()

    def connect() -> None:
        with contextlib.suppress(OSError, http.client.HTTPException):
            upstream.connect()
            is_open.set()
        done.set()
        if is_unwanted.is_set():
            upstream.close()

    threading.Thread(target=connect, daemon=True).start()
    end = time.monotonic() + _CONNECT_TIMEOUT_S
    while not done.wait(0.05):
        if gate.is_over or time.monotonic() > end:
            is_unwanted.set()
            if done.is_set():
                upstream.close()
            break
    # Not the exception of the other thread: with it, the request would stay in memory.
    if is_unwanted.is_set() or not is_open.is_set():
        msg = "no connection"
        raise ConnectionAbortedError(msg)
    return upstream


class _Quiet(BaseHTTPRequestHandler):
    timeout = _CLIENT_TIMEOUT_S
    gate: Gate
    access: Access

    def log_message(self, format: str, *args: object) -> None:
        """The gate keeps the record. The default one would print the request line."""

    def refuse(self, why: RefusedError) -> None:
        """The log gets no text that the agent chose, because that could be a secret."""
        provider = self.access.provider
        is_known = self.path in (*provider.targets, f"{provider.host}:443")
        target = self.path if is_known else "<refused target>"
        self.gate.refused(Call(time.time(), f"{self.command} {target}", 403, 0, why.why))
        self.fail(403, "permission_error", f"{why.why}: {why.what!r}" if why.what else why.why)

    def fail(self, status: int, kind: str, why: str) -> None:
        body = json.dumps(
            {"type": "error", "error": {"type": kind, "message": f"eval: {why}"}}
        ).encode()
        self.close_connection = True
        with contextlib.suppress(OSError):
            self.send_response(status)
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
        while time.monotonic() < end and self.connection.recv(65_536):
            pass

    def _no(self) -> None:
        self.refuse(RefusedError("this method is not allowed"))

    do_GET = do_HEAD = do_PUT = do_PATCH = do_DELETE = do_OPTIONS = do_TRACE = _no
    do_POST = do_CONNECT = _no


class _Inside(_Quiet):
    """Requests within the client's TLS connection."""

    protocol_version = "HTTP/1.1"

    def _size(self) -> int:
        provider = self.access.provider
        if self.headers.get_all("Host") not in ([provider.host], [f"{provider.host}:443"]):
            raise RefusedError("this host is not allowed")
        if self.path not in provider.targets:
            raise RefusedError("this path is not allowed")
        lengths = self.headers.get_all("Content-Length") or []
        if "Transfer-Encoding" in self.headers or len(lengths) != 1:
            raise RefusedError("a request needs exactly one Content-Length")
        if not re.fullmatch(r"[0-9]{1,9}", lengths[0]) or int(lengths[0]) > MAX_BODY_BYTES:
            raise RefusedError("the request is too large")
        return int(lengths[0])

    def do_POST(self) -> None:
        try:
            self._post()
        finally:
            # The connection can stay open for long, and the login would stay with it.
            self.headers = Message()

    def _post(self) -> None:
        try:
            size = self._size()
            head = checked_head(self.headers, self.access.provider, self.access.login)
            with self.gate.room_for(size):
                why = self._take(size, head)
        except RefusedError as err:
            why = err.alone()
        # Only here, because it can take a while and nothing of the body is left by now.
        if why:
            self.refuse(why)

    def _take(self, size: int, head: dict[str, str]) -> RefusedError | None:
        """Returns why not. With its traceback, it would keep the body for as long as it lives."""
        raw = self.rfile.read(size)
        if len(raw) != size:
            return RefusedError("the request ended early")
        with self.gate.parsing:
            cost = self._cost(raw)
        if isinstance(cost, RefusedError):
            return cost
        try:
            self.gate.reserve(cost.total)
        except RefusedError as err:
            return err.alone()
        self._call(raw, head, cost)
        return None

    def _cost(self, raw: bytes) -> Cost | RefusedError:
        try:
            return self.access.provider.check(
                self.path, read_body(raw), len(raw), self.access.models
            )
        except RefusedError as err:
            return err.alone()
        except RecursionError:
            return RefusedError("the request is nested too deeply")

    def _call(self, raw: bytes, head: dict[str, str], cost: Cost) -> None:
        """One line in the log for every call, whatever happens to it."""
        spending = Spending(cost)
        problem = ""
        try:
            self._exchange(raw, head, spending)
        except (OSError, ValueError, http.client.HTTPException, RefusedError):
            # What went wrong can say something about the host, so nobody is told the details.
            problem = "cut off" if spending.status else "no answer from the provider"
        finally:
            tokens = spending.total()
            self.gate.settle(cost.total, tokens)
            self.gate.note(Call(time.time(), self.path, spending.status or 502, tokens, problem))
        if problem:
            self.close_connection = True
            if not spending.status:
                self.fail(502, "api_error", problem)

    def _exchange(self, raw: bytes, head: dict[str, str], spending: Spending) -> None:
        with contextlib.closing(_connected(self.access.connect(), self.gate)) as upstream:
            connection = cast("socket.socket", upstream.sock)
            connection.settimeout(_ANSWER_TIMEOUT_S)
            # Refused if the trial ended in the meantime, and nothing was sent then.
            with self.gate.holding(connection):
                spending.starts()
                upstream.request("POST", self.path, body=raw, headers=head)
                response = upstream.getresponse()
                spending.answered(response.status)
                self._return(response, spending)

    def _return(self, response: http.client.HTTPResponse, spending: Spending) -> None:
        self.send_response(response.status)
        for name, value in response.getheaders():
            if name.lower() not in _NOT_RETURNED:
                self.send_header(name, value)
        self.send_header("Transfer-Encoding", "chunked")
        self.end_headers()
        while part := response.read1(65_536):
            spending.see(part)
            self.wfile.write(b"%x\r\n%b\r\n" % (len(part), part))
        if self.gate.is_over or response.length:
            msg = "the answer is not complete"
            raise ConnectionAbortedError(msg)
        # Only now does the client know that nothing is missing.
        self.wfile.write(b"0\r\n\r\n")


def _outside(gate: Gate, access: Access, context: ssl.SSLContext) -> type[BaseHTTPRequestHandler]:
    known = {"gate": gate, "access": access}
    inside = cast("type[_Inside]", type("Inside", (_Inside,), known))

    class Outside(_Quiet):
        def handle(self) -> None:
            try:
                with gate.holding(self.connection):
                    super().handle()
            except (RefusedError, OSError):
                pass
            except Exception as err:
                # The server would print a traceback for each, as often as the agent likes.
                gate.refused(Call(time.time(), "", 500, 0, f"a bug: {type(err).__name__}"))

        def do_CONNECT(self) -> None:
            if self.path != f"{access.provider.host}:443":
                self.refuse(RefusedError("this host is not allowed"))
                return
            self.close_connection = True
            self.send_response(200)
            self.end_headers()
            secure = context.wrap_socket(
                self.connection, server_side=True, do_handshake_on_connect=False
            )
            # A client that does not trust the trial's certificate, or leaves in the middle.
            with contextlib.suppress(OSError), secure, gate.holding(secure):
                secure.do_handshake()
                inside(secure, self.client_address, self.server)

    Outside.gate, Outside.access = gate, access
    return Outside


@contextlib.contextmanager
def serve(
    provider: Provider,
    models: frozenset[str],
    limits: Limits,
    login: str,
    place: Path,
    note: Callable[[Call], None],
    connect: Callable[[], http.client.HTTPConnection] | None = None,
) -> Iterator[Path]:
    """Yields the directory to mount into the container: the socket and the certificate to trust.

    ``login`` is the one that the agent's program uses. A request with another one is refused.

    ``place`` must not exist yet. It is closed to other users of the host. The directory in it is
    not, because the container's user is another one. When this ends, no call is running any more.
    """
    known = digest(provider.authorization(login))
    # This function stays around for the whole trial, and what it knows with it.
    del login
    place.mkdir(mode=0o700)
    try:
        shown = place / "shown"
        shown.mkdir()
        shown.chmod(0o755)
        certificates = TrialCertificates.create(provider.host)
        (shown / "ca.pem").write_bytes(certificates.authority)
        (shown / "ca.pem").chmod(0o644)
        gate = Gate(limits, note)
        access = Access(provider, models, known, connect or _to_provider(provider.host))
        path = shown / "model.sock"
        handler = _outside(gate, access, certificates.context)
        with holding(shown) as here:
            server = listen(here, path.name, handler, mode=0o666, most=MAX_CONNECTIONS)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        try:
            yield shown
        finally:
            # First, so that nothing is sent while the rest stops.
            gate.end()
            path.unlink(missing_ok=True)
            server.shutdown()
            # Waits for the handlers. Each of them has just lost its connections.
            server.server_close()
    finally:
        shutil.rmtree(place)
