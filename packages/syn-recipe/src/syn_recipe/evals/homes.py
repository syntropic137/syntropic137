"""The homes of trials and of judges. They start empty and can hold a login, so none stays.

All are in one place in the output directory, so that the next start finds those of a killed one.
That place is marked right after it was made. In a marked one, every directory of this user with a
name like that of a home counts as one, and everything else is left as it is.
"""

from __future__ import annotations

import contextlib
import os
import re
import secrets
import stat
from typing import TYPE_CHECKING

from syn_recipe.evals.broker import clean
from syn_recipe.evals.sandbox import SandboxError
from syn_recipe.evals.trees import try_to_remove

if TYPE_CHECKING:
    from collections.abc import Iterator
    from pathlib import Path

    from syn_recipe.evals.lock import Lock

_PLACE = "session-homes"
# Written when the place is made, and never into one that was there before.
_MARKER = "made-by-syn-recipe-evals"
_NAME = re.compile(r"[0-9a-f]{16}")


class HomeLeftError(SandboxError):
    """Somebody has to look at it before anything goes on. The message names the place."""


def _about(path: Path) -> os.stat_result | None:
    """None only if nothing is there. What cannot be looked at can be a home."""
    try:
        return path.lstat()
    except FileNotFoundError:
        return None
    except OSError as err:
        msg = f"cannot look at {path}, which can hold a login: {err.strerror}"
        raise HomeLeftError(msg) from err


def _is_our_directory(about: os.stat_result) -> bool:
    return stat.S_ISDIR(about.st_mode) and about.st_uid == os.getuid()


def _is_marked(place: Path) -> bool:
    mark = _about(place / _MARKER)
    if mark is None:
        return False
    return stat.S_ISREG(mark.st_mode) and mark.st_nlink == 1 and mark.st_uid == os.getuid()


def _place(lock: Lock) -> tuple[Path, bool]:
    """And whether it is there. Raises HomeLeftError if it is, and this package did not make it."""
    place = lock.out / _PLACE
    about = _about(place)
    if about is None:
        return place, False
    is_closed = _is_our_directory(about) and not stat.S_IMODE(about.st_mode) & 0o077
    if not (is_closed and _is_marked(place)):
        msg = (
            f"{place} is not a directory that was made here for homes, or others can open it. "
            "Nothing in it was touched; look at what it is, and move or delete it"
        )
        raise HomeLeftError(msg)
    return place, True


def _make(lock: Lock) -> Path:
    place, is_there = _place(lock)
    if not is_there:
        place.mkdir(mode=0o700)
        os.close(os.open(place / _MARKER, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600))
    home = place / secrets.token_hex(8)
    home.mkdir(mode=0o700)
    return home


def remove(home: Path) -> str:
    """Empty, or what is left to do. A link in it goes, and what it leads to stays."""
    try:
        about = _about(home)
        if about is None:
            return ""
        if not (_NAME.fullmatch(home.name) and _is_our_directory(about)):
            return (
                f"{home} is no home that was made here, so it was not touched; look at what it is"
            )
        try_to_remove(home)
        return f"delete {home}, which can hold a login" if _about(home) else ""
    except HomeLeftError as err:
        return str(err)


def check_gone(home: Path) -> None:
    """Tries once more. Raises HomeLeftError."""
    if left := remove(home):
        raise HomeLeftError(left)


def sweep(lock: Lock) -> None:
    """Every home. Refused while one is in use. Raises HomeLeftError."""
    lock.refuse_if_in_use()
    place, is_there = _place(lock)
    if not is_there:
        return
    try:
        with os.scandir(place) as found:
            names = sorted(entry.name for entry in found)
    except OSError as err:
        msg = f"cannot list {place}, which can hold homes with a login: {err.strerror}"
        raise HomeLeftError(msg) from err
    if left := "; ".join(filter(None, (remove(place / n) for n in names if n != _MARKER))):
        raise HomeLeftError(left)


@contextlib.contextmanager
def made(lock: Lock) -> Iterator[Path]:
    """A new home, for one session. If it stays, that is said, and what went wrong before too."""
    home = _make(lock)
    with lock.using(home):
        try:
            yield home
        except BaseException as err:
            left = remove(home)
            if not left or isinstance(err, HomeLeftError):
                raise
            # Cleaned by itself, because this message goes on as it is.
            why = clean(str(err), ()) or type(err).__name__
            raise HomeLeftError(f"{why}; {left}") from err
        check_gone(home)
