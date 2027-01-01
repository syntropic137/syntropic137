"""Listen on a Unix socket, wherever its directory is, and answer a sandbox through it."""

from __future__ import annotations

import contextlib
import fcntl
import json
import os
import socket
import sys
import tempfile
import threading
import time
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler
from importlib import resources
from pathlib import Path
from socketserver import ThreadingUnixStreamServer
from typing import TYPE_CHECKING

from syn_recipe.runtime.hook_dispatch import HookFailure, parse_object

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator
    from email.message import Message
    from io import BufferedIOBase
    from typing import BinaryIO

    from syn_recipe.runtime.hook_dispatch import JsonObject

# A request names an operation and a few short inputs.
LONGEST_REQUEST = 64 * 1024
_SILENCE_S = 30
_CHUNK = 256 * 1024
_DIRECTORY = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
_NEW_FILE = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC


@dataclass(frozen=True)
class Attachment:
    """An answer that is the bytes of a file, already open. Whoever sends it closes it."""

    file: BinaryIO
    size: int
    # Called once every byte went out. Not if the client left, was too slow, or the file ended early.
    sent: Callable[[], object] = lambda: None


type Answer = Callable[[JsonObject], tuple[int, JsonObject | Attachment]]


class Server(ThreadingUnixStreamServer):
    """``server_close`` waits for every handler. At most ``most`` clients at once."""

    # The system refuses who comes while this many wait, and then nobody here knows of it.
    request_queue_size = 128

    def __init__(self, path: str, handler: type[BaseHTTPRequestHandler], most: int) -> None:
        self._free = threading.BoundedSemaphore(most)
        self._open: set[socket.socket] = set()
        # Told of each client beyond ``most``, whose request is never read.
        self.turned_away: Callable[[], object] = lambda: None
        super().__init__(path, handler)

    def verify_request(self, request: object, client_address: object) -> bool:  # noqa: ARG002
        # A client that is turned away is closed at once, so it costs no thread.
        if self._free.acquire(blocking=False):
            return True
        self.turned_away()
        return False

    def process_request(self, request: socket.socket, client_address: object) -> None:  # type: ignore[override]
        self._open.add(request)
        super().process_request(request, client_address)

    def turn_away_who_waits(self) -> None:
        """After ``shutdown``. Not without end: someone may go on connecting."""
        self.socket.setblocking(False)
        # Linux lets one more wait than it is told.
        for _ in range(self.request_queue_size + 1):
            try:
                waiting, _ = self.socket.accept()
            except OSError:
                return
            waiting.close()
            self.turned_away()

    def hang_up(self) -> None:
        """After ``shutdown``: read no more from anyone. What is being answered still is."""
        for request in [*self._open]:
            with contextlib.suppress(OSError):
                request.shutdown(socket.SHUT_RD)

    def process_request_thread(self, request: socket.socket, client_address: object) -> None:  # type: ignore[override]
        try:
            super().process_request_thread(request, client_address)
        finally:
            self._open.discard(request)
            self._free.release()


@contextlib.contextmanager
def holding(directory: Path, above: int | None = None) -> Iterator[int]:
    """The directory itself, also if somebody moves it or puts a link in its place.

    The functions below take one, because an agent may be able to write where its client is."""
    here = os.open(directory, _DIRECTORY, dir_fd=above)
    try:
        yield here
    finally:
        os.close(here)


def _path_of(here: int) -> str:
    if sys.platform == "darwin":
        return fcntl.fcntl(here, fcntl.F_GETPATH, bytes(1024)).rstrip(b"\0").decode()
    return f"/proc/{os.getpid()}/fd/{here}"


def listen(
    here: int, name: str, handler: type[BaseHTTPRequestHandler], *, mode: int, most: int = 32
) -> Server:
    # The path of a socket has room for about 100 bytes, so it is bound through a short link.
    # Not in TMPDIR, which can be long as well.
    with tempfile.TemporaryDirectory(dir="/tmp") as short:
        link = Path(short) / "d"
        link.symlink_to(_path_of(here), target_is_directory=True)
        server = Server(str(link / name), handler, most)
    try:
        os.chmod(name, mode, dir_fd=here, follow_symlinks=False)
    except (OSError, ValueError) as err:
        # Linux cannot do this to a link, and Python then calls it a ValueError.
        server.server_close()
        msg = f"{name} was replaced while it was made"
        raise OSError(msg) from err
    return server


