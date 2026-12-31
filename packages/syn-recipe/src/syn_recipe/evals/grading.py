"""Decide whether a tree solves a task, from named test results only."""

from __future__ import annotations

import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Self

from pydantic import ValidationError, model_validator

from syn_recipe.evals.broker import counts_in, tests_counted
from syn_recipe.evals.trees import commit_tree, export_base, git, printable, write_whole
from syn_recipe.manifest import ExitClass, Strict
from syn_recipe.runtime.hook_dispatch import as_texts
from syn_recipe.tools import InvalidCallError

if TYPE_CHECKING:
    from collections.abc import Collection, Sequence

    from syn_recipe.evals.broker import Builder
    from syn_recipe.evals.pack import Pack, Task
    from syn_recipe.tools import ToolResult


class NoVerdictError(RuntimeError):
    """The build service gave no usable answer. Rerun; it says nothing about the tree."""


class KeptReportError(RuntimeError):
    """A stored verdict is not what this runner would have written there."""


class UnusableTaskError(RuntimeError):
    """The task cannot tell a fix from no fix, so nothing may be scored on it."""


class Reference(Strict):
    """What the task's own commits do. Every trial is graded against this."""

    # The one trial or reference that it was made for.
    owner: str
    task: str
    base: str
    gold: str
    # Base with gold's tests, which was seen to fail. Who changes nothing submits this commit.
    unfixed: str
    # Full names, as the build tool reports them.
    must_pass: tuple[str, ...]
    # Tests that pass both at base and at gold: the ones a solution may not break.
    must_still_pass: tuple[str, ...]

    def is_for(self, task: Task) -> bool:
        both = set(self.must_pass) & set(self.must_still_pass)
        is_same = (self.task, self.base, self.gold) == (task.id, task.base, task.gold)
        return is_same and bool(self.must_pass and self.must_still_pass) and not both


@dataclass(frozen=True)
class Grade:
    fail_to_pass: bool
    # None when that is not known: nothing compiled, or the builds disagree.
    pass_to_pass: bool | None
    build_passed: bool
    detail: str


class Report(Strict):
    """One build of one commit: how every test in the package ended."""

    # The one trial or reference that it was made for.
    owner: str
    job: str
    repo: str
    commit: str
    package: str
    build_passed: bool
    passed: frozenset[str]
    failed: frozenset[str]
    ignored: frozenset[str]
    # The tool says that compiling is what failed. An empty list of tests alone is no proof.
    is_build_failure: bool
    # The tests stopped halfway. As after a build failure, one that is not listed may still work.
    is_crash: bool
    # Tests that ran but share a name with another one. If one disappears, nobody can see it.
    namesakes: int = 0

    @model_validator(mode="after")
    def _is_possible(self) -> Self:
        """Also for one that was stored: the broker only sees new ones."""
        tests = (*self.passed, *self.failed, *self.ignored)
        if self.build_passed:
            fits = not (self.failed or self.is_build_failure or self.is_crash)
        elif self.is_build_failure:
            fits = not (tests or self.is_crash)
        else:
            fits = self.is_crash or bool(self.failed)
        if not fits or len(set(tests)) < len(tests):
            msg = f"the report of job {self.job} contradicts itself"
            raise ValueError(msg)
        return self

    def lost(self, test: str) -> bool:
        return test in self.failed or not (
            test in self.passed or self.is_crash or self.is_build_failure
        )


def _as_stored(name: str) -> str:
    """Two names never become one: a backslash is always doubled, except in what we spell out."""
    return printable(name.replace("\\", "\\\\"))


