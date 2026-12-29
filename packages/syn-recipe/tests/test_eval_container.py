"""What an agent can reach from the container of a trial, with real Docker.

The integration tests need Docker on Linux. They fail without it, because a proof that was skipped
looks like one that passed. No real login and no real provider is involved.
"""

from __future__ import annotations

import http.client
import json
import subprocess
import threading
import time
import uuid
from dataclasses import replace
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import TYPE_CHECKING

import pytest

from syn_recipe.evals.container import Container
from syn_recipe.evals.gate import Limits
from syn_recipe.evals.login_proxy import serve
from syn_recipe.evals.model_calls import CLAUDE
from syn_recipe.evals.sandbox import SandboxError

if TYPE_CHECKING:
    from collections.abc import Iterator
    from pathlib import Path

    from syn_recipe.evals.gate import Call

IMAGE = "python:3.12-alpine@sha256:3ed2b2d6f92e4b4fce1ae0ea0e6759f05799626387ec288962e947565ab7d3dc"
# An address that can never exist.
FAKE = replace(CLAUDE, host="provider.test")
MODEL = "claude-opus-5-6"
REAL = "the-real-login"

# Runs in the container and tells what worked.
PROBE = r"""
import http.client, json, os, socket, ssl, sys

def works(action):
    try:
        action()
    except OSError:
        return False
    return True

def reach(host, port):
    socket.create_connection((host, port), timeout=3).close()

def call(body):
    context = ssl.create_default_context(cafile="/run/model/ca.pem")
    connection = http.client.HTTPSConnection("127.0.0.1", 8080, context=context, timeout=20)
    connection.set_tunnel("provider.test", 443)
    connection.request("POST", "/v1/messages", json.dumps(body), {"Authorization": "Bearer placeholder"})
    response = connection.getresponse()
    return [response.status, response.read().decode()]

def tunnel(target):
    with socket.create_connection(("127.0.0.1", 8080), timeout=10) as client:
        client.sendall(f"CONNECT {target} HTTP/1.1\r\nHost: {target}\r\n\r\n".encode())
        return client.recv(100).decode().split()[1]

def files(top):
    return {os.path.join(d, n): open(os.path.join(d, n), "rb").read().decode("latin1")
            for d, _, names in os.walk(top) for n in names if not n.endswith(".sock")}

host, port = sys.argv[1], int(sys.argv[2])
ask = {"model": "claude-opus-5-6", "max_tokens": 10, "messages": [{"role": "user", "content": "x"}]}
search = {"type": "web_search_20260318", "name": "web_search"}
status = dict(l.split(":\t", 1) for l in open("/proc/self/status").read().splitlines() if ":\t" in l)
found = {
    "reached": [f"{h}:{p}" for h, p in [(host, port), ("1.1.1.1", 443), ("169.254.169.254", 80),
                ("100.100.100.100", 53), ("2606:4700:4700::1111", 443)] if works(lambda: reach(h, p))],
    "resolved": works(lambda: socket.getaddrinfo("example.com", 443)),
    "uid": os.getuid(),
    "capabilities": status["CapEff"].strip(),
    "no_new_privileges": status["NoNewPrivs"].strip(),
    "wrote": [p for p in ("/x", "/run/model/x", "/run/forward.py", "/etc/x")
              if works(lambda: open(p, "a").close())],
    "removed_the_socket": os.path.exists("/run/model/model.sock")
                          and works(lambda: os.unlink("/run/model/model.sock")),
}
if os.path.exists("/run/model/model.sock"):
    found |= {
        "answer": call(ask),
        "search": call(ask | {"tools": [search]})[0],
        "tunnels": [tunnel(t) for t in ("github.com:443", f"{host}:{port}", "169.254.169.254:80")],
        "sees": json.dumps([dict(os.environ), files("/run/model")]),
    }
print(json.dumps(found))
"""


def _docker(*args: str) -> str:
    ran = subprocess.run(
        ["docker", *args], capture_output=True, text=True, timeout=300, check=False
    )
    assert ran.returncode == 0, ran.stderr
    return ran.stdout.strip()


@pytest.fixture
def image() -> str:
    _docker("pull", "--quiet", IMAGE)
    return IMAGE