def install_client(here: int, name: str, python: str) -> None:
    """The program an agent runs to reach the socket beside it. A file of its own, so it needs
    nothing of this package in the sandbox."""
    source = resources.files("syn_recipe.runtime").joinpath(f"{name}_client.py").read_text()
    with contextlib.suppress(FileNotFoundError):
        os.unlink(name, dir_fd=here)
    client = os.open(name, _NEW_FILE, 0o755, dir_fd=here)
    with open(client, "w") as file:  # noqa: PTH123
        file.write(f"#!{python}\n{source}")
        os.fchmod(client, 0o755)


def _length_of(headers: Message, longest: int) -> int:
    if headers.defects:
        msg = "the request has malformed headers"
        raise HookFailure(msg)
    # Exactly one header may say where the request ends.
    lengths = headers.get_all("Content-Length", [])
    is_clear = len(lengths) == 1 and "Transfer-Encoding" not in headers
    length = lengths[0] if is_clear else ""
    is_short = len(length) <= len(str(longest))
    is_number = is_short and length.isascii() and length.isdigit()
    if not (is_number and int(length) <= longest):
        msg = "the request needs a length, and may not be long"
        raise HookFailure(msg)
    return int(length)


def _read_request(headers: Message, body: BufferedIOBase, longest: int) -> JsonObject:
    length = _length_of(headers, longest)
    raw = body.read(length)
    if len(raw) != length:
        msg = "the request ended early"
        raise HookFailure(msg)
    return parse_object(raw, "the request")


class _Handler(BaseHTTPRequestHandler):
    """Hands every request to ``answer``, also one that cannot be read."""

    answer: Answer
    longest: int = LONGEST_REQUEST

    def handle_one_request(self) -> None:
        try:
            super().handle_one_request()
        except Exception:
            if self._is_answered:
                raise
        # The server drops some requests without a word, and its parser can fail on others.
        if self.raw_requestline and not self._is_answered:
            self._say({"unreadable": "the request makes no sense"})

    def do_POST(self) -> None:
        try:
            request: JsonObject = _read_request(self.headers, self.rfile, self.longest)
        except (HookFailure, OSError) as err:
            request = {"unreadable": str(err)}
        self._say(request)

    def send_error(self, code: int, message: str | None = None, explain: str | None = None) -> None:
        """What the server itself turns away, such as another method."""
        self._say({"unreadable": message or explain or str(code)})

    def log_error(self, format: str, *args: object) -> None:  # noqa: ARG002
        """Called when a client went silent before its request was complete."""
        self._say({"unreadable": "the request did not come"})

    def _say(self, request: JsonObject) -> None:
        self._is_answered = True
        status, said = self.answer(request)
        if isinstance(said, Attachment):
            self._send(status, said)
            return
        body = json.dumps(said).encode()
        # The agent may have been stopped while its request ran.
        with contextlib.suppress(OSError):
            self.send_response(status)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    def _send(self, status: int, said: Attachment) -> None:
        """In parts, so that many clients need little memory. All parts share one time limit: a
        client that reads slowly would otherwise hold up the end of the job."""
        until, left = time.monotonic() + _SILENCE_S, said.size
        with said.file, contextlib.suppress(OSError):
            self.send_response(status)
            self.send_header("Content-Type", "application/octet-stream")
            self.send_header("Content-Length", str(said.size))
            self.end_headers()
            while left and (part := said.file.read(min(left, _CHUNK))):
                self.connection.settimeout(max(0.001, until - time.monotonic()))
                self.wfile.write(part)
                left -= len(part)
            if not left:
                said.sent()

    def log_message(self, format: str, *args: object) -> None:
        """The runner keeps its own record."""

    # For an answer to a client that never got as far as saying it.
    request_version, requestline, raw_requestline = "HTTP/1.0", "", b""
    _is_answered = False


@contextlib.contextmanager
def answering(
    here: int, name: str, answer: Answer, longest: int = LONGEST_REQUEST
) -> Iterator[None]:
    """Answer JSON until the block ends, and then wait for what is still running.

    ``answer`` sees every request. One that cannot be read has only the key ``unreadable``.
    """

    # A client that connects and says nothing must not hold up the end of the job.
    ours = {"answer": staticmethod(answer), "timeout": _SILENCE_S, "longest": longest}
    server = listen(here, name, type("Handler", (_Handler,), ours), mode=0o600)
    server.turned_away = lambda: answer({"unreadable": "there was no room or time for it"})
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        yield
    finally:
        server.shutdown()
        server.turn_away_who_waits()
        # A process that outlived the job could go on sending forever.
        server.hang_up()
        server.server_close()
        with contextlib.suppress(OSError):
            os.unlink(name, dir_fd=here)
