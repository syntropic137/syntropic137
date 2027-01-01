"""The homes of trials and of judges. They start empty and can hold a login, so none stays.

All are in one place in the output directory, so that the next start finds those of a killed one.
"""

from __future__ import annotations

import contextlib
import os
import re
import secrets
from typing import TYPE_CHECKING

from syn_recipe.evals.sandbox import SandboxError
from syn_recipe.evals.trees import try_to_remove

if TYPE_CHECKING:
    from collections.abc import Iterator
    from pathlib import Path

_PLACE = "session-homes"
# As `make` names them. Anything else is not ours to remove, whatever directory this is.
_NAME = re.compile(r"[0-9a-f]{16}")


class HomeLeftError(SandboxError):
    """Somebody has to look at it before anything goes on. The message names the place."""


def make(out: Path) -> Path:
    home = out.resolve() / _PLACE / secrets.token_hex(8)
    home.parent.mkdir(mode=0o700, exist_ok=True)
    home.mkdir(mode=0o700)
    return home


def remove(home: Path) -> str:
    """Empty, or what is left to do. A link in it goes, and what it leads to stays."""
    if home.is_symlink():
        return f"{home} is a link, which is not followed; delete what it leads to if it is a home"
    try_to_remove(home)
    return f"delete {home}, which can hold a login" if os.path.lexists(home) else ""


def clear(out: Path) -> None:
    """All of them, whatever else is in ``out``. Raises HomeLeftError."""
    place = out.resolve() / _PLACE
    if place.is_symlink():
        msg = f"{place} is a link, so a home with a login may be elsewhere"
        raise HomeLeftError(msg)
    found = sorted(path for path in place.glob("*") if _NAME.fullmatch(path.name))
    if left := "; ".join(filter(None, map(remove, found))):
        raise HomeLeftError(left)
    with contextlib.suppress(OSError):
        place.rmdir()


@contextlib.contextmanager
def none_left(out: Path) -> Iterator[None]:
    """Nothing goes on with a home left, whatever went wrong before. Both are said then."""
    try:
        yield
    except BaseException as err:
        try:
            clear(out)
        except HomeLeftError as left:
            # It can already be the reason.
            if isinstance(err, HomeLeftError):
                raise
            raise HomeLeftError(f"{str(err) or type(err).__name__}; {left}") from err
        raise
    clear(out)
