"""Did the builds in a job's record really run? Ask the build service about each of them.

The record (``calls.jsonl``) is the claim, and only the service's own answer is evidence. Each call
that claims a verdict is PROVEN, CONTRADICTED or UNPROVEN, and so is the whole job. JSON goes to
stdout, a summary to stderr. Exit code: 0 proven, 3 unproven, 4 contradicted, 2 if nothing was
checked.

Who is trusted:

- The record is not. Anybody may have written any line of it.
- The service's own part of an answer is (id, repository, commit, operation, state, outcome), if it
  is well formed. Nothing here defends against a service that lies.
- The worker's part (``result``) can be wrong, because the tested code ran where it was made. It has
  to agree with the service's part, with itself and with the record. That finds a mistake, and not
  every forgery: what only the worker says, only the worker says.
"""

from __future__ import annotations

import argparse
import json
import math
import os
import re
import stat
import subprocess
import sys
import time
from collections import Counter
from dataclasses import dataclass
from enum import StrEnum
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING, Annotated, Literal

from pydantic import (
    AwareDatetime,
    ConfigDict,
    Field,
    StringConstraints,
    ValidationError,
    field_validator,
)

# The broker's rules for a report that can count. They must not differ from the ones here.
from syn_recipe.evals.broker import _REPORTED, _contradicts_itself
from syn_recipe.evals.trees import GitError, git
from syn_recipe.jobs.build_history import (
    COMMIT_ID,
    JOB_ID,
    KNOWN_RESULT,
    ROUNDED,
    BuildResult,
    History,
    Loose,
    NoAnswerError,
    NotNegative,
    thousandths,
)
from syn_recipe.jobs.record_line import LEFT_OUT, MOST_LINE_BYTES
from syn_recipe.loader import RecipeError
from syn_recipe.manifest import ExitClass, Strict, is_contract_name
from syn_recipe.runtime.hook_dispatch import HookFailure, as_text, parse_object

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable

    from syn_recipe.jobs.build_history import BuildJob
    from syn_recipe.runtime.hook_dispatch import JsonObject

MOST_RECORD_BYTES = 16 * 1024 * 1024
# Each is a request to the service.
MOST_CLAIMS = 200
# For everything after the record was read. What is not reached is unproven.
COMMAND_LIMIT_S = 300.0
_GIT_LIMIT_S = 20.0
# How far the clocks of the broker and of a worker may be apart. Both also cut off fractions.
CLOCK_SLACK_MS = 5000
# The worker takes all its times from one clock, and its overhead is what the others leave of the
# whole. So only the rounding of a sum can make them too long, or the overhead negative.
_ROUNDING_MS = 10
# The broker writes the length of a call with one decimal.
_CALL_ROUNDING_MS = 50 + _ROUNDING_MS

# What the service calls an operation of the contract.
_KINDS = {
    "test": "test",
    "test-report": "test",
    "build": "build",
    "check": "check",
    "clippy": "clippy",
    "doc": "doc",
}
# What only a build has in its line. The broker leaves these empty for any other tool.
_OF_A_BUILD = ("commit", "build_job", "build_secs", "crates_compiled", "place")
_VERDICTS = (ExitClass.PASS, ExitClass.FAIL)
_WITHOUT_A_VERDICT = ("queued", "running", "failed", "cancelled")
_NOT_SAID = "the service does not say"


class Verdict(StrEnum):
    PROVEN = "PROVEN"
    UNPROVEN = "UNPROVEN"
    CONTRADICTED = "CONTRADICTED"


EXIT_REFUSED = 2
# Not 1: that is how Python ends when it fails by itself.
_EXITS = {Verdict.PROVEN: 0, Verdict.UNPROVEN: 3, Verdict.CONTRADICTED: 4}

# A call is proven only if each of these was looked at and agreed.
NEEDED = frozenset(
    {
        *("record", "build_job", "form", "repo", "commit", "source", "operation"),
        *("package", "arguments", "outcome", "cost", "time", "attempt"),
    }
)


class RecordError(RecipeError):
    """The record is not one that can be checked at all."""


