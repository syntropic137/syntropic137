"""forward SOCKET PORT COMMAND...: run a command that finds a Unix socket at 127.0.0.1:PORT.

For a container without a network, whose programs only know proxies with a port. It passes bytes
and looks at none of them. It ends with the command and has its exit code.
"""

import contextlib
import socket
import subprocess
import sys
import threading


def _copy(source: socket.socket, target: socket.socket) -> None:
    with contextlib.suppress(OSError):
        while part := source.recv(65_536):
            target.sendall(part)
    with contextlib.suppress(OSError):
        target.shutdown(socket.SHUT_WR)


def _join(client: socket.socket, path: str) -> None:
    with client, socket.socket(socket.AF_UNIX) as proxy, contextlib.suppress(OSError):
        proxy.connect(path)
        back = threading.Thread(target=_copy, args=(proxy, client), daemon=True)
        back.start()
        _copy(client, proxy)
        back.join()


def _accept(server: socket.socket, path: str) -> None:
    while True:
        client, _ = server.accept()
        threading.Thread(target=_join, args=(client, path), daemon=True).start()


def main() -> int:
    if len(sys.argv) < 4:
        sys.exit(__doc__)
    path, port, *command = sys.argv[1:]
    server = socket.create_server(("127.0.0.1", int(port)))
    threading.Thread(target=_accept, args=(server, path), daemon=True).start()
    return subprocess.run(command, check=False).returncode


if __name__ == "__main__":
    sys.exit(main())