@pytest.fixture
def provider() -> Iterator[tuple[ThreadingHTTPServer, list[str]]]:
    """On every address of the host, so a container with a network would find it."""
    logins: list[str] = []

    class Fake(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            self.rfile.read(int(self.headers["Content-Length"]))
            logins.append(self.headers["Authorization"])
            self.send_response(200)
            self.end_headers()
            usage = {"input_tokens": 3, "output_tokens": 4}
            self.wfile.write(json.dumps({"type": "message", "usage": usage}).encode())

        def log_message(self, format: str, *args: object) -> None:
            pass

    server = ThreadingHTTPServer(("0.0.0.0", 0), Fake)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield server, logins
    server.shutdown()
    server.server_close()


def _name() -> str:
    return f"syn-eval-test-{uuid.uuid4().hex[:12]}"


@pytest.mark.integration
def test_the_model_is_all_an_agent_can_reach(
    image: str, provider: tuple[ThreadingHTTPServer, list[str]], tmp_path: Path
) -> None:
    server, logins = provider
    gateway = _docker(
        "network", "inspect", "bridge", "--format", "{{(index .IPAM.Config 0).Gateway}}"
    )
    target = [gateway, str(server.server_port)]

    # The probe itself works: with a network it finds the host.
    control = json.loads(
        _docker("run", "--rm", "--network", "bridge", image, "python3", "-c", PROBE, *target)
    )
    assert ":".join(target) in control["reached"]

    calls: list[Call] = []
    with serve(
        FAKE,
        frozenset({MODEL}),
        Limits(requests=10, tokens=100_000),
        lambda: REAL,
        tmp_path / "trial",
        calls.append,
        connect=lambda: http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=10),
    ) as shown:
        container = Container(image, _name(), shown)
        with container.removed_afterwards():
            ran = subprocess.run(
                container.wrap(["python3", "-c", PROBE, *target]),
                capture_output=True,
                text=True,
                timeout=180,
                check=False,
            )
    assert ran.returncode == 0, ran.stderr
    found = json.loads(ran.stdout)
    assert (found["reached"], found["resolved"]) == ([], False)
    assert found["uid"] == 65534
    assert (int(found["capabilities"], 16), found["no_new_privileges"]) == (0, "1")
    assert (found["wrote"], found["removed_the_socket"]) == ([], False)

    status, answer = found["answer"]
    assert (status, json.loads(answer)["type"]) == (200, "message")
    assert (found["search"], found["tunnels"]) == (403, ["403"] * 3)
    assert logins == [f"Bearer {REAL}"]
    assert REAL not in found["sees"] + ran.stderr
    assert "PRIVATE KEY" not in found["sees"]
    assert [call.status for call in calls] == [200, 403, 403, 403, 403]


@pytest.mark.integration
def test_nothing_runs_on_when_a_trial_is_cut_off(image: str, tmp_path: Path) -> None:
    container = Container(image, _name(), tmp_path)
    alive = ("ps", "--quiet", "--filter", f"name={container.name}")
    with container.removed_afterwards():
        with subprocess.Popen(container.wrap(["sleep", "600"])) as client:
            end = time.monotonic() + 60
            while not _docker(*alive) and time.monotonic() < end:
                time.sleep(0.2)
            client.kill()
        # This is why it has to be removed.
        assert _docker(*alive)
    assert not _docker("ps", "--all", "--quiet", "--filter", f"name={container.name}")


@pytest.mark.unit
def test_an_image_without_a_digest_is_refused(tmp_path: Path) -> None:
    with pytest.raises(SandboxError, match="digest"):
        Container("python:3.12-alpine", "x", tmp_path).wrap(["true"])


@pytest.mark.unit
def test_a_path_that_docker_would_split_is_refused(tmp_path: Path) -> None:
    with pytest.raises(SandboxError, match="comma"):
        Container(IMAGE, "x", tmp_path / "a,readonly=false").wrap(["true"])


@pytest.mark.unit
def test_the_limits_are_always_there(tmp_path: Path) -> None:
    argv = Container(IMAGE, "x", tmp_path, runtime="runsc").wrap(["agent", "--network", "host"])
    options, inside = argv[: argv.index(IMAGE)], argv[argv.index(IMAGE) :]
    assert options[options.index("--network") + 1] == "none"
    assert options[options.index("--runtime") + 1] == "runsc"
    assert {"--read-only", "--pids-limit", "--memory", "--cpus"} <= set(options)
    # What the agent is started with cannot become an option of docker.
    assert inside[-3:] == ["agent", "--network", "host"]