class _Inputs(Strict):
    package: Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9_][A-Za-z0-9_-]{0,63}$")]


class _File(Strict):
    name: Annotated[str, StringConstraints(pattern=r"^[a-z0-9][a-z0-9._-]{0,63}$")]
    type: Literal["image/png", "image/jpeg", "video/webm", "video/mp4"]
    # Strict, or true and "9" would be numbers.
    size: Annotated[int, Field(strict=True, ge=0)]
    sha256: Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{64}$")]


class _Files(Strict):
    files: tuple[_File, ...]


class _NoFiles(Strict):
    refused: Annotated[str, StringConstraints(min_length=1)]


class Claim(Loose):
    """What a line has to say before it can be compared with anything.

    These are all fields that the broker writes, but for the schema, which was looked at before.
    With any other, the line could say two things.
    """

    model_config = ConfigDict(extra="forbid")

    # Words for people, which nobody confirms, so they are not repeated.
    detail: str = Field(exclude=True)
    # Of an operation that returns files (ADR-082, D9). The service knows nothing of them, so they
    # are not repeated either.
    returned_files: _Files | _NoFiles | None = Field(default=None, exclude=True)
    tool: Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9._-]{1,200}$")]
    # Where the operator let it run, not where it ran. Records from before that have none.
    # Names are what the build tool accepts (`places_in`).
    place: Annotated[str, StringConstraints(pattern=r"^[a-z0-9][a-z0-9_-]*$")] | None = None
    job: Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9._-]{1,200}$")]
    contract: str
    # When the call had ended, and how long it took.
    at: AwareDatetime
    seconds: Annotated[float, Field(ge=0, le=7 * 86_400), ROUNDED]
    outcome: Literal["pass", "fail"]
    operation: Literal["test", "test-report", "build", "check", "clippy", "doc"]
    commit: Annotated[str, StringConstraints(pattern=COMMIT_ID)]
    build_job: Annotated[str, StringConstraints(pattern=JOB_ID)]
    # Another input would change the build in a way that nobody here can compare.
    inputs: _Inputs
    build_secs: NotNegative | None
    crates_compiled: Annotated[int, Field(ge=0)] | None

    @field_validator("contract")
    @classmethod
    def _is_one_that_a_job_takes(cls, value: str) -> str:
        if not is_contract_name(value):
            msg = "no id and version of a contract"
            raise ValueError(msg)
        return value

    @field_validator("returned_files", mode="before")
    @classmethod
    def _is_left_out_if_there_is_none(cls, value: object) -> object:
        if value is None:
            msg = "the broker writes no null here"
            raise ValueError(msg)
        return value


class Check(Strict):
    """One field of a call, compared."""

    field: str
    verdict: Verdict
    why: str = ""


class CallProof(Strict):
    # Counted from 1.
    line: int
    verdict: Verdict
    # What the line claims, or nothing if it cannot be read.
    claim: Claim | None
    checks: tuple[Check, ...]


class JobProof(Strict):
    schema_: Literal["syn137.build-proof/v1"] = Field(
        default="syn137.build-proof/v1", alias="schema"
    )
    verdict: Verdict
    repo: str
    calls: tuple[CallProof, ...]
    # Lines that claim no verdict of a build: refused, without a verdict, or of another tool.
    lines_without_a_claim: int


@dataclass(frozen=True)
class Record:
    """The lines of a record that matter here, with their numbers."""

    claims: tuple[tuple[int, Claim], ...]
    # Any of them could have been a claim.
    unreadable: tuple[CallProof, ...]
    others: int


@dataclass(frozen=True)
class Evidence:
    """Whom to ask. ``tree`` gives the tree of a commit, or None if nobody here has it.

    Each can also raise ``NoAnswerError``, and so does ``left``, the seconds that remain, if none do.
    """

    repo: str
    job: Callable[[str], BuildJob]
    tree: Callable[[str], str | None]
    # The contract of the build tool, if the caller named it.
    tool: str | None = None
    left: Callable[[], float] = lambda: math.inf


def _proven(field: str, why: str = "") -> Check:
    return Check(field=field, verdict=Verdict.PROVEN, why=why)


