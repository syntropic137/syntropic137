"""forward SOCKET PORT COMMAND...: run a command that finds a Unix socket at 127.0.0.1:PORT.

For a container without a network, whose programs only know proxies with a port. It passes bytes
and looks at none of them. It ends with the command and has its exit code.

The first line of its input is ``NAME=LOGIN``, a variable for the command. It comes this way because
docker would show and keep one that is in its options. Without it the command does not start.
"""

import contextlib
import os
import socket
import subprocess
import sys
import threading
import time

# As many as the proxy takes. A client above that is closed at once and costs no thread.
MAX_CONNECTIONS = 32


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


def _serve(client: socket.socket, path: str, free: threading.BoundedSemaphore) -> None:
    try:
        # No thread for the way back: the command may have used up what the container allows.
        with client, contextlib.suppress(RuntimeError):
            _join(client, path)
    finally:
        free.release()


def _accept(server: socket.socket, path: str) -> None:
    """Nothing that the command does may end this, or it could not reach its model again."""
    free = threading.BoundedSemaphore(MAX_CONNECTIONS)
    while True:
        try:
            client, _ = server.accept()
        except OSError:
            # Too many open files. Trying again at once would only use up the processor.
            time.sleep(0.1)
            continue
        if not free.acquire(blocking=False):
            client.close()
            continue
        try:
            threading.Thread(target=_serve, args=(client, path, free), daemon=True).start()
        except RuntimeError:
            free.release()
            client.close()


def _login() -> dict[str, str]:
    line = sys.stdin.buffer.readline().decode("ascii")
    name, _, login = line.removesuffix("\n").partition("=")
    # Without its end it may have been cut off.
    if not (name and login and line.endswith("\n")):
        sys.exit("forward: no login came")
    return {name: login}


def main() -> int:
    if len(sys.argv) < 4:
        sys.exit(__doc__)
    path, port, *command = sys.argv[1:]
    env = {**os.environ, **_login()}
    server = socket.create_server(("127.0.0.1", int(port)))
    threading.Thread(target=_accept, args=(server, path), daemon=True).start()
    return subprocess.run(command, env=env, stdin=subprocess.DEVNULL, check=False).returncode


if __name__ == "__main__":
    sys.exit(main())
