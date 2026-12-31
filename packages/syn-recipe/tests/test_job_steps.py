"""The end of a job when something goes wrong in it: what was known before stays, nothing passes."""

from __future__ import annotations

import asyncio
import contextlib
import json
import sys
from typing import TYPE_CHECKING, Any

import pytest
from test_job_live import Platform, _tool
from test_job_tools import Setup

from syn_recipe.evals.trees import GitError, git
from syn_recipe.jobs import __main__ as command
from syn_recipe.jobs import live, run, steps
from syn_recipe.jobs.broker import Desk
from syn_recipe.jobs.registry import NotSettledError
from syn_recipe.jobs.steps import Closing, Step, noting

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator, Mapping
    from contextlib import AbstractContextManager
    from pathlib import Path

    from syn_recipe.evals.trees import Exact
    from syn_recipe.jobs.broker import Ask
    from syn_recipe.jobs.files import Returned
    from syn_recipe.runtime.hook_dispatch import JsonObject
    from syn_recipe.tools import ToolResult

pytestmark = pytest.mark.unit

PASSES = "echo good > value.txt; tool builder test package=core > /dev/null"
type Break = Callable[[pytest.MonkeyPatch], None]


@pytest.fixture(autouse=True)
def _control(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    (tmp_path / "control").mkdir()
    monkeypatch.setenv("CONTROL", str(tmp_path / "control"))
    # The same errors are raised in many tests, and each of them is written on.
    for err in (*ENDS, *FAILS):
        vars(err).pop("__notes__", None) if err else None


def _git_fails(module: object, word: str) -> Break:
    """Only the one call of this module that has ``word`` in an argument."""

    def goes_wrong(patch: pytest.MonkeyPatch) -> None:
        def fails(*args: str, cwd: Path, env: Mapping[str, str] | None = None) -> str:
            if any(word in arg for arg in args):
                msg = f"git {word} failed"
                raise GitError(msg)
            return git(*args, cwd=cwd, env=env)

        patch.setattr(module, "git", fails)

    return goes_wrong


def _fails(*_: object, **__: object) -> None:
    raise OSError(28, "No space left on device")


def _left_out_fails(patch: pytest.MonkeyPatch) -> None:
    patch.setattr(run, "ignored_files", _fails)


def _copy_stays(patch: pytest.MonkeyPatch) -> None:
    real = live.commit_tree

    def commit_tree(clone: Path, base: str, files: Exact) -> str:
        commit = real(clone, base, files)
        # The only directory that is still to go is the copy at the end.
        patch.setattr("syn_recipe.jobs.snapshot.tempfile.TemporaryDirectory.cleanup", _fails)
        return commit

    patch.setattr(live, "commit_tree", commit_tree)


# Everything after the agent has ended, apart from the commit itself.
RUN: dict[Step, Break] = {
    Step.CLOSE: _git_fails(run, "remove"),
    Step.REF: _git_fails(run, "refs/syn/jobs/"),
    Step.LEFT_OUT: _left_out_fails,
}
LIVE: dict[Step, Break] = {
    Step.CLOSE: _git_fails(run, "remove"),
    Step.COPY: _copy_stays,
    Step.REF: _git_fails(live, "refs/syn/jobs/"),
    Step.TREE: _git_fails(live, "^{tree}"),
}


def _run(root: Path) -> JsonObject:
    return run.run(Setup(root).order(PASSES))


def _live(root: Path, ends: BaseException | None = None) -> JsonObject:
    platform = Platform(root)
    with live.opened(platform.live()) as job:
        (platform.project / "value.txt").write_text("good\n")
        assert _tool(job.client, "builder", "test", "package=core")[0] == 0
        if ends:
            raise ends
    return job.done


def _record(root: Path) -> dict[str, Any]:
    (path,) = [p for p in (root / "out/job.json", root / "ours/job/job.json") if p.exists()]
    return json.loads(path.read_text())


@pytest.mark.parametrize(("does", "broken"), [(_run, RUN), (_live, LIVE)])
def test_every_step_after_the_commit_is_in_the_list_of_this_test(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    does: Callable[[Path], JsonObject],
    broken: dict[Step, Break],
) -> None:
    taken = list[Step]()

    def seen(problems: list[str], step: Step, about: str = "") -> AbstractContextManager[None]:
        taken.append(step)
        return noting(problems, step, about)

    for module in (run, live, steps):
        monkeypatch.setattr(module, "noting", seen)
    done = does(tmp_path)
    assert {*taken} == {*broken, Step.COMMIT}
    assert (done["passed"], done["detail"]) == (["builder test core"], "")


@pytest.mark.parametrize(
    ("does", "step", "goes_wrong"),
    [(_run, *entry) for entry in RUN.items()] + [(_live, *entry) for entry in LIVE.items()],
)
def test_a_step_that_fails_loses_no_commit_and_nothing_has_passed(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    does: Callable[[Path], JsonObject],
    step: Step,
    goes_wrong: Break,
) -> None:
    ends = list[Step]()

    @contextlib.contextmanager
    def seen(problems: list[str], step: Step, about: str = "") -> Iterator[None]:
        with noting(problems, step, about):
            yield
        ends.append(step)

    for module in (run, live, steps):
        monkeypatch.setattr(module, "noting", seen)
    goes_wrong(monkeypatch)
    done = does(tmp_path)
    assert done["commit"]
    assert done["passed"] == []
    assert str(done["detail"]).startswith(f"{step}: ")
    # The others still ran.
    assert {*ends} == {*(RUN if does is _run else LIVE), Step.COMMIT}
    assert _record(tmp_path) == done


@pytest.mark.parametrize("does", [_run, _live])
def test_a_checkout_that_cannot_be_removed_stays_and_is_named(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, does: Callable[[Path], JsonObject]
) -> None:
    _git_fails(run, "remove")(monkeypatch)
    done = does(tmp_path)
    (checkout,) = [*tmp_path.glob("out/checkout-*"), *tmp_path.glob("ours/job/checkout-*")]
    assert f"{checkout} could not be removed" in str(done["detail"])


@pytest.mark.parametrize("does", [_run, _live])
def test_a_broken_broker_is_on_record_before_it_is_raised(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, does: Callable[[Path], JsonObject]
) -> None:
    real = Desk._remember

    def remember(desk: Desk, ask: Ask, result: ToolResult, returned: Returned | None) -> None:
        real(desk, ask, result, returned)
        desk._stop(NotSettledError("changed"))

    monkeypatch.setattr(Desk, "_remember", remember)
    with pytest.raises(NotSettledError, match="changed"):
        does(tmp_path)
    done = _record(tmp_path)
    assert done["commit"]
    assert (done["passed"], done["detail"]) == ([], "the broker failed")


@pytest.mark.parametrize("does", [_run, _live])
def test_a_record_that_cannot_be_written_is_an_error_that_has_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, does: Callable[[Path], JsonObject]
) -> None:
    monkeypatch.setattr(steps, "write_whole", _fails)
    with pytest.raises(OSError, match="No space left") as raised:
        does(tmp_path)
    (note,) = raised.value.__notes__
    assert json.loads(note.partition(": ")[2])["passed"] == ["builder test core"]