def _unproven(field: str, why: str) -> Check:
    return Check(field=field, verdict=Verdict.UNPROVEN, why=why)


def _contradicted(field: str, why: str) -> Check:
    return Check(field=field, verdict=Verdict.CONTRADICTED, why=why)


def judge(checks: tuple[Check, ...]) -> Verdict:
    """Proven only if everything that is needed was looked at, and everything agreed."""
    found = {one.verdict for one in checks}
    if Verdict.CONTRADICTED in found:
        return Verdict.CONTRADICTED
    is_complete = {one.field for one in checks} >= NEEDED
    return Verdict.PROVEN if is_complete and found == {Verdict.PROVEN} else Verdict.UNPROVEN


def worst(verdicts: Iterable[Verdict]) -> Verdict:
    """Nothing at all proves nothing."""
    found = {*verdicts}
    if Verdict.CONTRADICTED in found:
        return Verdict.CONTRADICTED
    return Verdict.PROVEN if found == {Verdict.PROVEN} else Verdict.UNPROVEN


# --- the record, which anybody may have written -------------------------------


def load_record(path: Path) -> bytes:
    try:
        # Not blocking: a pipe without a writer would never open.
        with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as file:
            if not stat.S_ISREG(os.fstat(file.fileno()).st_mode):
                msg = "the record is not a plain file"
                raise RecordError(msg)
            raw = file.read(MOST_RECORD_BYTES + 1)
    except OSError as err:
        msg = f"the record cannot be read: {err.strerror}"
        raise RecordError(msg) from err
    if len(raw) > MOST_RECORD_BYTES:
        msg = f"the record has more than {MOST_RECORD_BYTES} bytes"
        raise RecordError(msg)
    return raw


def read_record(raw: bytes, tool: str | None = None) -> Record:
    """``tool``: the id of the build tool's contract. Without it every verdict has to be a build."""
    claims: list[tuple[int, Claim]] = []
    unreadable: list[CallProof] = []
    others = 0
    lines = [_parsed(text) for text in raw.removesuffix(b"\n").split(b"\n")] if raw else []
    names = _names_of(tool, lines)
    for number, line in enumerate(lines, 1):
        found = {"line"} if line is None else _claim_in(line, tool, names)
        if found is None:
            others += 1
        elif isinstance(found, Claim):
            claims.append((number, found))
        else:
            unreadable.append(_unreadable(number, found))
        if len(claims) + len(unreadable) > MOST_CLAIMS:
            msg = f"the record has more than {MOST_CLAIMS} calls to check"
            raise RecordError(msg)
    return Record(tuple(claims), tuple(unreadable), others)


def _parsed(text: bytes) -> JsonObject | None:
    """The line, or None if it is no tool call."""
    if len(text) > MOST_LINE_BYTES:
        return None
    try:
        line = parse_object(text, "the line")
    except HookFailure:
        return None
    is_known = line.pop("schema", None) == "syn137.tool-call/v1"
    return line if is_known and line.get("outcome") in [*ExitClass] else None


def _names_of(tool: str | None, lines: list[JsonObject | None]) -> set[str]:
    """What the recipe calls the build tool."""
    return {as_text(x.get("tool")) for x in lines if x and _tool_of(x) == tool}


def _claim_in(line: JsonObject, tool: str | None, names: set[str]) -> Claim | set[str] | None:
    """What it claims, or the fields that are wrong, or None if it claims nothing of a build."""
    # It is no evidence for a build, whatever its outcome is, and may not pass unseen either.
    is_cut = LEFT_OUT in line
    has_a_verdict = is_cut or line.get("outcome") in [*_VERDICTS]
    if not has_a_verdict or (tool and _is_of_another(line, tool, names)):
        return None
    if is_cut:
        return {LEFT_OUT}
    try:
        return Claim.model_validate_json(json.dumps(line))
    except ValidationError as err:
        return _fields_in(err)


def _fields_in(err: ValidationError) -> set[str]:
    """The names of our fields that are wrong. Any other name was chosen by whoever wrote the line."""
    names = {str((*error["loc"], "")[0]) for error in err.errors()}
    return {name if name in Claim.model_fields else "line" for name in names}


