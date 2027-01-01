"""Run the program of a tool. If it may leave files, know for certain when it is over."""

from __future__ import annotations

import contextlib
import json
import os
import re
import selectors
import signal
import subprocess
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

from syn_recipe.runtime import tool_keeper

if TYPE_CHECKING:
    from collections.abc import Iterator, Mapping, Sequence
    from typing import IO

# The one name a tool finds its directory under (APS-V1-0005, section 5.5).
VARIABLE = "APSS_TOOL_FILES"
_LOOK_EVERY_S = 0.5
_KEEPER = Path(tool_keeper.__file__)
# Longer than the keeper takes to end what is left.
_KEEPER_LIMIT_S = 15
# Nobody else can start, and no job can end, while a tool starts.
_START_LIMIT_S = 60
# Far more than the keeper says.
_MOST_SAID = 64 * 1024
_REPORT = re.compile(rb"code (-?[0-9]{1,3}) ([0-9]+\.[0-9]+)\n")
_FIRST = re.compile(rb"tool ([0-9]+)\n")
_NOBODY_SAW = "nobody saw how it ended"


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
        know any more, but what was found by then counts."""
        taken = 0
        for seen, entry in enumerate(_entries(self.place), start=1):
            # It can be gone again.
            with contextlib.suppress(OSError):
                if not entry.is_dir(follow_symlinks=False):
                    taken += entry.stat(follow_symlinks=False).st_blocks * 512
            if seen > self.most_entries or taken > self.most_bytes:
                return True
            if time.monotonic() >= until:
                break
        return False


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
        self,
        argv: Sequence[str],
        stdout: IO[bytes],
        cwd: Path | None,
        env: dict[str, str],
        timeout_s: float,
    ) -> None:
        self._timeout_s = timeout_s
        self._process = subprocess.Popen(
            argv,
            stdin=subprocess.DEVNULL,
            stdout=stdout,
            cwd=cwd,
            env=env,
            start_new_session=True,
        )

    def wait(self) -> int:
        """Its exit code. Raises ``StoppedError`` if that takes too long from now on."""
        try:
            return self._process.wait(timeout=self._timeout_s)
        except subprocess.TimeoutExpired as err:
            os.killpg(self._process.pid, signal.SIGKILL)
            self._process.wait()
            raise StoppedError(_too_late(self._timeout_s)) from err


class KeptProgram:
    """A tool that may return files, started by ``runtime/tool_keeper.py``.

    The pipe only informs us, because the tool could write to it. When the call is over, and whether
    files may be taken, follows from the keeper's own end and exit status.

    There is one deadline, from before the keeper starts. Every step on the way uses it, because the
    tool can already run while we still wait for the word that it does.
    """

    def __init__(
        self,
        argv: Sequence[str],
        stdout: IO[bytes],
        cwd: Path | None,
        env: dict[str, str],
        timeout_s: float,
        outbox: Outbox,
    ) -> None:
        """Returns when the tool has started or its time is up. Raises ``OSError`` if it cannot
        start."""
        self._outbox, self._said, self._tool = outbox, b"", 0
        self._timeout_s, self._started = timeout_s, time.monotonic()
        self._until = self._started + timeout_s
        self._meet_until = min(self._until, self._started + _START_LIMIT_S)
        self._reports, theirs = os.pipe()
        try:
            self._keeper = subprocess.Popen(
                (sys.executable, "-I", str(_KEEPER), str(theirs)),
                stdin=subprocess.PIPE,
                bufsize=0,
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
        os.set_blocking(self._reports, False)
        self._send(json.dumps({"argv": [*argv], "env": env}).encode())
        self._meet()

    def _send(self, orders: bytes) -> None:
        """The pipe takes only a part at once, and a keeper that hangs would never read the rest."""
        pipe = self._keeper.stdin
        assert pipe is not None  # it was asked for
        os.set_blocking(pipe.fileno(), False)
        with contextlib.suppress(BrokenPipeError), pipe, selectors.DefaultSelector() as ready:
            ready.register(pipe, selectors.EVENT_WRITE)
            while orders and (left := self._meet_until - time.monotonic()) > 0:
                if ready.select(left):
                    orders = orders[os.write(pipe.fileno(), orders) :]

    def _meet(self) -> None:
        # Sent before any code of the tool ran, so this line is not from the tool.
        word, _, pid = self._line().partition(" ")
        if word == "tool":
            self._tool = int(pid)
            word, _, pid = self._line().partition(" ")
        if word == "started" or time.monotonic() >= self._until:
            # If the time is up, ``wait`` says so.
            return
        self._stop()
        # With this status no code of the tool ever ran, so it cannot have written the reason.
        if self._keeper.returncode == tool_keeper.NOT_STARTED:
            os.close(self._reports)
            raise OSError(json.loads(pid) if word == "failed" else "it could not start")
        if not self._tool:
            os.close(self._reports)
            msg = "nobody could watch it"
            raise OSError(msg)
        # Otherwise it did start, and ``wait`` finds that nobody saw how it ended.

    def _line(self) -> str:
        """The next line, or nothing if the keeper has gone, takes too long or says too much."""
        with contextlib.suppress(StoppedError), selectors.DefaultSelector() as ready:
            ready.register(self._reports, selectors.EVENT_READ)
            while b"\n" not in self._said:
                left = self._meet_until - time.monotonic()
                # Then only what is there already counts, but that does: we may be the slow ones.
                is_last = left <= 0 or self._has_gone(0)
                is_silent = not ready.select(0 if is_last else min(_LOOK_EVERY_S, left))
                if not self._read() or (is_last and is_silent):
                    break
        line, end, rest = self._said.partition(b"\n")
        if not end:
            return ""
        self._said = rest
        return line.decode(errors="replace")

    def _read(self) -> bool:
        """All that is in the pipe, or the keeper could not write. False if there is no more to come."""
        with contextlib.suppress(BlockingIOError):
            while part := os.read(self._reports, 4096):
                self._said += part
                if len(self._said) > _MOST_SAID:
                    raise StoppedError(_NOBODY_SAW)
            return False
        return True

    def _has_gone(self, within_s: float) -> bool:
        try:
            self._keeper.wait(timeout=max(0.0, within_s))
        except subprocess.TimeoutExpired:
            return False
        return True

    def _is_running(self) -> bool:
        """The tool itself. Nobody else has its number before the keeper has seen it end."""
        if not self._tool:
            # We have not heard that it does not.
            return True
        try:
            os.kill(self._tool, 0)
        except ProcessLookupError:
            return False
        except PermissionError:
            return True
        return True

    def _stop(self) -> None:
        """The keeper ends the tool, and whatever that started, before it ends itself.

        If the keeper was killed, the tool is not our child, so we can kill it and not wait for its
        end. Its last write may still come, also into a directory that is being deleted. This call has
        no verdict and no file, and whoever deletes the directory has to bear with that.
        """
        if not self._has_gone(0):
            self._keeper.terminate()
        if not self._has_gone(_KEEPER_LIMIT_S):
            self._keeper.kill()
            self._keeper.wait()
        self._learn_its_number()
        if self._tool and self._keeper.returncode not in _ENDS_OF_ITS_OWN:
            # It did not finish its work, so the tool may go on.
            with contextlib.suppress(OSError):
                os.killpg(self._tool, signal.SIGKILL)

    def _learn_its_number(self) -> None:
        """If the time was up before we met the tool. The first line is never from the tool."""
        with contextlib.suppress(StoppedError):
            self._read()
        if not self._tool and (first := _FIRST.match(self._said)):
            self._tool = int(first[1])

    def wait(self) -> int:
        """The exit code of the tool. Also raises if it fills its directory."""
        self._outbox.problem = "the tool was stopped before it had ended"
        try:
            self._wait_for_the_keeper()
            code = self._code()
        finally:
            self._stop()
            os.close(self._reports)
        self._outbox.problem = _why_not(code, self._keeper.returncode)
        return code

    def _wait_for_the_keeper(self) -> None:
        """Until it goes by itself, whatever the pipe says. It gets no signal before that, unless the
        call is stopped, and then there is no verdict and no file."""
        while (left := self._until - time.monotonic()) > 0:
            if self._has_gone(min(_LOOK_EVERY_S, left)):
                return
            self._read()
            if time.monotonic() < self._until and self._outbox.is_too_full(self._until):
                msg = "stopped, because it left far more than a call may return"
                raise StoppedError(msg)
        if self._is_running():
            raise StoppedError(_too_late(self._timeout_s))
        # The tool has ended, and the keeper needs some time to end what is left. Nobody has to look
        # into the directory any more, but the keeper has to be able to write.
        while not self._has_gone(_LOOK_EVERY_S):
            self._read()
            if time.monotonic() >= self._until + _KEEPER_LIMIT_S:
                raise StoppedError(_too_late(self._timeout_s))

    def _code(self) -> int:
        """What counts is when the tool ended, and not when we came to look."""
        self._read()
        if self._keeper.returncode not in _SAW_IT_END:
            raise StoppedError(_NOBODY_SAW)
        code, ended = _how_it_ended(self._said, self._started, time.monotonic())
        if ended > self._until:
            raise StoppedError(_too_late(self._timeout_s))
        return code


_SAW_IT_END = (tool_keeper.ALL_ENDED, tool_keeper.SOMEBODY_LEFT, tool_keeper.CANNOT_KNOW)
_ENDS_OF_ITS_OWN = (*_SAW_IT_END, tool_keeper.INTERRUPTED, tool_keeper.NOT_STARTED)


def _how_it_ended(said: bytes, started: float, now: float) -> tuple[int, float]:
    """The exit code, and when that was. ``time.monotonic`` is one clock for all processes.

    The keeper says this once and nothing else. With one word more, somebody else spoke too."""
    report = _REPORT.fullmatch(said)
    if report and started <= (ended := float(report[2])) <= now:
        return int(report[1]), ended
    raise StoppedError(_NOBODY_SAW)


def _too_late(timeout_s: float) -> str:
    return f"no answer within {timeout_s} s"


def _is_over(status: int) -> bool:
    """Whether every process of the tool has ended. The kernel gives us this status, not the tool."""
    return status == tool_keeper.ALL_ENDED


def _why_not(code: int, status: int) -> str:
    if code < 0:
        return "the tool was killed"
    return "" if _is_over(status) else "nobody can say that every process of the tool has ended"


def start(
    argv: Sequence[str],
    stdout: IO[bytes],
    cwd: Path | None,
    env: Mapping[str, str] | None,
    outbox: Outbox | None,
    timeout_s: float,
) -> Program | KeptProgram:
    """Raises ``OSError`` if it cannot start."""
    variables = environment(env, outbox)
    if outbox is None:
        return Program(argv, stdout, cwd, variables, timeout_s)
    return KeptProgram(argv, stdout, cwd, variables, timeout_s, outbox)
