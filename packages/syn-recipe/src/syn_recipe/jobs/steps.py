"""The end of a job, one step after the other: none can undo what an earlier one found out.

The agent's work is done and paid for, and a tool may have said that something is broken. So a step
that goes wrong only adds a problem to the record, and the next one still runs. What follows from
the record is worked out in one place, at the very end (ADR-082, D8).
"""

from __future__ import annotations

import contextlib
import json
import sys
import traceback
from enum import StrEnum
from typing import TYPE_CHECKING, Self

from syn_recipe.evals.broker import clean
from syn_recipe.evals.trees import write_whole

if TYPE_CHECKING:
    from collections.abc import Iterator
    from contextlib import AbstractContextManager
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


def _behind(err: BaseException | None) -> list[BaseException]:
    """``err``, and everything it was raised from or after, the oldest last. ``from None`` only
    keeps that out of a traceback. Each of them once, because the chain can be a circle."""
    found, after = list[BaseException](), [err]
    while after:
        one = after.pop()
        if one is not None and not any(one is other for other in found):
            found.append(one)
            after += (one.__cause__, one.__context__)
            if isinstance(one, BaseExceptionGroup):
                after += one.exceptions
    return found


@contextlib.contextmanager
def noting(problems: list[str], step: Step, about: str = "") -> Iterator[None]:
    """Not for an interrupt: whoever wants the job to end at once gets that. Also if the step then
    failed to clean up, and that error took the place of the interrupt."""
    # Such as why the caller ended. Python puts it behind every error that is raised from now on.
    before = {id(err) for err in _behind(sys.exception())}
    try:
        yield
    except Exception as err:
        problems.append(clean(f"{about}{step}: {err}", ()))
        new = [one for one in _behind(err) if id(one) not in before]
        if interrupts := [one for one in new if not isinstance(one, Exception)]:
            problems.append(f"{about}{step}: {type(interrupts[-1]).__name__}")
            raise interrupts[-1]  # noqa: B904
    except BaseException as err:
        # Nobody knows how far the step got, so that is a problem as well.
        problems.append(f"{about}{step}: {type(err).__name__}")
        raise


class Closing:
    """What has to be closed, each for itself, and what is raised when all of it is.

    An error while something closes is a problem of the job. An interrupt, or a phase that was
    cancelled, is held back until the rest is closed too. No plain error ever takes its place.
    """

    def __init__(self, problems: list[str] | None = None, step: Step = Step.CLOSE) -> None:
        self.problems = list[str]() if problems is None else problems
        self._step = step
        self._open: list[AbstractContextManager[object]] = []
        self._raised: BaseException | None = None

    def enter[T](self, context: AbstractContextManager[T]) -> T:
        value = context.__enter__()
        self._open.append(context)
        return value

    def hold(self, err: BaseException) -> None:
        """Raise it at the end. The first one counts, but an interrupt before any plain error."""
        first, later = self._raised, err
        if first is later:
            return
        if first is None or (isinstance(first, Exception) and not isinstance(later, Exception)):
            first, later = later, first
        self._raised = first
        if later:
            first.add_note("Also: " + "".join(traceback.format_exception_only(later)))

    def close(self) -> None:
        """The last one first. What is closed by now stays so, however often this is called."""
        while self._open:
            context = self._open.pop()
            try:
                with noting(self.problems, self._step):
                    context.__exit__(None, None, None)
            except BaseException as err:
                self.hold(err)

    def __enter__(self) -> Self:
        return self

    def __exit__(self, _: object, err: BaseException | None, __: object) -> None:
        if err:
            self.hold(err)
        self.close()
        if self._raised is None:
            return
        if self.problems:
            self._raised.add_note("At the end of the job: " + "; ".join(self.problems))
        if self._raised is not err:
            raise self._raised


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
