"""Where the agent runs: it sees its own workspace, and nothing of the runner's.

The runner's files hold the fix, the hidden tests and earlier results. They belong to the
same user, so only a separate file system view keeps the agent out of them.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import stat
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

from syn_recipe.bundle import tree_digest

# Programs, their libraries, and what name lookup and TLS read.
_SYSTEM = (
    *("/usr", "/bin", "/sbin", "/lib", "/lib64", "/opt"),
    *("/etc/ssl", "/etc/pki", "/etc/ca-certificates", "/etc/alternatives", "/etc/ld.so.cache"),
    *("/etc/hosts", "/etc/resolv.conf", "/etc/nsswitch.conf", "/etc/passwd", "/etc/group"),
)
_MOUNTS = Path("/proc/self/mountinfo")
# The runner's other variables stay out: they may hold its credentials.
_VARIABLES = ("PATH", "LANG", "LC_ALL", "TERM", "TZ", "USER")
# For the build tool. It runs on the runner's side, so it has the runner's home too.
_TOOL_VARIABLES = ("PATH", "HOME", "LANG", "LC_ALL", "TZ", "USER")

# The values of these would be kept as a digest that can be checked by guessing, and a renewed
# login would stop the experiment.
_LOGIN = re.compile(
    r"(ANTHROPIC|CLAUDE|OPENAI|CODEX|GEMINI|GOOGLE|ANTIGRAVITY)\w*TOKEN", re.IGNORECASE
)


class SandboxError(RuntimeError):
    """The agent cannot be kept away from the answers, so no trial may run."""


def _refuse_logins(whose: str, names: tuple[str, ...]) -> None:
    if logins := [name for name in names if _LOGIN.fullmatch(name)]:
        msg = f"{logins[0]} is a login; hand it over with --{whose}-secret, not --{whose}-env"
        raise SandboxError(msg)


@dataclass(frozen=True)
class View:
    """The paths of one trial that the agent gets."""

    workspace: Path
    writable: tuple[Path, ...]
    read_only: tuple[Path, ...]
    # Must not be visible through anything else.
    hidden: tuple[Path, ...]


class Sandbox(Protocol):
    def wrap(self, argv: list[str], view: View) -> list[str]: ...

    def describe(self) -> list[str]:
        """What it shows the agent besides the view."""
        ...


def _unescaped(name: str) -> Path:
    """The kernel writes a space as \\040."""
    return Path(re.sub(r"\\(\d{3})", lambda m: chr(int(m[1], 8)), name))


def _places(path: Path) -> list[tuple[str, Path]]:
    """Where a resolved path is on its device, and what is mounted below it.

    A bind mount gives one directory two paths, and neither says so. Only the kernel knows.
    """
    if not _MOUNTS.exists():
        return [("", path)]
    # Only a space, tab, line feed and backslash are escaped. A name can hold any other blank.
    lines = _MOUNTS.read_bytes().decode("utf-8", "surrogateescape").split("\n")
    # The device, the directory on it, and where that is mounted.
    table = [
        (device, _unescaped(root), _unescaped(point))
        for _, _, device, root, point in (line.split(" ")[:5] for line in lines if line)
    ]
    # The deepest one holds the path, and of two on the same point the later one.
    above = [m for m in table if path.is_relative_to(m[2])]
    held = [
        (device, root / path.relative_to(point))
        for device, root, point in sorted(above, key=lambda m: len(m[2].parts))[-1:]
    ]
    return held + [(d, root) for d, root, point in table if point.is_relative_to(path)]


def overlap(one: Path, other: Path) -> bool:
    return any(
        device == device_2 and (a.is_relative_to(b) or b.is_relative_to(a))
        for device, a in _places(one)
        for device_2, b in _places(other)
    )


def keep_apart(shown: tuple[Path, ...], hidden: tuple[Path, ...]) -> None:
    for path in shown:
        for secret in hidden:
            if overlap(path, secret):
                msg = f"the agent would see {secret} through {path}"
                raise SandboxError(msg)


def python() -> str:
    """The interpreter for hooks and the build client. Not a virtualenv, which is a link."""
    return os.path.realpath(sys.executable)


def fingerprint(path: Path) -> str:
    if path.is_dir():
        return tree_digest(path)
    with path.open("rb") as file:
        digest = hashlib.file_digest(file, "sha256").hexdigest()
    return f"{digest} {stat.S_IMODE(path.stat().st_mode):o}"


def _python_fingerprint() -> str:
    """Of its whole installation, because the agent sees that. Not of what Python caches there."""
    prefix = Path(python()).parents[1]
    total = hashlib.sha256(f"{python()} {sys.version}".encode())
    if not any(prefix.is_relative_to(system) for system in _SYSTEM):
        total.update(tree_digest(prefix, but_not="__pycache__").encode())
    return f"python {total.hexdigest()}"


def _setting(name: str) -> str:
    value = os.environ.get(name)
    return f"{name} {value and hashlib.sha256(value.encode()).hexdigest()}"


def _credentials(names: tuple[str, ...]) -> list[str]:
    """Which ones there are. An empty one is not the same as none, and neither can stand for one."""
    there = sorted({name for name in names if name in os.environ})
    return [name if os.environ[name] else f"{name} (empty)" for name in there]


@dataclass(frozen=True)
class Bubblewrap:
    """Linux namespaces. The network is shared, because the agent has to reach its model."""

    # Whatever else a harness needs to start, for example its installation directory. Every
    # arm gets all of it.
    expose: tuple[Path, ...] = ()

    def describe(self) -> list[str]:
        shown = sorted(f"{p.resolve()} {fingerprint(p)}" for p in self.expose)
        return [_python_fingerprint(), *shown]

    def wrap(self, argv: list[str], view: View) -> list[str]:
        bwrap, program = shutil.which("bwrap"), shutil.which(argv[0])
        if bwrap is None or program is None:
            msg = f"{'bwrap' if bwrap is None else argv[0]} is not installed"
            raise SandboxError(msg)
        real = Path(program).resolve()
        # Only its own file. What lies beside it would be there for one harness and not another.
        visible = (real, Path(python()).parents[1], *(p.resolve() for p in self.expose))
        for path in visible:
            if Path.home().resolve().is_relative_to(path):
                msg = f"the agent would see your whole home directory through {path}"
                raise SandboxError(msg)
        # Where they lead: any of them may be a link.
        keep_apart((*(Path(p).resolve() for p in _SYSTEM), *visible), view.hidden)
        args = [bwrap, "--unshare-all", "--share-net", "--die-with-parent", "--new-session"]
        args += ["--proc", "/proc", "--dev", "/dev", "--tmpfs", "/tmp"]
        for system in _SYSTEM:
            args += ["--ro-bind-try", system, system]
        for path in visible:
            args += ["--ro-bind", str(path), str(path)]
        for path in (view.workspace, *view.writable):
            args += ["--bind", str(path), str(path)]
        # Last, so a guard inside the workspace is read-only too.
        for path in view.read_only:
            args += ["--ro-bind", str(path), str(path)]
        return [*args, "--chdir", str(view.workspace), "--", str(real), *argv[1:]]


@dataclass(frozen=True)
class Host:
    """How agents are started on this machine."""

    sandbox: Sandbox
    # Names of variables to hand over. Every run has to get the same values.
    pass_env: tuple[str, ...] = ()
    # The same for credentials. They may be renewed, so only their names have to stay.
    pass_secrets: tuple[str, ...] = ()
    # Codex's own login file. A copy of it is all that ever comes into an agent's empty home.
    codex_login: Path | None = None
    # Names of other variables whose values are removed from what the build tool says.
    redact: tuple[str, ...] = ()
    # Names of other variables for the build tool. Every build has to get the same values.
    build_env: tuple[str, ...] = ()
    # The same for credentials, which are hidden too. They may be renewed, but not come or go.
    build_secrets: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        """Names are kept and shown. What is none is not repeated, because it may be NAME=SECRET."""
        given = {
            "--agent-env": self.pass_env,
            "--agent-secret": self.pass_secrets,
            "--redact": self.redact,
            "--build-env": self.build_env,
            "--build-secret": self.build_secrets,
        }
        for option, names in given.items():
            if not all(re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", name) for name in names):
                msg = f"{option} takes the name of a variable alone, without its value"
                raise SandboxError(msg)
        _refuse_logins("agent", self.pass_env)
        _refuse_logins("build", self.build_env)
        login = self.codex_login
        if login and (login.is_symlink() or not login.is_file()):
            msg = f"--codex-login takes a regular file and no link, which {login} is not"
            raise SandboxError(msg)

    @property
    def hidden_names(self) -> tuple[str, ...]:
        return (*self.pass_secrets, *self.redact, *self.build_secrets)

    @property
    def handed(self) -> tuple[str, ...]:
        """The names of the variables that every agent gets besides the usual ones."""
        return (*self.pass_env, *self.pass_secrets)

    def describe(self) -> str:
        """Everything here that can help or hinder an agent, and no secret."""
        # Only whether there is one, because it may be renewed.
        login = self.codex_login is not None
        env = sorted(map(_setting, {*_VARIABLES, *self.pass_env} - {*self.pass_secrets}))
        secrets = _credentials(self.pass_secrets)
        parts = {"env": env, "secrets": secrets, "codex login": login}
        return json.dumps(parts | {"shows": self.sandbox.describe()}, sort_keys=True)

    def tool_env(self) -> dict[str, str]:
        names = (*_TOOL_VARIABLES, *self.build_env, *self.build_secrets)
        return {n: os.environ[n] for n in names if n in os.environ}

    def describe_tool_env(self) -> str:
        """What can change how something is built, and no secret."""
        env = sorted(map(_setting, {*_TOOL_VARIABLES, *self.build_env} - {*self.build_secrets}))
        return json.dumps({"env": env, "secrets": _credentials(self.build_secrets)})

    def env(self, home: Path) -> dict[str, str]:
        names = (*_VARIABLES, *self.pass_env, *self.pass_secrets)
        return {n: os.environ[n] for n in names if n in os.environ} | {"HOME": str(home)}
