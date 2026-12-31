"""A container without a network. Its only way out is the socket of the trial's model proxy.

The runner does not use this yet.
"""

from __future__ import annotations

import contextlib
import os
import re
import select
import selectors
import subprocess
import threading
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import IO, TYPE_CHECKING, cast

from syn_recipe.evals.sandbox import SandboxError
from syn_recipe.runtime import forward

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator

    from syn_recipe.evals.trial_login import Login

_MODEL = "/run/model"
_FORWARD = "/run/forward.py"
_PORT = 8080
# For one command, and for all attempts to remove a container.
_COMMAND_TIMEOUT_S = 60
_REMOVE_TIMEOUT_S = 300
_RETRY_S = 1.0
# How long docker may still finish a creation that was given up.
_LATE_S = 60
# How often a running trial looks whether it should end.
_WATCH_S = 0.5
# Nobody, so not the user that runs the proxy.
_USER = "65534:65534"
# With its digest, so that every trial gets the same one. And never an option of docker.
_IMAGE = re.compile(r"[a-z0-9][a-zA-Z0-9._/:-]*@sha256:[0-9a-f]{64}")
# Docker sets these from the host's own configuration, which can hold a password.
_OTHER_PROXIES = ("HTTP_PROXY", "http_proxy", "FTP_PROXY", "ftp_proxy", "ALL_PROXY", "all_proxy")
_NO_PROXY = ("NO_PROXY", "no_proxy")
# Empty, so that a key in the image never turns a trial on a plan into one that is billed.
_KEYS = (
    *("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "OPENAI_API_KEY", "CODEX_API_KEY"),
    *("GEMINI_API_KEY", "GOOGLE_API_KEY"),
)
# gVisor, and docker's own.
_RUNTIMES = ("runsc", "runc")
# Of what a trial prints. The host keeps it in memory, where no limit of the container holds.
MAX_OUTPUT_BYTES = 32 * 1024 * 1024
_TOO_LONG = "the trial took too long"


@dataclass(frozen=True)
class Output:
    """Not shown in errors, because the agent can print the login that it holds."""

    returncode: int
    stdout: bytes = field(repr=False)
    stderr: bytes = field(repr=False)


@dataclass(frozen=True)
class Container:
    # It needs python3.
    image: str
    # What ``login_proxy.serve`` yields.
    model: Path
    # One of ``_RUNTIMES``. None is what docker is configured to use.
    runtime: str | None = None
    memory_bytes: int = 4 * 1024**3
    cpus: int = 2
    processes: int = 512

    def _options(self) -> list[str]:
        mounts = ((self.model.resolve(), _MODEL), (Path(forward.__file__).resolve(), _FORWARD))
        if any("," in str(source) for source, _ in mounts):
            msg = "docker cannot mount a path with a comma"
            raise SandboxError(msg)
        if min(self.memory_bytes, self.cpus, self.processes) < 1:
            msg = "docker takes a limit below 1 for no limit"
            raise SandboxError(msg)
        if self.runtime not in (None, *_RUNTIMES):
            msg = "this is not a runtime for trials"
            raise SandboxError(msg)
        memory = str(self.memory_bytes)
        proxy = f"http://127.0.0.1:{_PORT}"
        env = {
            "HOME": "/tmp",
            "HTTPS_PROXY": proxy,
            "https_proxy": proxy,
            "NODE_EXTRA_CA_CERTS": f"{_MODEL}/ca.pem",
            **dict.fromkeys((*_OTHER_PROXIES, *_NO_PROXY, *_KEYS), ""),
        }
        return [
            # Interactive, because the login comes through the input.
            *("--init", "--interactive", "--pull", "never"),
            # What the image says about these could start something else, or something more.
            *("--entrypoint", "python3", "--no-healthcheck", "--workdir", "/tmp"),
            *(("--runtime", self.runtime) if self.runtime else ()),
            *("--network", "none", "--user", _USER, "--cap-drop", "ALL"),
            *("--security-opt", "no-new-privileges", "--read-only"),
            # Claude Code runs without starting programs from there. The other two are not tried yet.
            *("--tmpfs", "/tmp:rw,nosuid,nodev,noexec,size=1g", "--log-driver", "none"),
            # The same for both, so there is no swap.
            *("--memory", memory, "--memory-swap", memory),
            *("--cpus", str(self.cpus), "--pids-limit", str(self.processes)),
            *(f"--mount=type=bind,source={a},target={b},readonly" for a, b in mounts),
            *(f"--env={name}={value}" for name, value in env.items()),
        ]

    def run(
        self, argv: list[str], timeout_s: float, login: Login, most: int = MAX_OUTPUT_BYTES
    ) -> Output:
        """Ends it if it takes too long, or prints more than ``most`` bytes on either stream.

        Only ``argv`` gets the login. If the login is in what it printed, nobody gets the output.
        """

        def work(is_over: Callable[[], bool]) -> Output:
            # Not in a variable, because removing the container can fail too. See ``_capture``.
            with self._ready(argv) as command:
                return _checked(_capture(command, timeout_s, most, is_over, login), login)

        return _in_its_own_thread(work)

    @contextlib.contextmanager
    def _ready(self, argv: list[str]) -> Iterator[list[str]]:
        """Yields the command that starts ``argv`` in it. Nothing is left of it afterwards.

        Only for ``run``, which limits what it prints and keeps interrupts away.

        It is created first and started by its id. So one that docker creates too late, after
        this gave up, never runs.
        """
        if not _IMAGE.fullmatch(self.image):
            msg = "the image needs a name and a digest"
            raise SandboxError(msg)
        # Isolated, so that no variable of the image changes what python3 loads.
        inside = ["-I", _FORWARD, f"{_MODEL}/model.sock", str(_PORT), *argv]
        # Of this one only, so that no other container is ever removed.
        label = f"syn-eval-trial={uuid.uuid4().hex}"
        options = [*self._options(), "--label", label]
        _check_volumes(self.image)
        # Until docker says that it is done.
        late_s = _LATE_S
        try:
            made = _docker("create", *options, self.image, *inside)
            if not made.returncode:
                late_s = 0
            # A warning means that docker left out a limit.
            if made.returncode or made.stderr.strip():
                msg = f"no container as asked for: {made.stderr.strip()[:500]}"
                raise SandboxError(msg)
            container = made.stdout.strip()
            _check_mounts(container)
            yield ["docker", "start", "--attach", "--interactive", container]
        finally:
            _remove(label, late_s)


def _checked(output: Output, login: Login) -> Output:
    try:
        login.check(stdout=output.stdout, stderr=output.stderr)
        return output
    finally:
        del output


def _capture(
    command: list[str], timeout_s: float, most: int, is_over: Callable[[], bool], login: Login
) -> Output:
    """Ends ``command`` as soon as one of its streams is longer than ``most``."""
    process = subprocess.Popen(
        command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE
    )
    streams = (cast("IO[bytes]", process.stdout), cast("IO[bytes]", process.stderr))
    texts = (bytearray(), bytearray())
    end = time.monotonic() + timeout_s
    try:
        _hand_over(login, cast("IO[bytes]", process.stdin), end, is_over)
        _read(streams, texts, end, most, is_over)
        code = process.wait(max(0, end - time.monotonic()))
        return Output(code, bytes(texts[0]), bytes(texts[1]))
    except subprocess.TimeoutExpired:
        raise SandboxError(_TOO_LONG) from None
    finally:
        # Only the client. The container itself goes with ``_ready``.
        process.kill()
        process.wait()
        # An error keeps this function's variables for as long as somebody has the error.
        for stream, text in zip(streams, texts, strict=True):
            stream.close()
            text.clear()


def _hand_over(login: Login, target: IO[bytes], end: float, is_over: Callable[[], bool]) -> None:
    """For ``forward``, which starts nothing without it. Docker may never read it."""
    line = bytearray(f"{login.variable}={login.token}\n".encode())
    try:
        # One that has already ended says why in what it printed.
        with contextlib.suppress(BrokenPipeError), target, selectors.DefaultSelector() as selector:
            selector.register(target, selectors.EVENT_WRITE)
            while line:
                _check_going(end, is_over)
                if selector.select(_WATCH_S):
                    # A pipe that is ready takes this much without waiting.
                    del line[: os.write(target.fileno(), line[: select.PIPE_BUF])]
    finally:
        line.clear()


def _read(
    streams: tuple[IO[bytes], IO[bytes]],
    texts: tuple[bytearray, bytearray],
    end: float,
    most: int,
    is_over: Callable[[], bool],
) -> None:
    """Until both have ended. In one thread, so that nothing is left waiting for a stream."""
    with selectors.DefaultSelector() as selector:
        for stream, text in zip(streams, texts, strict=True):
            selector.register(stream, selectors.EVENT_READ, text)
        while selector.get_map():
            _check_going(end, is_over)
            for key, _ in selector.select(min(_WATCH_S, max(0, end - time.monotonic()))):
                if not _take(key.fd, key.data, most):
                    selector.unregister(key.fileobj)


def _check_going(end: float, is_over: Callable[[], bool]) -> None:
    if time.monotonic() >= end:
        raise SandboxError(_TOO_LONG)
    if is_over():
        msg = "the trial was interrupted"
        raise SandboxError(msg)


def _take(stream: int, text: bytearray, most: int) -> bool:
    """Adds what is there to ``text``. False if the stream has ended."""
    before = len(text)
    # One byte more than allowed is enough to know. Not in a variable, see ``_capture``.
    text.extend(os.read(stream, min(65_536, most + 1 - before)))
    if len(text) > most:
        msg = f"the trial printed more than {most} bytes"
        raise SandboxError(msg)
    return len(text) > before


def _in_its_own_thread(work: Callable[[Callable[[], bool]], Output]) -> Output:
    """An interrupt only reaches the main thread, so none can get between the steps of ``work``.

    ``work`` can ask whether it should end: after an interrupt, or if nobody waits for it any more.
    Python itself also waits for it before it ends.
    """
    owner, is_interrupted = threading.current_thread(), threading.Event()
    # Not ``join``: python 3.12 takes a thread for ended once a join of it was interrupted.
    is_done = threading.Event()
    outputs: list[Output] = []
    problems: list[Exception] = []

    def is_over() -> bool:
        # When python ends, a daemon stops for good but still counts as alive.
        is_ending = owner.daemon and not threading.main_thread().is_alive()
        return is_interrupted.is_set() or is_ending or not owner.is_alive()

    def act() -> None:
        try:
            outputs.append(work(is_over))
            # Nobody gets it, and the interrupt would keep it.
            if is_over():
                outputs.clear()
        except Exception as err:
            problems.append(err)
        finally:
            is_done.set()

    try:
        # Said explicitly, because the thread of a daemon is one too, and python drops those.
        threading.Thread(target=act, daemon=False).start()
        interrupt = _wait_out(is_done, is_interrupted)
    except BaseException:
        # Between two steps of this function. The trial ends without being waited for.
        is_interrupted.set()
        outputs.clear()
        raise
    if interrupt:
        outputs.clear()
        raise interrupt from (problems[0] if problems else None)
    if problems:
        raise problems[0]
    return outputs[0]


def _wait_out(
    is_done: threading.Event, is_interrupted: threading.Event
) -> KeyboardInterrupt | None:
    """Waits until it is done, whatever happens. Returns the last interrupt."""
    interrupt: KeyboardInterrupt | None = None
    while not is_done.is_set():
        try:
            is_done.wait()
        except KeyboardInterrupt as err:
            is_interrupted.set()
            interrupt = err
    return interrupt


def _check_volumes(image: str) -> None:
    """An image can declare volumes. They are writable, and no limit holds for them.

    Asked before the container is created, because docker fills them then.
    """
    found = _docker("image", "inspect", "--format", "{{json .Config.Volumes}}", image)
    if found.returncode or found.stdout.strip() not in ("null", "{}"):
        msg = f"the image is not there, or has volumes: {found.stdout.strip()[:200]}"
        raise SandboxError(msg)


def _check_mounts(container: str) -> None:
    """The same for the container itself, however it got them."""
    # RW is what docker made of "readonly".
    kinds = "{{range .Mounts}}{{.Type}}:{{.RW}} {{end}}"
    found = _docker("container", "inspect", "--format", kinds, container)
    if found.returncode or found.stdout.split() != ["bind:false", "bind:false"]:
        msg = f"the container has other mounts than asked for: {found.stdout.strip()[:200]}"
        raise SandboxError(msg)


def _remove(label: str, late_s: float) -> None:
    """Ending ``docker start`` does not end the container, so this does.

    For ``late_s`` it also waits for one that is not there yet. One that docker makes even later
    stays behind. It never ran and costs a little disk space. Clearing such ones automatically
    would mean to remove containers that this did not see being made.
    """
    start = time.monotonic()
    while True:
        # Before asking, because the answer is about that moment.
        is_late = time.monotonic() - start >= late_s
        found = _docker("ps", "--all", "--quiet", "--no-trunc", "--filter", f"label={label}")
        ids = found.stdout.split()
        if ids:
            _docker("rm", "--force", "--volumes", *ids)
        elif found.returncode == 0 and is_late:
            return
        # In every round, because a docker with a problem does not need more work.
        time.sleep(_RETRY_S)
        if time.monotonic() - start > _REMOVE_TIMEOUT_S:
            msg = f"a container with the label {label} may still be running"
            raise SandboxError(msg)


def _docker(*args: str) -> subprocess.CompletedProcess[str]:
    """A command that takes too long has failed, like any other."""
    argv = ["docker", *args]
    try:
        return subprocess.run(
            argv, capture_output=True, text=True, timeout=_COMMAND_TIMEOUT_S, check=False
        )
    except subprocess.TimeoutExpired:
        return subprocess.CompletedProcess(argv, 124, "", "docker did not answer in time")
