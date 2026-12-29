"""Listen on a Unix socket, wherever its directory is."""

from __future__ import annotations

import tempfile
import threading
from pathlib import Path
from socketserver import ThreadingUnixStreamServer
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    import socket
    from http.server import BaseHTTPRequestHandler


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