# --- what the end of the caller, and an interrupt, change about it ----------------


# How the one who opened the job can end, besides as it should.
ENDS = [None, ValueError("the container is gone"), asyncio.CancelledError("the phase is cancelled")]
FAILS = [OSError(5, "it does not close"), KeyboardInterrupt("now")]
# Everything that a job opens and has to close, in the order in which it is opened.
RUN_OPENS = ["checked_out", "holding", "open", "_started"]
LIVE_OPENS = ["holding", "checked_out", "holding", "open", "copied"]


type Opened = contextlib._GeneratorContextManager[object]


class _Wrapped:
    """Really closes, and then fails."""

    def __init__(self, context: Opened, err: BaseException | None, closed: list[str]) -> None:
        self.context, self.err, self.closed = context, err, closed
        self.name = context.gen.__name__

    def __enter__(self) -> object:
        return self.context.__enter__()

    def __exit__(self, *_: object) -> None:
        self.context.__exit__(None, None, None)
        self.closed.append(self.name)
        if self.err:
            raise self.err


def _closing(patch: pytest.MonkeyPatch, fails: dict[int, BaseException]) -> list[str]:
    """The names of what was closed. Those at the places in ``fails`` then raise an error."""
    real, closed, places = Closing.enter, list[str](), iter(range(99))

    def enter(closing: Closing, context: Opened) -> object:
        return real(closing, _Wrapped(context, fails.get(next(places)), closed))

    patch.setattr(Closing, "enter", enter)
    return closed


