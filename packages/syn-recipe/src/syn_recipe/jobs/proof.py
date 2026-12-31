"""Did the builds in a job's record really run? Ask the build service about each of them.

The record (``calls.jsonl``) is the claim, and only the service's own answer is evidence. Each call
that claims a verdict is PROVEN, CONTRADICTED or UNPROVEN, and so is the whole job. JSON goes to
stdout, a summary to stderr. Exit code: 0 proven, 3 unproven, 4 contradicted, 2 if nothing was
checked.
"""

from __future__ import annotations

import argparse
import os
import re
import stat
import sys
from collections import Counter
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from typing import TYPE_CHECKING, Annotated, Literal

from pydantic import AwareDatetime, Field, StringConstraints, ValidationError

from syn_recipe.jobs.build_history import JOB_ID, BuildResult, History, Loose, NoAnswerError
from syn_recipe.loader import RecipeError
from syn_recipe.manifest import ExitClass, Strict
from syn_recipe.runtime.hook_dispatch import HookFailure, as_text, parse_object

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable

    from syn_recipe.jobs.build_history import BuildJob
    from syn_recipe.runtime.hook_dispatch import JsonObject

MOST_RECORD_BYTES = 16 * 1024 * 1024
MOST_LINE_BYTES = 256 * 1024
# Each is a request to the service.
MOST_CLAIMS = 200
# How far the clocks of the broker and of a worker may be apart. Both also cut off fractions.
CLOCK_SLACK_S = 5.0

# What the service calls an operation of the contract.
_KINDS = {
    "test": "test",
    "test-report": "test",
    "build": "build",
    "check": "check",
    "clippy": "clippy",
    "doc": "doc",
}
_OUTCOMES = {"pass": ("PASS",), "fail": ("TEST_FAIL", "BUILD_FAIL", "CRASH")}
_WITHOUT_A_VERDICT = ("queued", "running", "failed", "cancelled")
_NOT_SAID = "the service does not say"


class Verdict(StrEnum):
    PROVEN = "PROVEN"
    UNPROVEN = "UNPROVEN"
    CONTRADICTED = "CONTRADICTED"


EXIT_REFUSED = 2
# Not 1: that is how Python ends when it fails by itself.
_EXITS = {Verdict.PROVEN: 0, Verdict.UNPROVEN: 3, Verdict.CONTRADICTED: 4}


class RecordError(RecipeError):
    """The record is not one that can be checked at all."""


class _Inputs(Strict):
    package: Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9_][A-Za-z0-9_-]{0,63}$")]


class Claim(Loose):
    """What a line has to say before it can be compared with anything."""

    job: Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9._-]{1,200}$")]
    # When the call had ended, and how long it took.
    at: AwareDatetime
    seconds: Annotated[float, Field(ge=0, le=7 * 86_400)]
    outcome: Literal["pass", "fail"]
    operation: Literal["test", "test-report", "build", "check", "clippy", "doc"]
    commit: Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{40}$")]
    build_job: Annotated[str, StringConstraints(pattern=JOB_ID)]
    # Another input would change the build in a way that nobody here can compare.
    inputs: _Inputs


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


def worst(verdicts: Iterable[Verdict]) -> Verdict:
    """Nothing at all proves nothing."""
    found = {*verdicts} or {Verdict.UNPROVEN}
    for verdict in (Verdict.CONTRADICTED, Verdict.UNPROVEN):
        if verdict in found:
            return verdict
    return Verdict.PROVEN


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
    for number, text in enumerate(raw.removesuffix(b"\n").split(b"\n") if raw else (), 1):
        try:
            if not _claims_a_build(_parsed(text), tool):
                others += 1
                continue
            claims.append((number, Claim.model_validate_json(text)))
        except HookFailure:
            unreadable.append(_unreadable(number, {"line"}))
        except ValidationError as err:
            # Only the first part of a place is a name of ours. The rest can be anything.
            places = (error["loc"] for error in err.errors())
            unreadable.append(_unreadable(number, {str((*place, "line")[0]) for place in places}))
        if len(claims) + len(unreadable) > MOST_CLAIMS:
            msg = f"the record has more than {MOST_CLAIMS} calls to check"
            raise RecordError(msg)
    return Record(tuple(claims), tuple(unreadable), others)


