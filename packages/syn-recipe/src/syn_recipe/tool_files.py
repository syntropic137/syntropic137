"""Run the program of a tool. If it may leave files, know for certain when it is over."""

from __future__ import annotations

import contextlib
import json
import os
import selectors
import signal
import subprocess
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Iterator, Mapping, Sequence
    from typing import IO

# The one name a tool finds its directory under (APS-V1-0005, section 5.5).
VARIABLE = "APSS_TOOL_FILES"
_LOOK_EVERY_S = 0.5
_KEEPER = Path(__file__).parent / "runtime/tool_keeper.py"
# Longer than the keeper takes to end what is left.
_KEEPER_LIMIT_S = 15


class StoppedError(Exception):
    """The tool was stopped. The message is in our own words."""


@dataclass
class Outbox:
    """An empty directory for one call. Nothing in it is believed: jobs/files.py checks it."""

    place: Path
    # Far above what a call may return. A file that is too large costs the files, not the verdict.
    # This is for a tool that would fill the disk before anybody checks, and it costs the call.
    most_bytes: int
    most_entries: int
    # Why nothing may be taken from it. Empty once the tool, and all that it started, has ended.
    problem: str = "the tool did not run"

    def is_too_full(self, until: float) -> bool:
        """By what it takes on the disk, in subdirectories too. When it is ``until``, nobody has to
        know any more."""
        taken = 0
        for seen, entry in enumerate(_entries(self.place), start=1):
            if time.monotonic() >= until:
                return False
            if seen > self.most_entries:
                return True
            # It can be gone again.
            with contextlib.suppress(OSError):
                if not entry.is_dir(follow_symlinks=False):
                    taken += entry.stat(follow_symlinks=False).st_blocks * 512
        return taken > self.most_bytes


def _entries(place: Path) -> Iterator[os.DirEntry[str]]:
    """One at a time, because a directory can be very long. No link is followed."""
    waiting = [str(place)]
    while waiting:
        with contextlib.suppress(OSError), os.scandir(waiting.pop()) as found:
            for entry in found:
                yield entry
                if entry.is_dir(follow_symlinks=False):
                    waiting.append(entry.path)


def environment(given: Mapping[str, str] | None, outbox: Outbox | None) -> dict[str, str]:
    """All variables of a tool. Without an ``outbox`` it hears of no directory, not even of one
    that we were given ourselves."""
    base = os.environ if given is None else given
    kept = {name: value for name, value in base.items() if name != VARIABLE}
    return kept | ({VARIABLE: str(outbox.place)} if outbox else {})


class Program:
    """A tool that returns no files. What it leaves running is not looked at."""

    def __init__(
        self, argv: Sequence[str], stdout: IO[bytes], cwd: Path | None, env: dict[str, str]
    ) -> None:
        self._process = subprocess.Popen(
            argv,
            stdin=subprocess.DEVNULL,
            stdout=stdout,
            cwd=cwd,
            env=env,
            start_new_session=True,
        )

    def wait(self, timeout_s: float) -> int:
        """Its exit code. Raises ``StoppedError`` if that takes too long."""
        try:
            return self._process.wait(timeout=timeout_s)
        except subprocess.TimeoutExpired as err:
            os.killpg(self._process.pid, signal.SIGKILL)
            self._process.wait()
            raise StoppedError(_too_late(timeout_s)) from err