def _winner(*errors: BaseException | None) -> BaseException | None:
    """An interrupt before a plain error, and the first of two."""
    there = [err for err in errors if err]
    return next((err for err in there if not isinstance(err, Exception)), (*there, None)[0])


def _raised_by(does: Callable[[], object]) -> BaseException | None:
    try:
        does()
    except BaseException as err:
        return err
    return None


@pytest.mark.parametrize(("does", "opens"), [(_run, RUN_OPENS), (_live, LIVE_OPENS)])
def test_everything_that_a_job_opens_is_in_the_list_of_this_test(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    does: Callable[[Path], JsonObject],
    opens: list[str],
) -> None:
    closed = _closing(monkeypatch, {})
    does(tmp_path)
    # The last one first. The copy at the end is made when all the others are closed.
    by_now = [name for name in opens if name != "copied"]
    assert closed == [*reversed(by_now), *opens[len(by_now) :]]


@pytest.mark.parametrize("ends", ENDS)
@pytest.mark.parametrize(("step", "goes_wrong"), LIVE.items())
def test_a_step_that_fails_is_on_record_however_the_caller_ended(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    step: Step,
    goes_wrong: Break,
    ends: BaseException | None,
) -> None:
    goes_wrong(monkeypatch)
    assert _raised_by(lambda: _live(tmp_path, ends)) is ends
    done = _record(tmp_path)
    assert done["commit"]
    assert done["passed"] == []
    assert done["detail"].startswith(f"{step}: ")


@pytest.mark.parametrize("ends", ENDS)
@pytest.mark.parametrize("fails", FAILS)
@pytest.mark.parametrize("place", range(len(LIVE_OPENS) - 1))
def test_what_does_not_close_is_on_record_however_the_caller_ended(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    place: int,
    fails: BaseException,
    ends: BaseException | None,
) -> None:
    closed = _closing(monkeypatch, {place: fails})
    raised = _raised_by(lambda: _live(tmp_path, ends))
    # A plain error is only a problem, and nobody loses why the caller ended.
    is_plain = isinstance(fails, Exception)
    assert raised is (ends if is_plain else _winner(ends, fails))
    assert sorted(closed) == sorted(LIVE_OPENS)
    done = _record(tmp_path)
    assert done["commit"]
    assert done["passed"] == []
    assert done["detail"].startswith(f"{Step.CLOSE}: ")


@pytest.mark.parametrize("ends", ENDS)
@pytest.mark.parametrize("fails", FAILS)
@pytest.mark.parametrize("place", range(len(RUN_OPENS)))
def test_run_closes_the_rest_and_raises_what_counts(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    place: int,
    fails: BaseException,
    ends: BaseException | None,
) -> None:
    closed = _closing(monkeypatch, {place: fails})
    if ends:

        def exit_code(*_: object) -> None:
            raise ends

        monkeypatch.setattr(run, "_exit_code", exit_code)
    raised = _raised_by(lambda: _run(tmp_path))
    is_plain = isinstance(fails, Exception)
    assert raised is (ends if is_plain else _winner(ends, fails))
    assert sorted(closed) == sorted(RUN_OPENS)
    if raised:
        # Nobody waited for the command, so there is nothing to say about its files.
        assert not (tmp_path / "out/job.json").exists()
        assert str(Step.CLOSE) in "".join(raised.__notes__)
    else:
        assert (_record(tmp_path)["passed"], bool(_record(tmp_path)["commit"])) == ([], True)