def read_report(result: ToolResult, owner: str) -> Report:
    """From a result the broker has accepted, so its outcome fits its exit code."""
    build_passed = result.outcome is ExitClass.PASS
    how = result.data.get("outcome")
    tests = result.data.get("tests")
    if not isinstance(tests, dict):
        msg = "the build tool did not list the tests it ran"
        raise NoVerdictError(msg)
    allowed = ("ok", "ignored") if build_passed else ("ok", "ignored", "failed")
    if any(ended not in allowed for ended in tests.values()):
        msg = f"a test in the report ended in a way that does not fit {result.outcome}"
        raise NoVerdictError(msg)

    if (how == "BUILD_FAIL" and tests) or (how == "TEST_FAIL" and not tests):
        msg = f"{how} does not fit a report with {len(tests)} tests"
        raise NoVerdictError(msg)

    if how == "TEST_FAIL" and "failed" not in tests.values():
        msg = "TEST_FAIL does not fit a report in which no test failed"
        raise NoVerdictError(msg)

    def ended(as_: str) -> frozenset[str]:
        return frozenset(_as_stored(name) for name, outcome in tests.items() if outcome == as_)

    failures = len({*as_texts(result.data.get("failed"))})
    ran = tests_counted(counts_in(result.data), list(tests.values()), failures)
    return Report(
        owner=owner,
        job=str(result.data.get("job_id")),
        repo=str(result.data.get("repo")),
        commit=str(result.data.get("commit")),
        package=" ".join(as_texts(result.data.get("packages"))),
        build_passed=build_passed,
        passed=ended("ok"),
        failed=ended("failed"),
        ignored=ended("ignored"),
        is_build_failure=how == "BUILD_FAIL",
        is_crash=how == "CRASH",
        namesakes=max(0, ran - len(tests)),
    )


def _read(path: Path) -> list[Report]:
    # Not splitlines(): the name of a test can hold one of the line breaks of Unicode.
    try:
        reports = [Report.model_validate_json(line) for line in path.read_text().split("\n")]
    except ValidationError as err:
        msg = f"{path} holds something else than verdicts of this runner"
        raise KeptReportError(msg) from err
    if any(report.commit != path.stem for report in reports):
        msg = f"{path} holds verdicts about another commit than its name says"
        raise KeptReportError(msg)
    return reports


def kept_jobs(kept: Path, owner: str) -> tuple[str, ...]:
    """The jobs of every verdict that was kept in this directory, which is ``owner``'s."""
    reports = [report for path in sorted(kept.glob("*.jsonl")) for report in _read(path)]
    if any(report.owner != owner for report in reports):
        msg = f"{kept} holds a verdict that was made for something else"
        raise KeptReportError(msg)
    return tuple(report.job for report in reports)


def _reports(pack: Pack, task: Task, builder: Builder, commit: str, kept: Path) -> list[Report]:
    """Build until there are enough reports, counting the ones already in ``kept``.

    A report is written down before the next build is asked for. Otherwise a lost worker
    would erase a failure, and a flaky solution would get a second chance.
    """
    kept.mkdir(parents=True, exist_ok=True)
    path = kept / f"{commit}.jsonl"
    reports = _read(path) if path.exists() else []
    subject = (builder.owner, pack.repo, commit, task.package)
    if any((r.owner, r.repo, r.commit, r.package) != subject for r in reports):
        what = f"{pack.repo} {commit} {task.package}"
        msg = f"{path} holds a verdict about something else than {what} for {builder.owner}"
        raise KeptReportError(msg)

    def keep(result: ToolResult) -> None:
        reports.append(read_report(result, builder.owner))
        write_whole(path, "\n".join(r.model_dump_json() for r in reports))

    while len(reports) < pack.protocol.builds_per_verdict:
        try:
            result = builder.build(
                pack.report_operation, (("package", task.package),), commit, keep
            )
        except InvalidCallError as err:
            raise NoVerdictError(str(err)) from err
        if result.outcome not in (ExitClass.PASS, ExitClass.FAIL):
            msg = f"{result.outcome}: {result.detail}"
            raise NoVerdictError(msg)
    return reports