def _tool_of(line: JsonObject) -> str:
    """The id of the contract, if that is a proper one."""
    contract = as_text(line.get("contract"))
    return contract.partition("@")[0] if is_contract_name(contract) else ""


def _is_of_another(line: JsonObject, tool: str, names: set[str]) -> bool:
    """Whether everything in the line is about another tool, and nothing about a build."""
    if any(line.get(key) is not None for key in _OF_A_BUILD):
        return False
    contract, name = _tool_of(line), as_text(line.get("tool"))
    operation = as_text(line.get("operation"))
    if not (contract and name and operation):
        return False
    return contract != tool and name not in names and operation not in _KINDS


def _unreadable(number: int, fields: set[str]) -> CallProof:
    why = "missing in the record, or not in its form"
    if fields == {LEFT_OUT}:
        why = "the broker left out something of this call that did not fit in the record"
    checks = tuple(_unproven(name, why) for name in sorted(fields))
    return CallProof(line=number, verdict=Verdict.UNPROVEN, claim=None, checks=checks)


# --- the claim against the service's answer -----------------------------------


def _shown(value: object) -> str:
    """Text of others only if it is a plain word, so that a summary cannot be made to lie."""
    text = " ".join(map(str, value)) if isinstance(value, tuple) else str(value)
    return text if re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._/-]{0,99}", text) else "something else"


def _compare(field: str, claimed: object, *said: object) -> Check:
    """Everything that is said has to fit, and nothing may be missing."""
    if claimed is None:
        return _unproven(field, "the record does not say")
    if other := [value for value in said if value is not None and value != claimed]:
        return _contradicted(field, f"the service says {_shown(other[0])}")
    if None in said:
        return _unproven(field, _NOT_SAID)
    return _proven(field)


def _lowest(checks: Iterable[Check]) -> Check:
    order = (Verdict.CONTRADICTED, Verdict.UNPROVEN, Verdict.PROVEN)
    return min(checks, key=lambda one: order.index(one.verdict))


def compare(claim: Claim, evidence: Evidence, job: BuildJob) -> tuple[Check, ...]:
    """Every check that needs the service's answer."""
    result = job.result or BuildResult()
    kind = _KINDS[claim.operation]
    ways = ("op", "operation")
    if result.schema_ not in (None, KNOWN_RESULT):
        # Its fields can mean anything, so none of them is read.
        why = f"the result is not in the known form, version {KNOWN_RESULT}"
        return (_unproven("form", why),)
    return (
        _compare("form", KNOWN_RESULT, result.schema_),
        _compare("build_job", claim.build_job, job.job_id, *result.said("job_id")),
        _compare("repo", evidence.repo, job.repo, *result.said("repo")),
        _commit(claim, job, result, evidence),
        _compare("source", False, result.source.dirty),
        _compare("operation", kind, job.op, *job.said("operation"), *result.said(*ways)),
        _compare("package", (claim.inputs.package,), result.packages),
        # The build tool never passes any. With some, a part of the tests can be left out.
        _compare("arguments", (), result.cargo_args, result.libtest_args),
        _outcome(claim, job, result),
        _cost(claim, result),
        _time(claim, result),
        _attempt(job, result),
        *_place(claim, job, result),
    )


def _place(claim: Claim, job: BuildJob, result: BuildResult) -> tuple[Check, ...]:
    """Only if both sides name one. It is not needed, because the service names none today."""
    if claim.place is None:
        return ()
    said = [place for place in (job.place, result.place) if place is not None]
    compared = _compare("place", claim.place, *said)
    # That the worker alone says the same is nothing to show.
    is_worth_saying = job.place is not None or compared.verdict is not Verdict.PROVEN
    return (compared,) if is_worth_saying else ()


def _attempt(job: BuildJob, result: BuildResult) -> Check:
    """A job can be tried again, elsewhere too. The result has to be from the try that counts."""
    pairs = ((job.attempt, result.attempt), (job.worker, result.worker))
    if any(None not in pair and pair[0] != pair[1] for pair in pairs):
        return _contradicted("attempt", "the result is from another attempt or worker")
    # An answer that names them only once cannot disagree with itself.
    return _proven("attempt")


