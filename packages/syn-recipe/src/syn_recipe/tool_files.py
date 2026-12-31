"""Where one call of a tool may leave files, and an eye on it while the tool runs."""

from __future__ import annotations

import contextlib
import os
import signal
import subprocess
import time
from dataclasses import dataclass
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Mapping
    from pathlib import Path

# The one name a tool finds its directory under (APS-V1-0005, section 5.5).
VARIABLE = "APSS_TOOL_FILES"
_LOOK_EVERY_S = 0.5


class StoppedError(Exception):
    """The tool has to be stopped. The message is in our own words."""


@dataclass(frozen=True)
class Outbox:
    """An empty directory for one call. Nothing in it is believed: jobs/files.py checks it."""

    place: Path
    # Far above what a call may return. A file that is too large costs the files, not the verdict.
    # This is for a tool that would fill the disk before anybody checks, and it costs the call.
    most_bytes: int
    most_entries: int

    def is_too_full(self) -> bool:
        """By what it takes on the disk, in subdirectories too. No link is followed."""
        entries = taken = 0
        for folder, folders, files in self.place.walk():
            entries += len(folders) + len(files)
            if entries > self.most_entries:
                return True
            for name in files:
                # It can be gone again.
                with contextlib.suppress(OSError):
                    taken += (folder / name).lstat().st_blocks * 512
        return taken > self.most_bytes


def environment(given: Mapping[str, str] | None, outbox: Outbox | None) -> dict[str, str]:
    """All variables of a tool. Without an ``outbox`` it hears of no directory, not even of one
    that we were given ourselves."""
    base = os.environ if given is None else given
    kept = {name: value for name, value in base.items() if name != VARIABLE}
    return kept | ({VARIABLE: str(outbox.place)} if outbox else {})


def wait_for(process: subprocess.Popen[bytes], timeout_s: float, outbox: Outbox | None) -> None:
    """Until the tool ends. Raises if it takes too long, or fills its ``outbox``."""
    try:
        if outbox:
            _watch(process, timeout_s, outbox)
        else:
            process.wait(timeout=timeout_s)
    except subprocess.TimeoutExpired as err:
        msg = f"no answer within {timeout_s} s"
        raise StoppedError(msg) from err


def _watch(process: subprocess.Popen[bytes], timeout_s: float, outbox: Outbox) -> None:
    """Like ``process.wait``, and then stop what the tool left running in its own group.

    A child that made a group of its own goes on. So the check may not rely on nobody writing.
    """
    until = time.monotonic() + timeout_s
    while True:
        left = until - time.monotonic()
        try:
            process.wait(timeout=max(0.0, min(_LOOK_EVERY_S, left)))
            break
        except subprocess.TimeoutExpired:
            if outbox.is_too_full():
                msg = "stopped, because it left far more than a call may return"
                raise StoppedError(msg) from None
            if left <= _LOOK_EVERY_S:
                raise
    # Mostly nobody is left. macOS says "not permitted" of a group that has only just ended.
    with contextlib.suppress(ProcessLookupError, PermissionError):
        os.killpg(process.pid, signal.SIGKILL)