def _parsed(text: bytes) -> JsonObject:
    if len(text) > MOST_LINE_BYTES:
        msg = "the line is too long"
        raise HookFailure(msg)
    line = parse_object(text, "the line")
    if line.get("schema") != "syn137.tool-call/v1" or line.get("outcome") not in [*ExitClass]:
        msg = "the line is no tool call"
        raise HookFailure(msg)
    return line


def _claims_a_build(line: JsonObject, tool: str | None) -> bool:
    if as_text(line.get("outcome")) not in _OUTCOMES:
        return False
    is_of_another_tool = tool and as_text(line.get("contract")).rpartition("@")[0] != tool
    # A line with a build job is one, whatever tool it names.
    return not is_of_another_tool or line.get("build_job") is not None


def _unreadable(number: int, fields: set[str]) -> CallProof:
    why = "missing in the record, or not in its form"
    checks = tuple(Check(field=f, verdict=Verdict.UNPROVEN, why=why) for f in sorted(fields))
    return CallProof(line=number, verdict=Verdict.UNPROVEN, claim=None, checks=checks)


# --- the claim against the service's answer -----------------------------------


def _shown(value: object) -> str:
    """Text of others only if it is a plain word, so that a summary cannot be made to lie."""
    text = " ".join(map(str, value)) if isinstance(value, tuple) else str(value)
    return text if re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._/-]{0,99}", text) else "something else"


def _compare(field: str, claimed: object, *said: object) -> Check:
    """Everything that is said has to fit, and nothing may be missing."""
    if other := [value for value in said if value is not None and value != claimed]:
        why = f"the service says {_shown(other[0])}"
        return Check(field=field, verdict=Verdict.CONTRADICTED, why=why)
    if None in said:
        return Check(field=field, verdict=Verdict.UNPROVEN, why=_NOT_SAID)
    return Check(field=field, verdict=Verdict.PROVEN)


def compare(claim: Claim, repo: str, job: BuildJob) -> tuple[Check, ...]:
    result = job.result or BuildResult()
    return (
        _compare("repo", repo, job.repo),
        # What it was asked to build, and what a worker then built.
        _compare("commit", claim.commit, job.sha, result.source.commit),
        # The worker names every operation but a test.
        _compare("operation", _KINDS[claim.operation], job.op, result.op or job.op),
        _compare("package", (claim.inputs.package,), result.packages),
        # The build tool never passes any. With some, a part of the tests can be left out.
        _compare("arguments", (), result.cargo_args, result.libtest_args),
        _outcome(claim, job, result),
        _time(claim, result),
    )


def _outcome(claim: Claim, job: BuildJob, result: BuildResult) -> Check:
    verdict, why = Verdict.PROVEN, ""
    if job.state in _WITHOUT_A_VERDICT:
        verdict, why = Verdict.CONTRADICTED, f"the service says the job is {job.state}"
    elif job.state != "done" or job.outcome is None:
        verdict, why = Verdict.UNPROVEN, _NOT_SAID
    elif job.outcome not in _OUTCOMES[claim.outcome]:
        verdict, why = Verdict.CONTRADICTED, f"the service says {_shown(job.outcome)}"
    elif result.outcome != job.outcome or not _is_counted(job, result):
        verdict, why = Verdict.UNPROVEN, "the service's result does not support its own outcome"
    return Check(field="outcome", verdict=verdict, why=why)


def _is_counted(job: BuildJob, result: BuildResult) -> bool:
    """Whether the counts of the tests fit the outcome, where it depends on them."""
    if job.op != "test" or job.outcome not in ("PASS", "TEST_FAIL"):
        return True
    if result.counts is None or result.counts.passed is None or result.counts.failed is None:
        return False
    if job.outcome == "PASS":
        return result.counts.passed > 0 and result.counts.failed == 0
    return result.counts.failed > 0