def _commit(claim: Claim, job: BuildJob, result: BuildResult, evidence: Evidence) -> Check:
    """What was asked for, what a worker built, and whether that is what the call is about.

    The build tool may send files that nobody has pushed under a commit of its own. Then the
    commits differ and the trees do not.
    """
    ways = ("sha", "commit")
    said = {job.sha, *job.said("commit"), result.source.commit, *result.said(*ways)}
    if not all(re.fullmatch(COMMIT_ID, str(one)) for one in said):
        return _unproven("commit", "the service does not name a whole commit")
    if len(said) > 1:
        return _contradicted("commit", "a worker built another commit than it was asked for")
    built = said.pop()
    try:
        wanted = evidence.tree(claim.commit)
        real = wanted if built == claim.commit else evidence.tree(str(built))
    except NoAnswerError as err:
        return _unproven("commit", str(err))
    return _files(wanted, real, result.source.tree, is_the_same=built == claim.commit)


def _files(
    wanted: str | None, real: str | None, reported: str | None, *, is_the_same: bool
) -> Check:
    """The trees of the claimed and of the built commit, if they are here, and the worker's word."""
    known = {tree for tree in (wanted, real) if tree}
    if len(known) > 1:
        return _contradicted("commit", "the service built a commit with other files")
    for tree in known:
        compared = _compare("commit", tree, reported)
        if compared.verdict is not Verdict.PROVEN:
            return compared
    if is_the_same:
        return _proven("commit")
    if wanted is None:
        why = "the service built another commit, and nobody here can say if it has the same files"
        return _unproven("commit", why)
    if real is None:
        why = "built as another commit that is not in the clone: only the worker says it has these files"
        return _proven("commit", why)
    return _proven("commit")


def possible(kind: str, exit_class: ExitClass) -> tuple[str, ...]:
    """What a job of this kind can have reported for a call that ended like this.

    The broker's table, without what the build tool takes from no such job. The tool is a program
    of its own and can import nothing from here, so a test compares the two.
    """
    return tuple(o for o in _REPORTED[exit_class] if kind == "test" or o != "TEST_FAIL")


def _outcome(claim: Claim, job: BuildJob, result: BuildResult) -> Check:
    if job.state in _WITHOUT_A_VERDICT:
        return _contradicted("outcome", f"the service says the job is {job.state}")
    if job.state != "done" or job.outcome is None:
        return _unproven("outcome", _NOT_SAID)
    if job.outcome not in possible(_KINDS[claim.operation], ExitClass(claim.outcome)):
        return _contradicted("outcome", f"the service says {_shown(job.outcome)}")
    # The worker's word on both, as far as it repeats them.
    ended = (_compare("outcome", "done", *result.said("state")),)
    ended += (_compare("outcome", job.outcome, result.outcome),)
    if bad := [one for one in ended if one.verdict is not Verdict.PROVEN]:
        return _lowest(bad)
    if not _is_supported(job, result):
        return _unproven("outcome", "the service's result does not support its own outcome")
    return _proven("outcome")


def _is_supported(job: BuildJob, result: BuildResult) -> bool:
    """The rules of the broker, and of a test nothing they look at may be missing."""
    names = {"outcome", "counts", "failed", "tests", "unfinished_tests"}
    if _contradicts_itself(result.model_dump(mode="json", include=names, exclude_unset=True)):
        return False
    if job.op != "test":
        return True
    counts, failed = result.counts, result.failed
    if counts is None or failed is None or not {"passed", "failed", "ignored"} <= {*counts}:
        return False
    # Like the build tool: without one test that passed, or failed, there is no such verdict.
    needed = {"PASS": counts["passed"], "TEST_FAIL": min(counts["failed"], len(failed))}
    return needed.get(str(result.outcome), 1) > 0


