"""The end of a job when something goes wrong in it: what was known before stays, nothing passes."""

from __future__ import annotations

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
from syn_recipe.jobs.steps import Step, noting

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


def _live(root: Path) -> JsonObject:
    platform = Platform(root)
    with live.opened(platform.live()) as job:
        (platform.project / "value.txt").write_text("good\n")
        assert _tool(job.client, "builder", "test", "package=core")[0] == 0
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

    monkeypatch.setattr(run, "noting", seen)
    monkeypatch.setattr(live, "noting", seen)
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

    monkeypatch.setattr(run, "noting", seen)
    monkeypatch.setattr(live, "noting", seen)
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
