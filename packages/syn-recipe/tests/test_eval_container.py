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
from dataclasses import replace
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import TYPE_CHECKING

import pytest

from syn_recipe.evals import container as containers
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

def flags(point):
    # Of the last mount there, as the kernel applies them.
    lines = [l.split(" ") for l in open("/proc/self/mountinfo") if l.split(" ")[4] == point]
    return lines[-1][5].split(",") if lines else []

def limit(name):
    try:
        return open(f"/sys/fs/cgroup/{name}").read().strip()
    except OSError:
        return None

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
    "read_only": [p for p in ("/", "/run/model", "/run/forward.py") if "ro" in flags(p)],
    "limits": [limit(n) for n in ("memory.max", "memory.swap.max", "pids.max", "cpu.max")],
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


@pytest.mark.integration
def test_the_model_is_all_an_agent_can_reach(
    image: str,
    provider: tuple[ThreadingHTTPServer, list[str]],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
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

    # A host whose docker hands its own proxies to every container.
    settings = tmp_path / "docker"
    settings.mkdir()
    secret = "http://user:the-hosts-password@proxy.test"
    names = ("httpProxy", "httpsProxy", "ftpProxy", "allProxy", "noProxy")
    config = {"proxies": {"default": dict.fromkeys(names, secret)}}
    (settings / "config.json").write_text(json.dumps(config))
    monkeypatch.setenv("DOCKER_CONFIG", str(settings))
    leaked = _docker("run", "--rm", "--network", "none", image, "env")
    assert "the-hosts-password" in leaked

    calls: list[Call] = []
    with (
        serve(
            FAKE,
            frozenset({MODEL}),
            Limits(requests=10, tokens=100_000),
            lambda: REAL,
            tmp_path / "trial",
            calls.append,
            connect=lambda: http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=10),
        ) as shown,
        Container(image, shown).ready(["python3", "-c", PROBE, *target]) as command,
    ):
        ran = subprocess.run(command, capture_output=True, text=True, timeout=180, check=False)
    assert ran.returncode == 0, ran.stderr
    found = json.loads(ran.stdout)
    assert (found["reached"], found["resolved"]) == ([], False)
    assert found["uid"] == 65534
    assert (int(found["capabilities"], 16), found["no_new_privileges"]) == (0, "1")
    assert found["read_only"] == ["/", "/run/model", "/run/forward.py"]
    # 4 GB, no swap, 512 processes, and 2 seconds of processor per second.
    assert found["limits"] == [str(4 * 1024**3), "0", "512", "200000 100000"]
    assert (found["wrote"], found["removed_the_socket"]) == ([], False)

    status, answer = found["answer"]
    assert (status, json.loads(answer)["type"]) == (200, "message")
    assert (found["search"], found["tunnels"]) == (403, ["403"] * 3)
    assert logins == [f"Bearer {REAL}"]
    assert REAL not in found["sees"] + ran.stderr
    assert "PRIVATE KEY" not in found["sees"]
    assert "the-hosts-password" not in found["sees"]
    assert [call.status for call in calls] == [200, 403, 403, 403, 403]


@pytest.mark.integration
def test_nothing_runs_on_when_a_trial_is_cut_off(image: str, tmp_path: Path) -> None:
    with Container(image, tmp_path).ready(["sleep", "600"]) as command:
        alive = ("ps", "--quiet", "--no-trunc", "--filter", f"id={command[-1]}")
        with subprocess.Popen(command) as client:
            end = time.monotonic() + 60
            while not _docker(*alive) and time.monotonic() < end:
                time.sleep(0.2)
            client.kill()
        # This is why it has to be removed.
        assert _docker(*alive)
    assert not _docker("ps", "--all", "--quiet", "--filter", f"id={command[-1]}")


@pytest.mark.integration
def test_docker_shows_the_volume_of_an_image(image: str, tmp_path: Path) -> None:
    (tmp_path / "Dockerfile").write_text(f"FROM {image}\nVOLUME /data\n")
    built = _docker("build", "--quiet", str(tmp_path))
    made = _docker("create", "--network", "none", built, "true")
    try:
        with pytest.raises(SandboxError, match="other mounts"):
            containers._check_mounts(made)
        with pytest.raises(SandboxError, match="/data"):
            containers._check_volumes(built)
        containers._check_volumes(image)
    finally:
        _docker("rm", "--force", "--volumes", made)
        _docker("rmi", "--force", built)


