"""The homes of trials and of judges. They start empty and can hold a login, so none stays."""

from __future__ import annotations

import contextlib
import os
import re
from typing import TYPE_CHECKING

from syn_recipe.evals.sandbox import SandboxError
from syn_recipe.evals.trees import try_to_remove

if TYPE_CHECKING:
    from collections.abc import Iterator
    from pathlib import Path

# As the runner names a trial. Anything else is not ours to remove.
_TRIAL = re.compile(r"[0-9a-f]{16}")


class HomeLeftError(SandboxError):
    """Somebody has to look at it before anything goes on. The message names the place."""


def remove(home: Path) -> str:
    """Empty, or what is left to do."""
    if home.is_symlink():
        return f"{home} is a link, which is not followed; delete what it leads to if it is a home"
    try_to_remove(home)
    return f"delete {home}, which can hold a login" if os.path.lexists(home) else ""


def clear(out: Path) -> None:
    """Those of all trials, also of one that was interrupted. Raises HomeLeftError."""
    trials = out.resolve() / "trials"
    places = [trials, *sorted(p for p in trials.glob("*") if _TRIAL.fullmatch(p.name))]
    if links := [str(place) for place in places if place.is_symlink()]:
        msg = f"{links[0]} is a link, so a home with a login may be elsewhere"
        raise HomeLeftError(msg)
    if left := "; ".join(filter(None, (remove(place / "home") for place in places[1:]))):
        raise HomeLeftError(left)


@contextlib.contextmanager
def none_left(out: Path) -> Iterator[None]:
    """Whatever stops the trial in it. What cannot be removed is said beside that."""
    try:
        yield
    except HomeLeftError:
        raise
    except BaseException as err:
        try:
            clear(out)
        except HomeLeftError as left:
            err.add_note(str(left))
        raise