def _cost(claim: Claim, result: BuildResult) -> Check:
    """The broker took both numbers from the same result, so they tie the line to this job."""
    return _lowest(
        (
            _compare("cost", claim.build_secs, result.build_secs),
            _compare("cost", claim.crates_compiled, result.crates_compiled),
        )
    )


def _time(claim: Claim, result: BuildResult) -> Check:
    if result.finished_unix is None or result.wall_secs is None:
        return _unproven("time", _NOT_SAID)
    whole = thousandths(result.wall_secs)
    if not _fits_into(whole, result):
        return _unproven("time", "the parts of the job do not fit into the whole")
    # Two clocks can be apart, and still a call is as long on one as on the other.
    longest = thousandths(claim.seconds) + _CALL_ROUNDING_MS
    if whole > longest:
        return _contradicted("time", "the service ran the job for longer than the call took")
    call_ended, job_ended = thousandths(claim.at.timestamp()), thousandths(result.finished_unix)
    earliest, latest = call_ended - longest - CLOCK_SLACK_MS, call_ended + CLOCK_SLACK_MS
    if earliest <= job_ended - whole and job_ended <= latest:
        return _proven("time")
    return _contradicted("time", "the service ran the job outside the time of the call")


def _fits_into(whole: int, result: BuildResult) -> bool:
    parts = (result.build_secs, result.test_secs, result.overhead_secs)
    building, testing, overhead = (thousandths(part or 0) for part in parts)
    # Never less than nothing: it must not make room for the others.
    is_long = building + testing + max(0, overhead) > whole + _ROUNDING_MS
    return overhead >= -_ROUNDING_MS and not is_long


def _in_the_record(claim: Claim, record: Record, tool: str | None) -> Check:
    """What the record has to agree on with itself. No service confirms the name of the job."""
    if len({one.job for _, one in record.claims}) > 1:
        return _unproven("record", "the record has calls of more than one job")
    if tool and claim.contract.partition("@")[0] != tool:
        return _unproven("record", "the call has a build job, and names another tool")
    return _proven("record")


def check(record: Record, evidence: Evidence) -> JobProof:
    uses = Counter(claim.build_job for _, claim in record.claims)

    def asked_about(claim: Claim) -> tuple[Check, ...]:
        if uses[claim.build_job] > 1:
            # Each request of the build tool starts a job of its own: the service joins no equal
            # requests and answers none from a cache. The broker writes an answer from an earlier
            # job as "no-verdict", which is no claim. So nothing makes this right.
            why = "another call claims the same job, and every call starts its own"
            return (_contradicted("build_job", why),)
        try:
            found = compare(claim, evidence, evidence.job(claim.build_job))
            # What was compared too late does not count either.
            evidence.left()
        except NoAnswerError as err:
            return (_unproven("build_job", str(err)),)
        return found

    calls = [*record.unreadable]
    for number, claim in record.claims:
        found = (_in_the_record(claim, record, evidence.tool), *asked_about(claim))
        calls.append(CallProof(line=number, verdict=judge(found), claim=claim, checks=found))
    return JobProof(
        verdict=worst(call.verdict for call in calls),
        repo=evidence.repo,
        calls=tuple(sorted(calls, key=lambda call: call.line)),
        lines_without_a_claim=record.others,
    )


# --- whom to ask ----------------------------------------------------------------


def _left_until(end: float) -> float:
    left = end - time.monotonic()
    if left <= 0:
        msg = f"not reached: the whole check may take {COMMAND_LIMIT_S:g} s"
        raise NoAnswerError(msg)
    return left


def _tree_in(clone: Path | None, left: Callable[[], float], commit: str) -> str | None:
    if clone is None:
        return None

    def asked(*args: str) -> str:
        # A clone that is not complete must not ask its server.
        offline = {"GIT_NO_LAZY_FETCH": "1"}
        return git(*args, cwd=clone, env=offline, limit_s=min(_GIT_LIMIT_S, left()))

    try:
        kind = asked("cat-file", "-t", commit)
        tree = asked("rev-parse", "--verify", f"{commit}^{{tree}}") if kind == "commit" else ""
    except subprocess.TimeoutExpired:
        msg = "git did not answer in time"
        raise NoAnswerError(msg) from None
    except (GitError, OSError):
        return None
    if not tree:
        # Git also finds the tree of a tag, and of a tree.
        msg = "what the record names is no commit in the clone"
        raise NoAnswerError(msg)
    return tree


