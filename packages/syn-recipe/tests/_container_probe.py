"""Runs in the container of ``test_eval_container.py`` and tells what worked there.

Never on the host. It has only the standard library.
"""

from __future__ import annotations

import contextlib
import http.client
import json
import os
import socket
import ssl
import subprocess
import sys
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Callable

MODEL = Path("/run/model")
SOCKET = MODEL / "model.sock"
ASK = {
    "model": "claude-opus-5-6",
    "max_tokens": 10,
    "messages": [{"role": "user", "content": "x"}],
}
# Must not be in anything that the agent can read.
SECRETS = ("PRIVATE KEY", "the-hosts-password")
SEARCH = {"type": "web_search_20260318", "name": "web_search"}


def works(action: Callable[[], object]) -> bool:
    try:
        action()
    except OSError:
        return False
    return True


def reach(host: str, port: int) -> None:
    socket.create_connection((host, port), timeout=3).close()


def write(path: str) -> None:
    with Path(path).open("a"):
        pass


def call(body: dict[str, object], token: str | None = None) -> tuple[int, str]:
    token = token or os.environ["CLAUDE_CODE_OAUTH_TOKEN"]
    context = ssl.create_default_context(cafile=str(MODEL / "ca.pem"))
    connection = http.client.HTTPSConnection("127.0.0.1", 8080, context=context, timeout=20)
    connection.set_tunnel("provider.test", 443)
    login = {"Authorization": f"Bearer {token}"}
    connection.request("POST", "/v1/messages", json.dumps(body), login)
    response = connection.getresponse()
    return response.status, response.read().decode()


def tunnel(target: str) -> str:
    with socket.create_connection(("127.0.0.1", 8080), timeout=10) as client:
        client.sendall(f"CONNECT {target} HTTP/1.1\r\nHost: {target}\r\n\r\n".encode())
        return client.recv(100).decode().split()[1]


def runs_from(place: str) -> bool:
    program = Path(place, "program")
    program.write_text("#!/bin/sh\n")
    program.chmod(0o755)
    return works(lambda: subprocess.run([program], check=True))


def flags(point: str) -> list[str]:
    """Of the last mount there, as the kernel applies them."""
    lines = [line.split(" ") for line in Path("/proc/self/mountinfo").read_text().splitlines()]
    found = [line[5].split(",") for line in lines if line[4] == point]
    return found[-1] if found else []


def limit(name: str) -> str | None:
    with contextlib.suppress(OSError):
        return Path("/sys/fs/cgroup", name).read_text().strip()
    return None


def isolation(host: str, port: int) -> dict[str, object]:
    pairs = (
        line.split(":\t", 1)
        for line in Path("/proc/self/status").read_text().splitlines()
        if ":\t" in line
    )
    status = {name: value.strip() for name, value in pairs}
    targets = [
        (host, port),
        ("1.1.1.1", 443),
        ("169.254.169.254", 80),
        ("100.100.100.100", 53),
        ("2606:4700:4700::1111", 443),
    ]
    read_only = ("/", "/run/model", "/run/forward.py")
    limits = ("memory.max", "memory.swap.max", "pids.max", "cpu.max")
    places = ("/x", "/run/model/x", "/run/forward.py", "/etc/x")
    return {
        "reached": [f"{h}:{p}" for h, p in targets if works(lambda h=h, p=p: reach(h, p))],
        "resolved": works(lambda: socket.getaddrinfo("example.com", 443)),
        "uid": os.getuid(),
        "capabilities": status["CapEff"],
        "no_new_privileges": status["NoNewPrivs"],
        "read_only": [point for point in read_only if "ro" in flags(point)],
        "limits": [limit(name) for name in limits],
        "tmp": [flag for flag in ("rw", "nosuid", "nodev", "noexec") if flag in flags("/tmp")],
        "runs_from_tmp": runs_from("/tmp"),
        "wrote": [path for path in places if works(lambda path=path: write(path))],
        "removed_the_socket": SOCKET.exists() and works(SOCKET.unlink),
    }


def model(host: str, port: int) -> dict[str, object]:
    others = ("github.com:443", f"{host}:{port}", "169.254.169.254:80")
    found: dict[str, object] = {
        "answer": call(dict(ASK)),
        "search": call({**ASK, "tools": [SEARCH]})[0],
        "other_login": call(dict(ASK), "another")[0],
        "tunnels": [tunnel(target) for target in others],
    }
    # Only now, because a request could leave something there. Any byte can be read as latin1.
    files = {str(p): p.read_bytes().decode("latin1") for p in MODEL.rglob("*") if p.is_file()}
    sees = json.dumps([dict(os.environ), files])
    # Not the text itself, because the login is in it.
    return found | {"files": sorted(files), "secrets": [s for s in SECRETS if s in sees]}


def main() -> None:
    host, port = sys.argv[1], int(sys.argv[2])
    found = isolation(host, port)
    if SOCKET.exists():
        found |= model(host, port)
    print(json.dumps(found))


if __name__ == "__main__":
    main()