def _time(claim: Claim, result: BuildResult) -> Check:
    if result.finished_unix is None or result.wall_secs is None:
        return Check(field="time", verdict=Verdict.UNPROVEN, why=_NOT_SAID)
    ended = claim.at.timestamp()
    earliest, latest = ended - claim.seconds - CLOCK_SLACK_S, ended + CLOCK_SLACK_S
    if earliest <= result.finished_unix - result.wall_secs <= result.finished_unix <= latest:
        return Check(field="time", verdict=Verdict.PROVEN)
    why = "the service ran the job outside the time of the call"
    return Check(field="time", verdict=Verdict.CONTRADICTED, why=why)


def check(record: Record, repo: str, ask: Callable[[str], BuildJob]) -> JobProof:
    uses = Counter(claim.build_job for _, claim in record.claims)
    has_one_job = len({claim.job for _, claim in record.claims}) <= 1

    def asked_about(claim: Claim) -> tuple[Check, ...]:
        if uses[claim.build_job] > 1:
            # Each request of the build tool starts a job of its own: the service joins no equal
            # requests and answers none from a cache. The broker writes an answer from an earlier
            # job as "no-verdict", which is no claim. So nothing makes this right.
            why = "another call claims the same job, and every call starts its own"
            return (Check(field="build_job", verdict=Verdict.CONTRADICTED, why=why),)
        try:
            found = compare(claim, repo, ask(claim.build_job))
        except NoAnswerError as err:
            return (Check(field="build_job", verdict=Verdict.UNPROVEN, why=str(err)),)
        return (Check(field="build_job", verdict=Verdict.PROVEN), *found)

    calls = [*record.unreadable]
    for number, claim in record.claims:
        found = asked_about(claim)
        if not has_one_job:
            why = "the record has calls of more than one job"
            found += (Check(field="job", verdict=Verdict.UNPROVEN, why=why),)
        verdict = worst(one.verdict for one in found)
        calls.append(CallProof(line=number, verdict=verdict, claim=claim, checks=found))
    return JobProof(
        verdict=worst(call.verdict for call in calls),
        repo=repo,
        calls=tuple(sorted(calls, key=lambda call: call.line)),
        lines_without_a_claim=record.others,
    )


# --- the answer ---------------------------------------------------------------


def in_words(proof: JobProof) -> str:
    said = [f"{proof.verdict}: calls with a verdict to prove for {proof.repo}: {len(proof.calls)}"]
    for call in proof.calls:
        claim = call.claim
        about = f"{claim.operation} {claim.inputs.package}: {claim.outcome}" if claim else ""
        said.append(f"  line {call.line}: {call.verdict}  {about}".rstrip())
        said += [
            f"    {one.field}: {one.verdict}, {one.why}"
            for one in call.checks
            if one.verdict is not Verdict.PROVEN
        ]
    return "\n".join(said)


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python -m syn_recipe.jobs.proof", description=__doc__)
    parser.add_argument("record", type=Path, help="calls.jsonl of the job")
    parser.add_argument("--repo", required=True, metavar="OWNER/NAME", help="what it had to build")
    parser.add_argument(
        "--tool",
        metavar="CONTRACT_ID",
        help="the build tool, if the job also had tools that build nothing",
    )
    return parser


def main() -> None:
    args = _parser().parse_args()
    try:
        if not re.fullmatch(r"[A-Za-z0-9._-]+/[A-Za-z0-9._-]+", args.repo):
            msg = "--repo has to be OWNER/NAME"
            raise RecordError(msg)
        record = read_record(load_record(args.record), args.tool)
        history = History.from_env(os.environ, Path.home())
    except RecipeError as err:
        print(f"refused: {err}", file=sys.stderr)
        sys.exit(EXIT_REFUSED)
    proof = check(record, args.repo, history.job)

    def shown(text: str) -> str:
        # Nothing here repeats it. If the service did, this is the last door.
        return text.replace(history.credential, "[removed]") if history.credential else text

    print(shown(proof.model_dump_json(by_alias=True, indent=2)))
    print(shown(in_words(proof)), file=sys.stderr)
    sys.exit(_EXITS[proof.verdict])


if __name__ == "__main__":
    main()
