"""Listen on a Unix socket, wherever its directory is, and answer a sandbox through it."""

from __future__ import annotations

import contextlib
import json
import tempfile
import threading
from http.server import BaseHTTPRequestHandler
from importlib import resources
from pathlib import Path
from socketserver import ThreadingUnixStreamServer
from typing import TYPE_CHECKING

from syn_recipe.runtime.hook_dispatch import HookFailure, parse_object

if TYPE_CHECKING:
    import socket
    from collections.abc import Callable, Iterator

    from syn_recipe.runtime.hook_dispatch import JsonObject

# A request names an operation and a few short inputs.
_LONGEST_REQUEST = 64 * 1024


class Server(ThreadingUnixStreamServer):
    """``server_close`` waits for every handler. At most ``most`` clients at once."""

    def __init__(self, path: str, handler: type[BaseHTTPRequestHandler], most: int) -> None:
        self._free = threading.BoundedSemaphore(most)
        super().__init__(path, handler)

    def verify_request(self, request: object, client_address: object) -> bool:  # noqa: ARG002
        # A client that is turned away is closed at once, so it costs no thread.
        return self._free.acquire(blocking=False)

    def process_request_thread(self, request: socket.socket, client_address: object) -> None:  # type: ignore[override]
        try:
            super().process_request_thread(request, client_address)
        finally:
            self._free.release()


def listen(
    path: Path, handler: type[BaseHTTPRequestHandler], *, mode: int, most: int = 32
) -> Server:
    # The path of a socket has room for about 100 bytes, so it is bound through a short link.
    # Not in TMPDIR, which can be long as well.
    with tempfile.TemporaryDirectory(dir="/tmp") as short:
        link = Path(short) / "d"
        link.symlink_to(path.parent.resolve(), target_is_directory=True)
        server = Server(str(link / path.name), handler, most)
    path.chmod(mode)
    return server


def install_client(directory: Path, name: str, python: str) -> Path:
    """The program an agent runs to reach the socket beside it. A file of its own, so it needs
    nothing of this package in the sandbox."""
    directory.mkdir(parents=True, exist_ok=True)
    source = resources.files("syn_recipe.runtime").joinpath(f"{name}_client.py").read_text()
    client = directory / name
    client.write_text(f"#!{python}\n{source}")
    client.chmod(0o755)
    return client


@contextlib.contextmanager
def answering(path: Path, answer: Callable[[JsonObject], tuple[int, JsonObject]]) -> Iterator[None]:
    """Answer JSON with JSON until the block ends, and then wait for what is still running.

    ``answer`` sees every request. One that cannot be read has only the key ``unreadable``.
    """

    class Handler(BaseHTTPRequestHandler):
        def _request(self) -> JsonObject:
            length = self.headers.get("Content-Length", "")
            if not (length.isascii() and length.isdigit() and int(length) <= _LONGEST_REQUEST):
                msg = "the request needs a length, and may not be long"
                raise HookFailure(msg)
            return parse_object(self.rfile.read(int(length)), "the request")

        def do_POST(self) -> None:
            try:
                request: JsonObject = self._request()
            except HookFailure as err:
                request = {"unreadable": str(err)}
            status, said = answer(request)
            body = json.dumps(said).encode()
            # The agent may have been stopped while its request ran.
            with contextlib.suppress(OSError):
                self.send_response(status)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        def log_message(self, format: str, *args: object) -> None:
            """The runner keeps its own record."""

        # A client that connects and says nothing must not hold up the end of the job.
        timeout = 30

    server = listen(path, Handler, mode=0o600)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        yield
    finally:
        server.shutdown()
        server.server_close()
        path.unlink(missing_ok=True)