def _stable_report(
    pack: Pack, task: Task, builder: Builder, kept: Path, commit: str, what: str
) -> Report:
    first, *others = _reports(pack, task, builder, commit, kept)
    if any(other.model_copy(update={"job": first.job}) != first for other in others):
        msg = f"{task.id}: two builds of {what} end differently, so its tests are not reliable"
        raise UnusableTaskError(msg)
    if first.is_crash:
        msg = f"{task.id}: the tests of {what} crash, so nothing says how all of them end"
        raise UnusableTaskError(msg)
    if first.namesakes:
        msg = (
            f"{task.id}: {first.namesakes} tests of {what} have the name of another one, "
            "so a missing test could go unseen"
        )
        raise UnusableTaskError(msg)
    return first


def _full_name(task: Task, wanted: str, gold: Report) -> str:
    """A pack may give the test's own name. It has to mean exactly one test."""
    wanted = _as_stored(wanted)
    found = sorted(
        n
        for n in gold.passed | gold.failed | gold.ignored
        if n == wanted or n.endswith(f"::{wanted}")
    )
    if len(found) == 1 and found[0] in gold.passed:
        return found[0]
    why = f"could be {' or '.join(found[:3])}" if found[1:] else "does not pass on the merged fix"
    msg = f"{task.id}: {wanted} {why}"
    raise UnusableTaskError(msg)


def _check_untouched_files_stay(task: Task, clone: Path) -> None:
    """An agent that does nothing has to submit base itself.

    Git may rewrite a file on its way in, for example its line endings, if the project has
    attributes that it did not apply to its own files. That could even solve the task.
    """
    with tempfile.TemporaryDirectory() as tmp:
        untouched = Path(tmp, "base")
        export_base(clone, task.base, untouched)
        same = commit_tree(clone, task.base, untouched)
    if changed := git("diff", "--name-only", "--no-renames", task.base, same, cwd=clone):
        msg = (
            f"{task.id}: git itself changes {changed.splitlines()[0]} when nobody has touched it. "
            "Its .gitattributes do not fit the files at base"
        )
        raise UnusableTaskError(msg)


def _check_files(task: Task, clone: Path) -> None:
    """Refuse a task whose commits do not belong together, or that lists a link."""
    parents = git("rev-list", "--parents", "-n", "1", task.gold, cwd=clone).split()[1:]
    if parents[:1] != [task.base]:
        msg = f"{task.id}: base is {task.base}, but the parent of {task.gold} is {parents[:1]}"
        raise UnusableTaskError(msg)
    _check_untouched_files_stay(task, clone)
    for path in task.trusted_files:
        # Behind a link would be a file that the agent can change, and nobody would put it back.
        # The fix can put a file where a directory was, but to delete one, its files are listed.
        at_gold = git("ls-tree", task.gold, "--", path, cwd=clone)
        at_base = git("ls-tree", task.base, "--", path, cwd=clone)
        was_fine = ("100", "040") if at_gold else ("100",)
        if not (at_gold or "100").startswith("100") or not (at_base or "100").startswith(was_fine):
            msg = f"{task.id}: {path} is not a regular file; list the file that it leads to"
            raise UnusableTaskError(msg)


def _without_the_fix(
    pack: Pack, task: Task, builder: Builder, kept: Path, must_pass: tuple[str, ...]
) -> Report:
    """The regression tests alone, for a task whose hidden tests do not compile there."""
    others = commit_tree(
        builder.checkout, task.base, take_from=task.gold, take=task.regression_test_files
    )
    known = _stable_report(
        pack, task, builder, kept, others, "the regression tests without the fix"
    )
    if known.is_build_failure:
        msg = f"{task.id}: its regression tests do not compile without the fix either"
        raise UnusableTaskError(msg)
    if early := sorted(known.passed.intersection(must_pass)):
        msg = f"{task.id}: {early[0]} already passes without the fix"
        raise UnusableTaskError(msg)
    return known


