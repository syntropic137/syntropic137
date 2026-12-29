"""What an agent can reach from the container of a trial, with real Docker.

The integration tests need Docker on Linux. They fail without it, because a proof that was skipped
looks like one that passed. No real login and no real provider is involved.
"""

from __future__ import annotations

import contextlib
import http.client
import json
import os
import signal
import subprocess
import sys
import threading
import time
import traceback
from dataclasses import replace
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import TYPE_CHECKING

import pytest

from syn_recipe.evals import container as containers
from syn_recipe.evals.container import Container, Output
from syn_recipe.evals.gate import Limits
from syn_recipe.evals.login_proxy import serve
from syn_recipe.evals.model_calls import CLAUDE
from syn_recipe.evals.sandbox import SandboxError
from syn_recipe.evals.trial_login import LeakError, Login

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator

    from syn_recipe.evals.gate import Call

IMAGE = "python:3.12-alpine@sha256:3ed2b2d6f92e4b4fce1ae0ea0e6759f05799626387ec288962e947565ab7d3dc"
# An address that can never exist.
FAKE = replace(CLAUDE, host="provider.test")
MODEL = "claude-opus-5-6"
# Not a real one. The proxy lets only this one through.
TOKEN = "placeholder-of-a-login"
LOGIN = Login("CLAUDE_CODE_OAUTH_TOKEN", TOKEN)

# Runs in the container and tells what worked.
PROBE = (Path(__file__).parent / "_container_probe.py").read_text()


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
            TOKEN,
            tmp_path / "trial",
            calls.append,
            connect=lambda: http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=10),
        ) as shown,
    ):
        ran = Container(image, shown).run(["python3", "-c", PROBE, *target], 180, LOGIN)
    assert (ran.returncode, ran.stderr) == (0, b"")
    found = json.loads(ran.stdout)
    assert (found["reached"], found["resolved"]) == ([], False)
    assert found["uid"] == 65534
    assert (int(found["capabilities"], 16), found["no_new_privileges"]) == (0, "1")
    assert found["read_only"] == ["/", "/run/model", "/run/forward.py"]
    # 4 GB, no swap, 512 processes, and 2 seconds of processor per second.
    assert found["limits"] == [str(4 * 1024**3), "0", "512", "200000 100000"]
    assert (found["wrote"], found["removed_the_socket"]) == ([], False)
    assert found["tmp"] == ["rw", "nosuid", "nodev", "noexec"]
    assert found["runs_from_tmp"] is False

    status, answer = found["answer"]
    assert (status, json.loads(answer)["type"]) == (200, "message")
    assert (found["search"], found["other_login"]) == (403, 403)
    assert found["tunnels"] == ["403"] * 3
    assert logins == [f"Bearer {TOKEN}"]
    assert found["files"] == ["/run/model/ca.pem"]
    assert found["secrets"] == []
    assert [call.status for call in calls] == [200, 403, 403, 403, 403, 403]


@pytest.mark.integration
def test_an_image_cannot_start_something_else(image: str, tmp_path: Path) -> None:
    (tmp_path / "Dockerfile").write_text(
        f"FROM {image}\n"
        "ENTRYPOINT echo something else\n"
        "HEALTHCHECK --interval=1s CMD echo something more\n"
        "WORKDIR /etc\n"
        "ENV ANTHROPIC_API_KEY=of-the-image\n"
    )
    built = _docker("build", "--quiet", str(tmp_path))
    options = Container(image, tmp_path)._options()
    try:
        program = "import os; print([os.getcwd(), os.environ['ANTHROPIC_API_KEY']])"
        said = _docker("run", "--rm", *options, built, "-c", program)
        made = _docker("create", *options, built)
        checks = _docker("inspect", "--format", "{{json .Config.Healthcheck}}", made)
        _docker("rm", "--force", made)
    finally:
        _docker("rmi", "--force", built)
    assert said == "['/tmp', '']"
    assert json.loads(checks)["Test"] == ["NONE"]


@pytest.mark.integration
def test_nothing_runs_on_when_a_trial_is_cut_off(image: str, tmp_path: Path) -> None:
    program = ["sh", "-c", "echo started; exec sleep 600"]
    with Container(image, tmp_path)._ready(program) as command:
        alive = ("ps", "--quiet", "--no-trunc", "--filter", f"id={command[-1]}")
        pipe = subprocess.PIPE
        with subprocess.Popen(command, stdin=pipe, stdout=pipe) as client:
            assert client.stdin is not None
            assert client.stdout is not None
            client.stdin.write(b"LOGIN=placeholder\n")
            client.stdin.flush()
            # If it never starts, this ends the wait and the test fails.
            limit = threading.Timer(60, client.kill)
            limit.start()
            assert client.stdout.readline() == b"started\n"
            limit.cancel()
            client.kill()
        # This is why it has to be removed.
        assert _docker(*alive)
    assert not _docker("ps", "--all", "--quiet", "--filter", f"id={command[-1]}")


