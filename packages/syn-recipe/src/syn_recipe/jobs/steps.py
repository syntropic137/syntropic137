"""The end of a job, one step after the other: none can undo what an earlier one found out.

The agent's work is done and paid for, and a tool may have said that something is broken. So a step
that goes wrong only adds a problem to the record, and the next one still runs. What follows from
the record is worked out in one place, at the very end (ADR-082, D8).
"""

from __future__ import annotations

import contextlib
import json
from enum import StrEnum
from typing import TYPE_CHECKING

from syn_recipe.evals.broker import clean
from syn_recipe.evals.trees import write_whole

if TYPE_CHECKING:
    from collections.abc import Iterator
    from pathlib import Path

    from syn_recipe.runtime.hook_dispatch import JsonObject


class Step(StrEnum):
    """What can go wrong, in the words of the record. A test makes each of them fail."""

    CLOSE = "the tools of the job did not close"
    COMMIT = "its files cannot be committed"
    COPY = "the copy of its files did not go away"
    REF = "no ref keeps its commit, so git can delete it"
    TREE = "nobody knows the tree of its commit"
    LEFT_OUT = "nobody knows what was left out"
    CHANGED = "nobody knows what changed"
    LOOK = "nobody could look at it"
    PICTURE = "could not be checked"
    JUDGE = "the judge could not be asked"


@contextlib.contextmanager
def noting(problems: list[str], step: Step, about: str = "") -> Iterator[None]:
    """Not for an interrupt: whoever wants the job to end at once gets that."""
    try:
        yield
    except Exception as err:
        problems.append(clean(f"{about}{step}: {err}", ()))


def conclude(out: Path, done: JsonObject, problems: list[str]) -> JsonObject:
    """Write down how the job ended, and return it. With a problem nothing has passed."""
    if problems:
        said = [str(done["detail"])] if done["detail"] else []
        done |= {"passed": [], "detail": "; ".join((*said, *problems))}
    text = json.dumps(done, indent=2) + "\n"
    try:
        write_whole(out / "job.json", text)
    except Exception as err:
        # Then the error is the only place where somebody can still read it.
        err.add_note(f"This is not on record: {text}")
        raise
    return done