def make_reference(pack: Pack, task: Task, builder: Builder, kept: Path) -> Reference:
    """Build gold, and base with gold's tests. Refuse a task that proves nothing."""
    _check_files(task, builder.checkout)
    gold = _stable_report(pack, task, builder, kept, task.gold, "the merged fix")
    must_pass = tuple(_full_name(task, name, gold) for name in task.fail_to_pass)
    if not gold.build_passed:
        msg = f"{task.id}: other tests fail on the merged fix"
        raise UnusableTaskError(msg)
    known: Report | None = None
    if task.tests_need_the_fix_to_compile:
        known = _without_the_fix(pack, task, builder, kept, must_pass)
    with_tests = commit_tree(
        builder.checkout, task.base, take_from=task.gold, take=task.trusted_files
    )
    before = _stable_report(
        pack, task, builder, kept, with_tests, "the hidden tests without the fix"
    )
    _check_they_fail(task, must_pass, before)
    # In gold's version, which is the one that grades. The fix may have made a test stricter.
    without_fix = known or before
    both = gold.passed & without_fix.passed
    if not both:
        msg = f"{task.id}: no test passes before and after the fix, so nothing shows a regression"
        raise UnusableTaskError(msg)
    return Reference(
        owner=builder.owner,
        task=task.id,
        base=task.base,
        gold=task.gold,
        unfixed=with_tests,
        # Also those that the pack does not name: one that disappears must not go unseen.
        must_pass=tuple(dict.fromkeys((*must_pass, *sorted(gold.passed & without_fix.failed)))),
        must_still_pass=tuple(sorted(both)),
    )


def _check_they_fail(task: Task, must_pass: tuple[str, ...], before: Report) -> None:
    if task.tests_need_the_fix_to_compile:
        # The same tree without the hidden tests builds, so nothing but them is the reason.
        if not before.is_build_failure:
            msg = f"{task.id}: nothing shows that its tests fail to compile without the fix"
            raise UnusableTaskError(msg)
        return
    for name in must_pass:
        if name not in before.failed:
            how = "already passes" if name in before.passed else "does not run"
            msg = f"{task.id}: {name} {how} without the fix"
            raise UnusableTaskError(msg)


def submit(
    task: Task, builder: Builder, workspace: Path, leave_out: tuple[str, ...], name: str
) -> str:
    """Fix the agent's work as a commit with gold's test files. Nothing later can change it."""
    commit = commit_tree(
        builder.checkout,
        task.base,
        workspace,
        leave_out=leave_out,
        take_from=task.gold,
        take=task.trusted_files,
    )
    # A ref of its own, so git keeps the commit until it is graded.
    git("update-ref", f"refs/evals/{name}", commit, cwd=builder.checkout)
    return commit


def _without(names: Sequence[str], others: Collection[str]) -> list[str]:
    return [name for name in names if name not in others]


def _named(tests: dict[str, list[str]]) -> str:
    return "; ".join(f"{what}: {', '.join(names[:5])}" for what, names in tests.items() if names)


def grade(
    pack: Pack, task: Task, reference: Reference, builder: Builder, commit: str, kept: Path
) -> Grade:
    """The fix must work in every build. Something is broken if it fails in every build."""
    reports = _reports(pack, task, builder, commit, kept)
    build_passed = all(r.build_passed for r in reports)
    if all(r.is_build_failure for r in reports):
        return Grade(False, None, build_passed, "does not build")
    in_every_build = frozenset.intersection(*(frozenset(r.passed) for r in reports))
    missing, lucky = _without(reference.must_pass, in_every_build), list[str]()
    if commit == reference.unfixed:
        # The same files failed before. A test that passes in any build now is flaky.
        in_any_build = frozenset[str]().union(*(r.passed for r in reports))
        lucky = sorted(in_any_build.intersection(reference.must_pass))
        missing = list(reference.must_pass)
    lost = _without(reference.must_still_pass, in_every_build)
    broken = [n for n in lost if all(r.lost(n) for r in reports)]
    unsteady = _without(lost, broken)
    detail = _named(
        {
            "not fixed": missing,
            "passes now but failed before on the same files, so it is flaky": lucky,
            "broke": broken,
            "unsteady": unsteady,
        }
    )
    if any(r.is_crash for r in reports):
        detail = f"the tests crashed; {detail}"
    if not (detail or build_passed):
        detail = "another test in the package fails"
    still_pass = None if unsteady and not broken else not broken
    return Grade(not missing, still_pass, build_passed, detail)