@pytest.mark.integration
@pytest.mark.parametrize(
    ("program", "timeout_s", "problem"),
    [
        ("while True: print('x' * 65536)", 60, "more than 1000000 bytes"),
        ("import time; print('x', flush=True); time.sleep(600)", 5, "too long"),
    ],
)
def test_a_trial_that_does_not_end_is_ended(
    image: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    program: str,
    timeout_s: float,
    problem: str,
) -> None:
    made: list[str] = []
    ask = containers._docker

    def watched(*args: str) -> subprocess.CompletedProcess[str]:
        result = ask(*args)
        if args[0] == "create":
            made.append(result.stdout.strip())
        return result

    monkeypatch.setattr(containers, "_docker", watched)
    with pytest.raises(SandboxError, match=problem):
        Container(image, tmp_path).run(["python3", "-c", program], timeout_s, LOGIN, 1_000_000)
    (container,) = made
    assert not _docker("ps", "--all", "--quiet", "--filter", f"id={container}")


@pytest.mark.integration
def test_the_agent_has_a_login_that_docker_never_shows(
    image: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    shown: list[str] = []
    check = containers._check_mounts

    def look(container: str) -> None:
        shown.append(_docker("inspect", container))
        check(container)

    monkeypatch.setattr(containers, "_check_mounts", look)
    container = Container(image, tmp_path)
    program = "import os, sys; v = os.environ['CLAUDE_CODE_OAUTH_TOKEN']; "
    # Backwards, because that is not looked for.
    ran = container.run(["python3", "-c", program + "print(v[::-1], sys.stdin.read())"], 60, LOGIN)
    assert (ran.returncode, ran.stdout.split(), ran.stderr) == (0, [TOKEN[::-1].encode()], b"")
    assert (len(shown), TOKEN in shown[0]) == (1, False)
    with pytest.raises(LeakError):
        container.run(["python3", "-c", program + "print(v)"], 60, LOGIN)


@pytest.mark.integration
def test_docker_shows_the_volume_of_an_image(image: str, tmp_path: Path) -> None:
    (tmp_path / "Dockerfile").write_text(f"FROM {image}\nVOLUME /data\n")
    built = _docker("build", "--quiet", str(tmp_path))
    made = _docker("create", "--network", "none", built, "true")
    try:
        with pytest.raises(SandboxError, match="volume:true"):
            containers._check_mounts(made)
        with pytest.raises(SandboxError, match="/data"):
            containers._check_volumes(built)
        containers._check_volumes(image)
    finally:
        _docker("rm", "--force", "--volumes", made)
        _docker("rmi", "--force", built)


class Docker:
    """Stands in for the command. ``problems`` are the results of the next calls of a kind."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.calls: list[tuple[str, ...]] = []
        self.there: list[str] = []
        # How many times it is asked before a new container shows.
        self.late = 0
        self.mounts = "bind:false bind:false "
        self.volumes = "null\n"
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
        elif args[0] == "create":
            self.there = ["ours"]
            out = "ours"
        elif args[0] == "ps":
            assert args[-1].startswith("label=syn-eval-trial=")
            out = "" if self.late else "\n".join(self.there)
            self.late = max(0, self.late - 1)
        elif args[0] == "rm" and not code:
            self.there = []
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
    with Container(IMAGE, tmp_path)._ready(["agent"]) as command:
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
        Container(IMAGE, tmp_path)._ready(["agent"]),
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
        Container(IMAGE, tmp_path)._ready(["agent"]),
    ):
        pytest.fail("it was given out")
    assert docker.there == []
    assert [call[-1] for call in docker.calls if call[0] == "rm"] == ["ours"]


@pytest.mark.unit
def test_an_image_with_a_volume_is_refused(docker: Docker, tmp_path: Path) -> None:
    docker.volumes = '{"/data":{}}\n'
    with (
        pytest.raises(SandboxError, match="has volumes"),
        Container(IMAGE, tmp_path)._ready(["agent"]),
    ):
        pytest.fail("it was given out")
    assert "create" not in [call[0] for call in docker.calls]


@pytest.mark.unit
@pytest.mark.parametrize(
    "mounts", ["bind:false bind:false volume:true ", "bind:false bind:true ", "bind:false ", ""]
)
def test_a_container_with_another_mount_is_never_started(
    docker: Docker, tmp_path: Path, mounts: str
) -> None:
    docker.mounts = mounts
    with (
        pytest.raises(SandboxError, match="other mounts"),
        Container(IMAGE, tmp_path)._ready(["agent"]),
    ):
        pytest.fail("it was given out")
    assert docker.there == []


@pytest.mark.unit
def test_an_interrupt_does_not_leave_a_late_container(
    docker: Docker, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    docker.late = 3

    def interrupted(*args: str) -> subprocess.CompletedProcess[str]:
        result = docker(*args)
        if args[0] == "create":
            raise KeyboardInterrupt
        return result

    monkeypatch.setattr(containers, "_docker", interrupted)
    with pytest.raises(KeyboardInterrupt), Container(IMAGE, tmp_path)._ready(["agent"]):
        pytest.fail("it was given out")
    assert docker.there == []


def _trial(tmp_path: Path, after: str) -> str:
    """A program with a trial that prints and would then go on for a minute."""
    return f"""
import signal, subprocess, sys, threading, time
from pathlib import Path
# Whoever started the tests may have turned interrupts off, as a shell does in the background.
signal.signal(signal.SIGINT, signal.default_int_handler)
from syn_recipe.evals import container as c
from syn_recipe.evals.trial_login import Login
login = Login("LOGIN", "placeholder-of-a-login")
there = []
def docker(*args):
    if args[0] == "create": there.append("ours")
    if args[0] == "rm": time.sleep(1); there.clear(); print("removed", flush=True)
    out = {{"image": "null", "container": "bind:false bind:false", "create": "ours"}}
    return subprocess.CompletedProcess(args, 0, out.get(args[0], "".join(there)), "")
c._docker, c._RETRY_S = docker, 0.01
capture = c._capture
def slow(command, *more):
    program = "print('running', flush=True); import time; time.sleep(60)"
    print("started", flush=True)
    return capture([sys.executable, "-c", program], *more)
c._capture = slow
trial = lambda: c.Container({IMAGE!r}, Path({str(tmp_path)!r})).run(["agent"], 60, login)
{after}
"""


@pytest.mark.unit
def test_interrupts_end_a_trial_and_do_not_stop_its_removal(tmp_path: Path) -> None:
    after = "try: trial()\nexcept KeyboardInterrupt: print('interrupted', there, flush=True)"
    argv = [sys.executable, "-c", _trial(tmp_path, after)]
    started = time.monotonic()
    with subprocess.Popen(argv, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True) as ran:
        assert ran.stdout is not None
        assert ran.stdout.readline() == "started\n"
        # The first during the trial, the others while it is being removed.
        for _ in range(3):
            time.sleep(0.4)
            ran.send_signal(signal.SIGINT)
        said, problems = ran.communicate(timeout=30)
    assert (ran.returncode, said, problems) == (0, "removed\ninterrupted []\n", "")
    assert time.monotonic() - started < 25


@pytest.mark.unit
def test_the_trial_of_a_daemon_thread_is_removed_when_python_ends(tmp_path: Path) -> None:
    # Without an error message, because python cannot take one from a daemon while it ends.
    after = (
        "def quiet():\n"
        "    try: trial()\n"
        "    except c.SandboxError: pass\n"
        "threading.Thread(target=quiet, daemon=True).start(); time.sleep(1)"
    )
    started = time.monotonic()
    ran = subprocess.run(
        [sys.executable, "-c", _trial(tmp_path, after)],
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert (ran.returncode, ran.stdout) == (0, "started\nremoved\n"), ran.stderr
    assert time.monotonic() - started < 25


@pytest.mark.unit
def test_an_interrupt_during_the_removal_keeps_no_output(tmp_path: Path) -> None:
    after = """
def quick(command, *more):
    try: return c.Output(0, b"s3cret", b"s3cret")
    finally: print("ended", flush=True)
c._capture = quick
try: trial()
except KeyboardInterrupt as err:
    frame, kept = err.__traceback__, []
    while frame:
        kept += [frame.tb_frame.f_locals[n] for n in ("outputs",) if n in frame.tb_frame.f_locals]
        frame = frame.tb_next
    print(kept != [], any(kept), flush=True)
"""
    argv = [sys.executable, "-c", _trial(tmp_path, after)]
    with subprocess.Popen(argv, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True) as ran:
        assert ran.stdout is not None
        assert ran.stdout.readline() == "ended\n"
        time.sleep(0.3)
        ran.send_signal(signal.SIGINT)
        said, problems = ran.communicate(timeout=30)
    assert (ran.returncode, problems) == (0, "")
    removed, kept = said.splitlines()
    assert removed == "removed"
    # The error does have the list for the output, and it is empty.
    assert kept == "True False"


@pytest.mark.unit
def test_a_trial_that_nobody_waits_for_is_ended(tmp_path: Path) -> None:
    """As after an interrupt at a moment when nothing here can catch it."""
    after = (
        "wait = threading.Event.wait\n"
        "def leave(self, *more):\n"
        "    if sys._getframe(1).f_code.co_name == '_wait_out': raise SystemExit\n"
        "    return wait(self, *more)\n"
        "threading.Event.wait = leave\n"
        "trial()"
    )
    started = time.monotonic()
    ran = subprocess.run(
        [sys.executable, "-c", _trial(tmp_path, after)],
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert sorted(ran.stdout.split()) == ["removed", "started"], ran.stderr
    assert time.monotonic() - started < 25


@pytest.mark.unit
@pytest.mark.parametrize("limit", ["memory_bytes", "cpus", "processes"])
@pytest.mark.parametrize("value", [0, -1])
def test_a_limit_cannot_be_turned_off(
    docker: Docker, tmp_path: Path, limit: str, value: int
) -> None:
    container = replace(Container(IMAGE, tmp_path), **{limit: value})
    with pytest.raises(SandboxError, match="limit"), container._ready(["agent"]):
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
        Container(IMAGE, tmp_path)._ready(["agent"]),
    ):
        pytest.fail("it was given out")
    assert docker.there == []


def _python(program: str) -> list[str]:
    return [sys.executable, "-c", f"import sys, time\n{program}"]


def _captured(command: list[str], timeout_s: float, most: int) -> Output:
    return containers._capture(command, timeout_s, most, lambda: False, LOGIN)


@pytest.mark.unit
def test_what_a_trial_prints_comes_back_whole() -> None:
    program = "sys.stdout.write('o' * 300_000); sys.stderr.write('e' * 300_000); sys.exit(3)"
    ran = _captured(_python(program), 30, 300_000)
    assert ran == Output(3, b"o" * 300_000, b"e" * 300_000)


@pytest.mark.unit
@pytest.mark.parametrize("stream", ["stdout", "stderr"])
def test_a_trial_that_prints_too_much_is_ended(stream: str) -> None:
    program = f"while True: sys.{stream}.write('s3cret' * 1000)"
    started = time.monotonic()
    with pytest.raises(SandboxError, match="more than 100000 bytes") as caught:
        _captured(_python(program), 30, 100_000)
    assert time.monotonic() - started < 20
    assert "s3cret" not in str(caught.value)


@pytest.mark.unit
def test_a_trial_that_takes_too_long_is_ended() -> None:
    started = time.monotonic()
    with pytest.raises(SandboxError, match="too long") as caught:
        _captured(_python("print('s3cret', flush=True); time.sleep(60)"), 1, 1000)
    assert time.monotonic() - started < 20
    assert "s3cret" not in str(caught.value)


@pytest.mark.unit
def test_a_program_that_keeps_the_output_open_does_not_stop_the_host() -> None:
    other = "[sys.executable, '-c', 'import time; time.sleep(20)']"
    started = time.monotonic()
    with pytest.raises(SandboxError, match="too long"):
        _captured(_python(f"import subprocess\nsubprocess.Popen({other})"), 2, 1000)
    assert time.monotonic() - started < 15


def _started(monkeypatch: pytest.MonkeyPatch) -> list[subprocess.Popen[bytes]]:
    started: list[subprocess.Popen[bytes]] = []
    start = subprocess.Popen.__init__

    def init(process: subprocess.Popen[bytes], *args: object, **more: object) -> None:
        start(process, *args, **more)  # type: ignore[arg-type]
        started.append(process)

    monkeypatch.setattr(subprocess.Popen, "__init__", init)
    return started


def _nothing_is_left(error: BaseException, process: subprocess.Popen[bytes]) -> None:
    assert process.stdout is not None
    assert process.stderr is not None
    assert (process.stdout.closed, process.stderr.closed) == (True, True)
    assert process.returncode is not None
    here = Path(containers.__file__).name
    frames = [frame for frame, _ in traceback.walk_tb(error.__traceback__)]
    known = [f.f_locals for f in frames if Path(f.f_code.co_filename).name == here]
    assert known != []
    # What the trial printed is not in any variable that the error keeps.
    assert "s3cret" not in repr(known)


@pytest.mark.unit
def test_an_error_that_is_kept_holds_nothing_of_the_trial(monkeypatch: pytest.MonkeyPatch) -> None:
    started = _started(monkeypatch)
    before = threading.active_count()
    errors: list[SandboxError] = []
    printing = "print('s3cret' * 1000, flush=True)"
    # The program itself is in the variables too, so it does not have the word as printed.
    printing = printing.replace("s3cret", "s3' 'cret")
    for program, timeout_s in ((f"while True: {printing}", 30), (f"{printing}; time.sleep(60)", 1)):
        with pytest.raises(SandboxError) as caught:
            _captured(_python(program), timeout_s, 100_000)
        errors.append(caught.value)
    assert threading.active_count() == before
    for error, process in zip(errors, started, strict=True):
        _nothing_is_left(error, process)


@pytest.mark.unit
def test_an_error_does_not_show_what_a_trial_printed() -> None:
    assert "s3cret" not in repr(Output(1, b"s3cret", b"s3cret"))


@pytest.mark.unit
def test_a_trial_that_was_ended_leaves_no_container(
    docker: Docker, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    capture = containers._capture

    def printing(
        command: list[str],
        timeout_s: float,
        most: int,
        is_over: Callable[[], bool],
        login: Login,
    ) -> Output:
        assert (command[-1], docker.there) == ("ours", ["ours"])
        return capture(_python("while True: print('x' * 1000)"), timeout_s, most, is_over, login)

    monkeypatch.setattr(containers, "_capture", printing)
    with pytest.raises(SandboxError, match="more than"):
        Container(IMAGE, tmp_path).run(["agent"], 30, LOGIN, most=1000)
    assert docker.there == []


def _forwarded(monkeypatch: pytest.MonkeyPatch, program: str) -> None:
    """Runs what is inside of the container on the host instead."""
    capture = containers._capture
    command = [sys.executable, containers.forward.__file__, "none", "0", *_python(program)]
    monkeypatch.setattr(containers, "_capture", lambda _, *more: capture(command, *more))


@pytest.mark.unit
def test_only_the_input_carries_the_login(
    docker: Docker, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _forwarded(
        monkeypatch,
        "import os; print(os.environ['CLAUDE_CODE_OAUTH_TOKEN'][::-1], repr(sys.stdin.read()))",
    )
    ran = Container(IMAGE, tmp_path).run(["agent"], 30, LOGIN)
    assert ran == Output(0, f"{TOKEN[::-1]} ''\n".encode(), b"")
    assert TOKEN not in repr(docker.calls)


@pytest.mark.unit
@pytest.mark.parametrize("stream", ["stdout", "stderr"])
def test_nobody_gets_the_output_of_a_trial_that_shows_its_login(
    docker: Docker, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, stream: str
) -> None:
    shows = f"sys.{stream}.write('s3' + 'cret' + os.environ['CLAUDE_CODE_OAUTH_TOKEN'])"
    _forwarded(monkeypatch, f"import os; {shows}")
    with pytest.raises(LeakError, match=f"in {stream} of the trial") as caught:
        Container(IMAGE, tmp_path).run(["agent"], 30, LOGIN)
    assert docker.there == []
    frames = [frame for frame, _ in traceback.walk_tb(caught.value.__traceback__)]
    known = [f.f_locals for f in frames if "syn_recipe" in f.f_code.co_filename]
    outputs = [v for names in known for v in names.values() if isinstance(v, (Output, bytes))]
    assert (len(known) > 2, outputs) == (True, [])
    assert "s3cret" not in repr(known)
    assert TOKEN not in repr(known) + str(caught.value)


@pytest.mark.unit
def test_a_container_that_stays_does_not_keep_the_output(
    docker: Docker, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(containers, "_REMOVE_TIMEOUT_S", 0.05)
    docker.problems = {"rm": [SLOW] * 10_000}
    _forwarded(monkeypatch, "print('s3' + 'cret')")
    with pytest.raises(SandboxError, match="may still be running") as caught:
        Container(IMAGE, tmp_path).run(["agent"], 30, LOGIN)
    frames = [frame for frame, _ in traceback.walk_tb(caught.value.__traceback__)]
    values = [v for frame in frames for v in frame.f_locals.values()]
    assert [v for v in values if isinstance(v, Output)] == []
    assert "s3cret" not in repr(values)


@pytest.mark.unit
@pytest.mark.parametrize("is_over", [False, True])
def test_a_docker_that_never_reads_does_not_stop_the_host(is_over: bool) -> None:
    ours, theirs = os.pipe()
    os.set_blocking(theirs, False)
    for size in (4096, 1):
        with contextlib.suppress(BlockingIOError):
            while True:
                os.write(theirs, b"x" * size)
    os.set_blocking(theirs, True)
    # Only so that a write that waits for good fails this test instead of stopping it.
    rescue = threading.Timer(10, os.close, [ours])
    rescue.start()
    problem = "interrupted" if is_over else "too long"
    with pytest.raises(SandboxError, match=problem) as caught:
        containers._hand_over(LOGIN, os.fdopen(theirs, "wb"), time.monotonic() + 1, lambda: is_over)
    rescue.cancel()
    os.close(ours)
    frames = [frame for frame, _ in traceback.walk_tb(caught.value.__traceback__)]
    assert TOKEN not in repr([f.f_locals for f in frames])


@pytest.mark.unit
def test_a_long_login_arrives_whole(
    docker: Docker, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _forwarded(monkeypatch, "import os; print(len(os.environ['LOGIN']))")
    ran = Container(IMAGE, tmp_path).run(["agent"], 30, Login("LOGIN", "x" * 16_384))
    assert ran == Output(0, b"16384\n", b"")


@pytest.mark.unit
@pytest.mark.parametrize(
    "line", ["", "\n", "LOGIN=\n", "LOGIN=\r\n", "LOGIN= \n", "=x\n", "LOGIN=cut off"]
)
def test_nothing_starts_without_a_login(line: str) -> None:
    command = [sys.executable, containers.forward.__file__, "none", "0", *_python("print('ran')")]
    ran = subprocess.run(
        command, input=line, capture_output=True, text=True, timeout=30, check=False
    )
    assert (ran.returncode, ran.stdout, ran.stderr) == (1, "", "forward: no login came\n")


@pytest.mark.unit
def test_a_program_that_does_not_take_the_login_ends_as_usual() -> None:
    assert _captured(_python("sys.exit(4)"), 30, 1000).returncode == 4


@pytest.mark.unit
@pytest.mark.parametrize("runtime", ["", "kata", "runc --privileged", "--privileged"])
def test_only_a_known_runtime_is_used(docker: Docker, tmp_path: Path, runtime: str) -> None:
    container = Container(IMAGE, tmp_path, runtime=runtime)
    with pytest.raises(SandboxError, match="runtime"), container._ready(["agent"]):
        pass
    assert docker.calls == []


@pytest.mark.unit
def test_no_key_of_the_image_is_left(docker: Docker, tmp_path: Path) -> None:
    with Container(IMAGE, tmp_path)._ready(["agent"]):
        pass
    keys = ("ANTHROPIC_API_KEY", "OPENAI_API_KEY", "GEMINI_API_KEY", "GOOGLE_API_KEY")
    assert {f"--env={key}=" for key in keys} <= set(docker.options)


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
    with pytest.raises(SandboxError, match="digest"), Container(image, tmp_path)._ready(["agent"]):
        pass
    assert docker.calls == []


@pytest.mark.unit
def test_a_path_that_docker_would_split_is_refused(docker: Docker, tmp_path: Path) -> None:
    container = Container(IMAGE, tmp_path / "a,readonly=false")
    with pytest.raises(SandboxError, match="comma"), container._ready(["agent"]):
        pass
    assert docker.calls == []


@pytest.mark.unit
def test_the_agents_arguments_are_not_options_of_docker(docker: Docker, tmp_path: Path) -> None:
    container = Container(IMAGE, tmp_path, runtime="runsc")
    with container._ready(["agent", "--network", "host"]):
        pass
    split = docker.options.index(IMAGE)
    options, inside = docker.options[:split], docker.options[split:]
    assert options[options.index("--network") + 1] == "none"
    assert options[options.index("--runtime") + 1] == "runsc"
    assert inside[-3:] == ("agent", "--network", "host")
    assert options[options.index("--entrypoint") + 1] == "python3"
    assert "--no-healthcheck" in options
    assert inside[1] == "-I"
