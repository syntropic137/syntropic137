"""One user of an output directory at a time."""

from __future__ import annotations

import fcntl
import os
import stat
from typing import TYPE_CHECKING

from syn_recipe.evals.kept import ExperimentChangedError

if TYPE_CHECKING:
    from pathlib import Path


class Lock:
    """Whoever has an open one holds the lock: making it is the only way to get it."""

    def __init__(self, out: Path) -> None:
        try:
            # Neither emptied nor followed: behind a link it could be a result.
            self._file = os.open(out / "lock", os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
        except OSError as err:
            msg = f"cannot lock {out}: {err.strerror}"
            raise ExperimentChangedError(msg) from err
        self._out, self._is_held = out, True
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
        """What is locked. Only as long as it is."""
        if not self._is_held:
            msg = f"{self._out} is not locked any more"
            raise ExperimentChangedError(msg)
        return self._out

    def close(self) -> None:
        if self._is_held:
            self._is_held = False
            os.close(self._file)