@pytest.mark.integration
def test_docker_finds_what_never_ran(image: str, monkeypatch: pytest.MonkeyPatch) -> None:
    # Labels of its own, so that a trial on the same machine is left alone.
    monkeypatch.setattr(containers, "_TRIAL", "syn-eval-test")
    options = ("--network", "none", "--label", "syn-eval-test=x")
    old = _docker("create", *options, "--label", "syn-eval-made=1000000000", image, "true")
    # Its label pretends to be the new one below, as far as a label can know its id.
    sly = _docker("create", *options, "--label", "syn-eval-made=1\nx 1", image, "true")
    new = _docker("create", *options, "--label", f"syn-eval-made={int(time.time())}", image, "true")
    try:
        containers._remove_stale()
        left = _docker("ps", "--all", "--quiet", "--no-trunc", "--filter", "label=syn-eval-test")
        assert sorted(left.split()) == sorted([new, sly])
    finally:
        subprocess.run(["docker", "rm", "--force", old, new, sly], capture_output=True, check=False)


class Docker:
    """Stands in for the command. ``problems`` are the results of the next calls of a kind."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.calls: list[tuple[str, ...]] = []
        self.there: list[str] = []
        # How many times it is asked before a new container shows.
        self.late = 0
        self.mounts = "bind bind "
        self.volumes = "null\n"
        self.never_ran: dict[str, str] = {}
        self.problems: dict[str, list[tuple[int, str]]] = {}
        monkeypatch.setattr(containers, "_docker", self)
        monkeypatch.setattr(containers, "_RETRY_S", 0.001)
        monkeypatch.setattr(containers, "_LATE_S", 0.05)

    def __call__(self, *args: str) -> subprocess.CompletedProcess[str]:
        self.calls.append(args)
        problems = self.problems.get(args[0])
        code, said = problems.pop(0) if problems else (0, "")
        out = ""
        if args[0] == "image":
            out = self.volumes
        elif args[0] == "container":
            out = self.mounts
        elif "status=created" in args:
            pairs = self.never_ran.items()
            out = "\n".join(f"{json.dumps(name)} {json.dumps(made)}" for name, made in pairs)
        elif args[0] == "create":
            self.there = ["ours"]
            out = "ours"
        elif args[0] == "ps":
            assert args[-1].startswith("label=syn-eval-trial=")
            out = "" if self.late else "\n".join(self.there)
            self.late = max(0, self.late - 1)
        elif args[0] == "rm" and "--force" in args and not code:
            self.there = []
        elif args[0] == "rm" and not code:
            del self.never_ran[args[-1]]
        return subprocess.CompletedProcess(args, code, "" if code else out, said)

    @property
    def options(self) -> tuple[str, ...]:
        return next(call for call in self.calls if call[0] == "create")


@pytest.fixture
def docker(monkeypatch: pytest.MonkeyPatch) -> Docker:
    return Docker(monkeypatch)


SLOW = (124, "docker did not answer in time")


@pytest.mark.unit
def test_removing_is_tried_again_until_docker_says_it_is_gone(
    docker: Docker, tmp_path: Path
) -> None:
    docker.problems = {"rm": [SLOW, (1, "busy")], "ps": [SLOW]}
    with Container(IMAGE, tmp_path).ready(["agent"]) as command:
        assert command == ["docker", "start", "--attach", "--interactive", "ours"]
    assert docker.there == []
    assert [call[-1] for call in docker.calls if call[0] == "rm"] == ["ours"] * 3


@pytest.mark.unit
def test_a_container_that_cannot_be_removed_is_an_error(
    docker: Docker, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(containers, "_REMOVE_TIMEOUT_S", 0.05)
    docker.problems = {"rm": [SLOW] * 10_000}
    with (
        pytest.raises(SandboxError, match="may still be running"),
        Container(IMAGE, tmp_path).ready(["agent"]),
    ):
        pass
    assert [call[0] for call in docker.calls].count("rm") > 1
    assert docker.there == ["ours"]


@pytest.mark.unit
def test_a_container_that_docker_makes_too_late_is_removed_as_well(
    docker: Docker, tmp_path: Path
) -> None:
    docker.problems = {"create": [SLOW]}
    docker.late = 3
    with (
        pytest.raises(SandboxError, match="as asked for"),
        Container(IMAGE, tmp_path).ready(["agent"]),
    ):
        pytest.fail("it was given out")
    assert docker.there == []
    assert [call[-1] for call in docker.calls if call[0] == "rm"] == ["ours"]


@pytest.mark.unit
def test_what_an_earlier_trial_left_unstarted_is_removed(docker: Docker, tmp_path: Path) -> None:
    now = int(time.time())
    old, new, odd, sly = (digit * 64 for digit in "abcd")
    docker.never_ran = {
        old: str(now - 7200),
        new: str(now),
        odd: "",
        # A label that pretends to be another container.
        sly: f'1"\n"{new}" "1',
    }
    with Container(IMAGE, tmp_path).ready(["agent"]):
        pass
    assert list(docker.never_ran) == [new, odd, sly]


@pytest.mark.unit
def test_an_image_with_a_volume_is_refused(docker: Docker, tmp_path: Path) -> None:
    docker.volumes = '{"/data":{}}\n'
    with (
        pytest.raises(SandboxError, match="has volumes"),
        Container(IMAGE, tmp_path).ready(["agent"]),
    ):
        pytest.fail("it was given out")
    assert "create" not in [call[0] for call in docker.calls]


@pytest.mark.unit
def test_a_container_with_another_mount_is_never_started(docker: Docker, tmp_path: Path) -> None:
    docker.mounts = "bind bind volume "
    with (
        pytest.raises(SandboxError, match="other mounts"),
        Container(IMAGE, tmp_path).ready(["agent"]),
    ):
        pytest.fail("it was given out")
    assert docker.there == []


@pytest.mark.unit
@pytest.mark.parametrize("limit", ["memory_bytes", "cpus", "processes"])
@pytest.mark.parametrize("value", [0, -1])
def test_a_limit_cannot_be_turned_off(
    docker: Docker, tmp_path: Path, limit: str, value: int
) -> None:
    container = replace(Container(IMAGE, tmp_path), **{limit: value})
    with pytest.raises(SandboxError, match="limit"), container.ready(["agent"]):
        pass
    assert docker.calls == []


@pytest.mark.unit
@pytest.mark.parametrize("problem", [SLOW, (0, "WARNING: no swap limit")])
def test_a_container_that_is_not_as_asked_for_is_never_started(
    docker: Docker, tmp_path: Path, problem: tuple[int, str]
) -> None:
    docker.problems = {"create": [problem]}
    with (
        pytest.raises(SandboxError, match="as asked for"),
        Container(IMAGE, tmp_path).ready(["agent"]),
    ):
        pytest.fail("it was given out")
    assert docker.there == []


@pytest.mark.unit
def test_a_slow_docker_is_a_failed_command(monkeypatch: pytest.MonkeyPatch) -> None:
    def slow(argv: list[str], **_: object) -> None:
        raise subprocess.TimeoutExpired(argv, 1)

    monkeypatch.setattr(subprocess, "run", slow)
    assert containers._docker("ps").returncode == 124


@pytest.mark.unit
@pytest.mark.parametrize(
    "image",
    [
        "python:3.12-alpine",
        "python@sha256:invalid",
        f"--label=x@sha256:{'0' * 64}",
        f"python@sha256:{'0' * 64}\n",
    ],
)
def test_only_an_image_with_a_digest_is_used(docker: Docker, tmp_path: Path, image: str) -> None:
    with pytest.raises(SandboxError, match="digest"), Container(image, tmp_path).ready(["agent"]):
        pass
    assert docker.calls == []


@pytest.mark.unit
def test_a_path_that_docker_would_split_is_refused(docker: Docker, tmp_path: Path) -> None:
    container = Container(IMAGE, tmp_path / "a,readonly=false")
    with pytest.raises(SandboxError, match="comma"), container.ready(["agent"]):
        pass
    assert docker.calls == []


@pytest.mark.unit
def test_the_agents_arguments_are_not_options_of_docker(docker: Docker, tmp_path: Path) -> None:
    container = Container(IMAGE, tmp_path, runtime="runsc")
    with container.ready(["agent", "--network", "host"]):
        pass
    split = docker.options.index(IMAGE)
    options, inside = docker.options[:split], docker.options[split:]
    assert options[options.index("--network") + 1] == "none"
    assert options[options.index("--runtime") + 1] == "runsc"
    assert inside[-3:] == ("agent", "--network", "host")
