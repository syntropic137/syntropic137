"""Listen on a Unix socket, wherever its directory is."""

from __future__ import annotations

import tempfile
from pathlib import Path
from socketserver import ThreadingUnixStreamServer
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from http.server import BaseHTTPRequestHandler


def listen(
    path: Path, handler: type[BaseHTTPRequestHandler], *, mode: int
) -> ThreadingUnixStreamServer:
    # The path of a socket has room for about 100 bytes, so it is bound through a short link.
    # Not in TMPDIR, which can be long as well.
    with tempfile.TemporaryDirectory(dir="/tmp") as short:
        link = Path(short) / "d"
        link.symlink_to(path.parent.resolve(), target_is_directory=True)
        server = ThreadingUnixStreamServer(str(link / path.name), handler)
    path.chmod(mode)
    return server