# --- the answer ---------------------------------------------------------------


def cleaned(proof: JobProof, clean: Callable[[str], str]) -> JobProof:
    """Every text that somebody else could have chosen. Verdicts, numbers and names stay."""

    def claim_of(claim: Claim) -> Claim:
        return claim.model_copy(
            update={
                "job": clean(claim.job),
                "contract": clean(claim.contract),
                "commit": clean(claim.commit),
                "tool": clean(claim.tool),
                "build_job": clean(claim.build_job),
                "place": claim.place and clean(claim.place),
                "inputs": _Inputs.model_construct(package=clean(claim.inputs.package)),
            }
        )

    calls = tuple(
        call.model_copy(
            update={
                "claim": call.claim and claim_of(call.claim),
                "checks": tuple(c.model_copy(update={"why": clean(c.why)}) for c in call.checks),
            }
        )
        for call in proof.calls
    )
    return proof.model_copy(update={"repo": clean(proof.repo), "calls": calls})


def in_words(proof: JobProof) -> str:
    said = [f"{proof.verdict}: calls with a verdict to prove for {proof.repo}: {len(proof.calls)}"]
    for call in proof.calls:
        claim = call.claim
        about = f"{claim.operation} {claim.inputs.package}: {claim.outcome}" if claim else ""
        said.append(f"  line {call.line}: {call.verdict}  {about}".rstrip())
        said += [f"    {one.field}: {one.verdict}, {one.why}" for one in call.checks if one.why]
        if claim:
            said.append(f"    {_asked_for(claim, call.checks)}")
    return "\n".join(said)


def _asked_for(claim: Claim, checks: tuple[Check, ...]) -> str:
    if claim.place is None:
        return "no place was recorded"
    if any(one.field == "place" for one in checks):
        return f"asked for place {claim.place}, compared with the service's answer"
    return f"asked for place {claim.place}, which nothing here confirms"


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python -m syn_recipe.jobs.proof", description=__doc__)
    parser.add_argument("record", type=Path, help="calls.jsonl of the job")
    parser.add_argument("--repo", required=True, metavar="OWNER/NAME", help="what it had to build")
    parser.add_argument(
        "--clone", type=Path, help="with the commits of the job: compares also what is in them"
    )
    parser.add_argument(
        "--tool",
        metavar="CONTRACT_ID",
        help="the build tool, if the job also had tools that build nothing",
    )
    return parser


def _checked(args: argparse.Namespace) -> None:
    if not re.fullmatch(r"[A-Za-z0-9._-]+/[A-Za-z0-9._-]+", args.repo):
        msg = "--repo has to be OWNER/NAME"
        raise RecordError(msg)
    if args.tool is not None and not is_contract_name(f"{args.tool}@1.0.0"):
        msg = "--tool has to be the id of a contract, without its version"
        raise RecordError(msg)
    if args.clone and not args.clone.is_dir():
        msg = "--clone is no directory"
        raise RecordError(msg)


def main() -> None:
    args = _parser().parse_args()
    try:
        _checked(args)
        record = read_record(load_record(args.record), args.tool)
        history = History.from_env(os.environ, Path.home())
    except RecipeError as err:
        print(f"refused: {err}", file=sys.stderr)
        sys.exit(EXIT_REFUSED)
    left = partial(_left_until, time.monotonic() + COMMAND_LIMIT_S)
    evidence = Evidence(
        repo=args.repo,
        job=lambda job_id: history.job(job_id, left()),
        tree=partial(_tree_in, args.clone, left),
        tool=args.tool,
        left=left,
    )
    # Nothing here repeats the credential. The service or the record could.
    proof = cleaned(check(record, evidence), history.without_credential)
    print(proof.model_dump_json(by_alias=True, indent=2))
    print(in_words(proof), file=sys.stderr)
    sys.exit(_EXITS[proof.verdict])


if __name__ == "__main__":
    main()
