"""The homes of trials and of judges. They start empty and can hold a login, so none stays."""

from __future__ import annotations

import os
from typing import TYPE_CHECKING

from syn_recipe.evals.kept import keep_row
from syn_recipe.evals.trees import try_to_remove

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

    from syn_recipe.evals.pack import Row


def remove(home: Path) -> str:
    """Empty, or what is left to do."""
    try_to_remove(home)
    return f"delete {home}, which can hold a login" if os.path.lexists(home) else ""


def _remove_all(out: Path) -> str:
    """Also those of trials that were interrupted."""
    return "; ".join(filter(None, map(remove, sorted(out.glob("trials/*/home")))))


def removed_after(out: Path, trial: Callable[[], Row]) -> Row:
    """What could not be removed is in the row, or beside the error that stopped the trial."""
    try:
        row = trial()
    except BaseException as err:
        if left := _remove_all(out):
            err.add_note(left)
        raise
    if left := _remove_all(out):
        row = row.model_copy(update={"detail": f"{left}; {row.detail}"})
        keep_row(out, row)
    return row