class KeptProgram:
    """A tool that may return files, started by ``runtime/tool_keeper.py``."""

    def __init__(
        self,
        argv: Sequence[str],
        stdout: IO[bytes],
        cwd: Path | None,
        env: dict[str, str],
        outbox: Outbox,
    ) -> None:
        """Returns only when the tool has started, and raises ``OSError`` if it cannot."""
        self._outbox, self._said, self._tool = outbox, b"", 0
        self._reports, theirs = os.pipe()
        try:
            self._keeper = subprocess.Popen(
                (sys.executable, "-I", str(_KEEPER), str(theirs)),
                stdin=subprocess.PIPE,
                stdout=stdout,
                cwd=cwd,
                # The variables of the tool are for the tool, and are in the JSON.
                env={},
                start_new_session=True,
                pass_fds=(theirs,),
            )
        except OSError:
            os.close(self._reports)
            raise
        finally:
            os.close(theirs)
        assert self._keeper.stdin is not None  # it is a pipe
        with contextlib.suppress(BrokenPipeError), self._keeper.stdin as orders:
            orders.write(json.dumps({"argv": [*argv], "env": env}).encode())
        first, _, more = (self._next(None) or "").partition(" ")
        if first != "started":
            self._end()
            raise OSError(json.loads(more) if more else "nobody could watch it")
        self._tool = int(more)

    def _next(self, within_s: float | None) -> str | None:
        """The next line of the keeper. Empty if it is gone, and None if it says nothing yet."""
        with selectors.DefaultSelector() as ready:
            ready.register(self._reports, selectors.EVENT_READ)
            while b"\n" not in self._said:
                if not ready.select(within_s):
                    return None
                part = os.read(self._reports, 4096)
                if not part:
                    return ""
                self._said += part
        line, _, self._said = self._said.partition(b"\n")
        return line.decode(errors="replace")

    def _end(self) -> None:
        """The keeper ends the tool, and whatever that started, before it ends itself."""
        self._keeper.terminate()
        try:
            self._keeper.wait(timeout=_KEEPER_LIMIT_S)
        except subprocess.TimeoutExpired:
            self._keeper.kill()
            self._keeper.wait()
        os.close(self._reports)
        if self._tool and self._keeper.returncode != 0:
            # It did not finish its work, so the tool may go on.
            with contextlib.suppress(OSError):
                os.killpg(self._tool, signal.SIGKILL)

    def wait(self, timeout_s: float) -> int:
        """The exit code of the tool. Also raises if it fills its directory."""
        try:
            code = self._code(timeout_s)
            last = self._next(_KEEPER_LIMIT_S)
        except StoppedError:
            self._outbox.problem = "the tool was stopped before it had ended"
            raise
        finally:
            self._end()
        # The tool is the same user and could write to the pipe. It cannot make a keeper that it
        # killed look like one that finished.
        self._outbox.problem = _why_not(code, last if self._keeper.returncode == 0 else None)
        return code

    def _code(self, timeout_s: float) -> int:
        """What counts is when the tool ended, and not when we came to look."""
        until = time.monotonic() + timeout_s
        while True:
            left = until - time.monotonic()
            line = self._next(max(0.0, min(_LOOK_EVERY_S, left)))
            if line is not None:
                code, ended = _how_it_ended(line)
                if ended <= until:
                    return code
            if line is not None or left <= 0:
                raise StoppedError(_too_late(timeout_s))
            if self._outbox.is_too_full(until):
                msg = "stopped, because it left far more than a call may return"
                raise StoppedError(msg)


def _how_it_ended(line: str) -> tuple[int, float]:
    """The exit code, and when that was. ``time.monotonic`` is one clock for all processes."""
    try:
        _, code, ended = line.split()
        return int(code), float(ended)
    except ValueError as err:
        # Empty if the keeper is gone.
        msg = "nobody saw how it ended"
        raise StoppedError(msg) from err


def _too_late(timeout_s: float) -> str:
    return f"no answer within {timeout_s} s"


def _is_over(last: str | None) -> bool:
    """Whether the keeper has seen every process of the tool end."""
    return last == "ended"


def _why_not(code: int, last: str | None) -> str:
    if code < 0:
        return "the tool was killed"
    return "" if _is_over(last) else "nobody can say that every process of the tool has ended"


def start(
    argv: Sequence[str],
    stdout: IO[bytes],
    cwd: Path | None,
    env: Mapping[str, str] | None,
    outbox: Outbox | None,
) -> Program | KeptProgram:
    """Raises ``OSError`` if it cannot start."""
    variables = environment(env, outbox)
    if outbox is None:
        return Program(argv, stdout, cwd, variables)
    return KeptProgram(argv, stdout, cwd, variables, outbox)
