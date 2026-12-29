"""A container without a network. Its only way out is the socket of the trial's model proxy.

The runner does not use this yet.
"""

from __future__ import annotations

import contextlib
import re
import subprocess
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

from syn_recipe.evals.sandbox import SandboxError
from syn_recipe.runtime import forward

if TYPE_CHECKING:
    from collections.abc import Iterator

_MODEL = "/run/model"
_FORWARD = "/run/forward.py"
_PORT = 8080
# For one command, and for all attempts to remove a container.
_COMMAND_TIMEOUT_S = 60
_REMOVE_TIMEOUT_S = 300
_RETRY_S = 1.0
# How long docker may still finish a creation that was given up.
_LATE_S = 60
# A container that was not started by then belongs to no trial any more.
_STALE_S = 3600
_TRIAL = "syn-eval-trial"
_MADE = "syn-eval-made"
_STALE = re.compile(r'"(?P<id>[0-9a-f]{64})" "(?P<made>[0-9]{1,12})"')
# Nobody, so not the user that runs the proxy.
_USER = "65534:65534"
# With its digest, so that every trial gets the same one. And never an option of docker.
_IMAGE = re.compile(r"[a-z0-9][a-zA-Z0-9._/:-]*@sha256:[0-9a-f]{64}")
# Docker sets these from the host's own configuration, which can hold a password.
_OTHER_PROXIES = ("HTTP_PROXY", "http_proxy", "FTP_PROXY", "ftp_proxy", "ALL_PROXY", "all_proxy")
_NO_PROXY = ("NO_PROXY", "no_proxy")


@dataclass(frozen=True)
class Container:
    # It needs python3.
    image: str
    # What ``login_proxy.serve`` yields.
    model: Path
    # "runsc" is gVisor. None is Docker's own.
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
        memory = str(self.memory_bytes)
        proxy = f"http://127.0.0.1:{_PORT}"
        env = {
            "HOME": "/tmp",
            "HTTPS_PROXY": proxy,
            "https_proxy": proxy,
            "NODE_EXTRA_CA_CERTS": f"{_MODEL}/ca.pem",
            **dict.fromkeys((*_OTHER_PROXIES, *_NO_PROXY), ""),
        }
        return [
            *("--init", "--interactive", "--pull", "never"),
            *(("--runtime", self.runtime) if self.runtime else ()),
            *("--network", "none", "--user", _USER, "--cap-drop", "ALL"),
            *("--security-opt", "no-new-privileges", "--read-only"),
            *("--tmpfs", "/tmp:rw,nosuid,nodev,size=1g", "--log-driver", "none"),
            # The same for both, so there is no swap.
            *("--memory", memory, "--memory-swap", memory),
            *("--cpus", str(self.cpus), "--pids-limit", str(self.processes)),
            *(f"--mount=type=bind,source={a},target={b},readonly" for a, b in mounts),
            *(f"--env={name}={value}" for name, value in env.items()),
        ]

    @contextlib.contextmanager
    def ready(self, argv: list[str]) -> Iterator[list[str]]:
        """Yields the command that starts ``argv`` in it. Nothing is left of it afterwards.

        It is created first and started by its id. So one that docker creates too late, after
        this gave up, never runs.
        """
        if not _IMAGE.fullmatch(self.image):
            msg = "the image needs a name and a digest"
            raise SandboxError(msg)
        inside = ["python3", _FORWARD, f"{_MODEL}/model.sock", str(_PORT), *argv]
        # Of this one only, so that no other container is ever removed.
        label = f"{_TRIAL}={uuid.uuid4().hex}"
        options = [*self._options(), "--label", label, "--label", f"{_MADE}={int(time.time())}"]
        _remove_stale()
        _check_volumes(self.image)
        late_s = 0
        try:
            made = _docker("create", *options, self.image, *inside)
            if made.returncode:
                late_s = _LATE_S
            # A warning means that docker left out a limit.
            if made.returncode or made.stderr.strip():
                msg = f"no container as asked for: {made.stderr.strip()[:500]}"
                raise SandboxError(msg)
            container = made.stdout.strip()
            _check_mounts(container)
            yield ["docker", "start", "--attach", "--interactive", container]
        finally:
            _remove(label, late_s)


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
    kinds = "{{range .Mounts}}{{.Type}} {{end}}"
    found = _docker("container", "inspect", "--format", kinds, container)
    if found.returncode or found.stdout.split() != ["bind", "bind"]:
        msg = f"the container has other mounts than asked for: {found.stdout.strip()[:200]}"
        raise SandboxError(msg)


def _remove_stale() -> None:
    """What docker made so late that its own trial no longer looked for it.

    Only what never ran. If this fails, the next trial does it. After the very last trial one can
    stay, which costs a little disk space and runs nothing.
    """
    # As JSON, because a label can hold a line break and so look like another container.
    shown = f'{{{{json .ID}}}} {{{{json (.Label "{_MADE}")}}}}'
    filters = ("--filter", "status=created", "--filter", f"label={_TRIAL}")
    found = _docker("ps", "--all", "--no-trunc", *filters, "--format", shown)
    for line in found.stdout.splitlines():
        entry = _STALE.fullmatch(line)
        if entry and time.time() - int(entry["made"]) > _STALE_S:
            # Without force, so that it stays if it was started in the meantime.
            _docker("rm", "--volumes", entry["id"])


def _remove(label: str, late_s: float) -> None:
    """Ending ``docker start`` does not end the container, so this does.

    For ``late_s`` it also waits for one that is not there yet.
    """
    start = time.monotonic()
    while True:
        found = _docker("ps", "--all", "--quiet", "--no-trunc", "--filter", f"label={label}")
        ids = found.stdout.split()
        if ids:
            _docker("rm", "--force", "--volumes", *ids)
        elif found.returncode == 0 and time.monotonic() - start >= late_s:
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
