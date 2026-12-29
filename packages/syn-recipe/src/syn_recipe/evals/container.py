"""A container without a network. Its only way out is the socket of the trial's model proxy.

The runner does not use this yet.
"""

from __future__ import annotations

import contextlib
import subprocess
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
_DOCKER_TIMEOUT_S = 60
# Nobody, so not the user that runs the proxy.
_USER = "65534:65534"


@dataclass(frozen=True)
class Container:
    # With its digest, so that every trial gets the same one. It needs python3.
    image: str
    # Of this trial only.
    name: str
    # What ``login_proxy.serve`` yields.
    model: Path
    # "runsc" is gVisor. None is Docker's own.
    runtime: str | None = None
    memory: str = "4g"
    cpus: int = 2
    processes: int = 512

    def _options(self) -> list[str]:
        mounts = ((self.model.resolve(), _MODEL), (Path(forward.__file__).resolve(), _FORWARD))
        if any("," in str(source) for source, _ in mounts):
            msg = "docker cannot mount a path with a comma"
            raise SandboxError(msg)
        proxy = f"http://127.0.0.1:{_PORT}"
        return [
            *("--rm", "--init", "--interactive", "--pull", "never", "--name", self.name),
            *(("--runtime", self.runtime) if self.runtime else ()),
            *("--network", "none", "--user", _USER, "--cap-drop", "ALL"),
            *("--security-opt", "no-new-privileges", "--read-only"),
            *("--tmpfs", "/tmp:rw,nosuid,nodev,size=1g", "--log-driver", "none"),
            # The same for both, so there is no swap.
            *("--memory", self.memory, "--memory-swap", self.memory),
            *("--cpus", str(self.cpus), "--pids-limit", str(self.processes)),
            *(f"--mount=type=bind,source={a},target={b},readonly" for a, b in mounts),
            *("--env", "HOME=/tmp", "--env", f"HTTPS_PROXY={proxy}"),
            *("--env", f"NODE_EXTRA_CA_CERTS={_MODEL}/ca.pem"),
        ]

    def wrap(self, argv: list[str]) -> list[str]:
        if "@sha256:" not in self.image:
            msg = "the image needs a digest"
            raise SandboxError(msg)
        inside = ["python3", _FORWARD, f"{_MODEL}/model.sock", str(_PORT), *argv]
        return ["docker", "run", *self._options(), self.image, *inside]

    @contextlib.contextmanager
    def removed_afterwards(self) -> Iterator[None]:
        """Ending ``docker run`` does not end what it started, so this does."""
        try:
            yield
        finally:
            _docker("rm", "--force", self.name)
            left = _docker("ps", "--all", "--quiet", "--filter", f"name=^/?{self.name}$")
            if left.returncode or left.stdout.strip():
                msg = f"the container {self.name} may still be running"
                raise SandboxError(msg)


def _docker(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["docker", *args], capture_output=True, text=True, timeout=_DOCKER_TIMEOUT_S, check=False
    )