@pytest.mark.parametrize(("does", "opens"), [(_run, RUN_OPENS), (_live, LIVE_OPENS[:-1])])
def test_no_error_after_an_interrupt_takes_its_place(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    does: Callable[[Path], JsonObject],
    opens: list[str],
) -> None:
    # The last one is closed first.
    last, interrupt = len(opens) - 1, KeyboardInterrupt("now")
    others = {place: OSError(5, f"number {place}") for place in range(last)}
    closed = _closing(monkeypatch, {last: interrupt} | others)
    raised = _raised_by(lambda: does(tmp_path))
    assert raised is interrupt
    assert {*opens} <= {*closed}
    # Each of them is named.
    assert all(f"number {place}" in "".join(interrupt.__notes__) for place in range(last))


@pytest.mark.parametrize("ends", ENDS)
def test_an_interrupt_while_the_record_is_made_ends_it_and_the_copy_is_gone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, ends: BaseException | None
) -> None:
    interrupt = KeyboardInterrupt("now")

    def commit_tree(*_: object) -> str:
        raise interrupt

    monkeypatch.setattr(live, "commit_tree", commit_tree)
    # And the copy does not go away without an error either.
    closed = _closing(monkeypatch, {len(LIVE_OPENS) - 1: OSError(5, "it stays")})
    assert _raised_by(lambda: _live(tmp_path, ends)) is _winner(ends, interrupt)
    assert sorted(closed) == sorted(LIVE_OPENS)
    assert not (tmp_path / "ours/job/job.json").exists()


@pytest.mark.parametrize("ends", ENDS[1:])
def test_a_record_that_cannot_be_written_does_not_hide_why_the_caller_ended(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, ends: BaseException
) -> None:
    monkeypatch.setattr(steps, "write_whole", _fails)
    assert _raised_by(lambda: _live(tmp_path, ends)) is ends
    notes = "".join(ends.__notes__)
    assert "No space left" in notes
    # The record is still somewhere.
    assert '"schema": "syn137.job/v1"' in notes


def test_an_interrupt_is_no_problem_of_a_step() -> None:
    problems = list[str]()
    with pytest.raises(KeyboardInterrupt), noting(problems, Step.REF):
        raise KeyboardInterrupt
    assert problems == []


def test_an_interrupted_platform_still_gets_its_record(tmp_path: Path) -> None:
    platform = Platform(tmp_path)
    with pytest.raises(KeyboardInterrupt), live.opened(platform.live()):
        raise KeyboardInterrupt
    assert _record(tmp_path)["commit"]


def test_a_job_whose_step_failed_does_not_end_with_0(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    setup = Setup(tmp_path)
    RUN[Step.REF](monkeypatch)
    words = [
        *("jobs", "run", str(setup.recipe), "--registry", str(setup.registry)),
        *("--repo", "octo/repo", "--clone", str(setup.clone), "--base", "HEAD"),
        *("--out", str(tmp_path / "out"), "--", "/bin/sh", "-c", PASSES),
    ]
    monkeypatch.setattr(sys, "argv", words)
    with pytest.raises(SystemExit) as ended:
        command.main()
    assert ended.value.code == 1


RECORD_OF_RUN = """{
  "schema": "syn137.job/v1",
  "job": "JOB",
  "agent": "main",
  "repo": "octo/repo",
  "base": "BASE",
  "exit_code": 0,
  "commit": "COMMIT",
  "passed": [
    "builder test core"
  ],
  "left_out": [],
  "detail": ""
}
"""
RECORD_OF_LIVE = """{
  "schema": "syn137.job/v1",
  "job": "JOB",
  "agent": "main",
  "repo": "octo/repo",
  "base": "BASE",
  "commit": "COMMIT",
  "tree": "TREE",
  "passed": [
    "builder test core"
  ],
  "left_out": [],
  "left_out_in_all": 0,
  "detail": ""
}
"""


@pytest.mark.parametrize(
    ("does", "text", "where"),
    [(_run, RECORD_OF_RUN, "out"), (_live, RECORD_OF_LIVE, "ours/job")],
)
def test_the_record_of_a_job_without_an_error_is_the_same_to_the_byte(
    tmp_path: Path, does: Callable[[Path], JsonObject], text: str, where: str
) -> None:
    done = does(tmp_path)
    for name in ("job", "base", "commit", "tree"):
        text = text.replace(name.upper(), str(done.get(name)))
    assert (tmp_path / where / "job.json").read_bytes() == text.encode()
