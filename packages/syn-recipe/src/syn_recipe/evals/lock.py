"""One user of an output directory at a time, and the directory that is meant."""

from __future__ import annotations

import fcntl
import os
import stat
from typing import TYPE_CHECKING

from syn_recipe.evals.kept import ExperimentChangedError

if TYPE_CHECKING:
    from pathlib import Path


class Lock:
    """Whoever has an open one holds the lock on a directory that nobody else can look into.

    Making it is the only way to get it, and everything that needs the lock takes the path from it.
    Somebody with the same user's rights could still exchange the directory itself.
    """

    def __init__(self, out: Path) -> None:
        self._is_held = False
        out.mkdir(mode=0o700, parents=True, exist_ok=True)
        # Once, so that nothing depends on where the process is later.
        self._out = out.resolve()
        _refuse_open(self._out)
        try:
            # Neither emptied nor followed: behind a link it could be a result.
            self._file = os.open(self._out / "lock", os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
        except OSError as err:
            msg = f"cannot lock {out}: {err.strerror}"
            raise ExperimentChangedError(msg) from err
        self._is_held = True
        try:
            self._take()
        except BaseException:
            self.close()
            raise

    def _take(self) -> None:
        about = os.fstat(self._file)
        if not stat.S_ISREG(about.st_mode) or about.st_nlink > 1:
            msg = f"{self._out / 'lock'} is not a file of its own"
            raise ExperimentChangedError(msg)
        try:
            fcntl.flock(self._file, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as err:
            msg = f"another run is using {self._out}"
            raise ExperimentChangedError(msg) from err

    @property
    def out(self) -> Path:
        """What is locked, as an absolute path. Only as long as it is."""
        if not self._is_held:
            msg = f"{self._out} is not locked any more"
            raise ExperimentChangedError(msg)
        return self._out

    def close(self) -> None:
        if self._is_held:
            self._is_held = False
            os.close(self._file)


def _refuse_open(out: Path) -> None:
    """The harness's own log is kept as it is, and nobody knows what it holds."""
    about = out.stat()
    if about.st_uid != os.getuid() or stat.S_IMODE(about.st_mode) & 0o077:
        msg = f"others can look into {out}, which will hold what the agents say; chmod 700 it"
        raise ExperimentChangedError(msg)
