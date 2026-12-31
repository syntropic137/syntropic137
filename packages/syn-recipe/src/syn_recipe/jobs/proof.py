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
import subprocess
import sys
import time
from collections import Counter
from dataclasses import dataclass
from enum import StrEnum
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING, Annotated, Literal

from pydantic import AwareDatetime, Field, StringConstraints, ValidationError

# The broker's rules for a report that can count. They must not differ from the ones here.
from syn_recipe.evals.broker import _REPORTED, _contradicts_itself
from syn_recipe.evals.trees import GitError, git
from syn_recipe.jobs.build_history import (
    JOB_ID,
    KNOWN_RESULT,
    BuildResult,
    History,
    Loose,
    NoAnswerError,
)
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
# For all requests together. What is not reached is unproven.
COMMAND_LIMIT_S = 300.0
_GIT_LIMIT_S = 20.0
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
_VERDICTS = (ExitClass.PASS, ExitClass.FAIL)
_WITHOUT_A_VERDICT = ("queued", "running", "failed", "cancelled")
_NOT_SAID = "the service does not say"
_CONTRACT = r"[a-z0-9-]+(?:\.[a-z0-9-]+)+@[0-9]+\.[0-9]+\.[0-9]+"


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
        *("package", "arguments", "outcome", "cost", "time"),
    }
)


class RecordError(RecipeError):
    """The record is not one that can be checked at all."""


class _Inputs(Strict):
    package: Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9_][A-Za-z0-9_-]{0,63}$")]


class Claim(Loose):
    """What a line has to say before it can be compared with anything."""

    job: Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9._-]{1,200}$")]
    contract: Annotated[str, StringConstraints(pattern=f"^{_CONTRACT}$", max_length=200)]
    # When the call had ended, and how long it took.
    at: AwareDatetime
    seconds: Annotated[float, Field(ge=0, le=7 * 86_400)]
    outcome: Literal["pass", "fail"]
    operation: Literal["test", "test-report", "build", "check", "clippy", "doc"]
    commit: Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{40}$")]
    build_job: Annotated[str, StringConstraints(pattern=JOB_ID)]
    # Another input would change the build in a way that nobody here can compare.
    inputs: _Inputs
    build_secs: float | None
    crates_compiled: int | None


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
    """Whom to ask. ``tree`` gives the tree of a commit, or None if nobody here has it."""

    repo: str
    job: Callable[[str], BuildJob]
    tree: Callable[[str], str | None]
    # The contract of the build tool, if the caller named it.
    tool: str | None = None


def _proven(field: str) -> Check:
    return Check(field=field, verdict=Verdict.PROVEN)


def _unproven(field: str, why: str) -> Check:
    return Check(field=field, verdict=Verdict.UNPROVEN, why=why)


def _contradicted(field: str, why: str) -> Check:
    return Check(field=field, verdict=Verdict.CONTRADICTED, why=why)


def judge(checks: tuple[Check, ...]) -> Verdict:
    """Proven only if everything that is needed was looked at, and everything agreed."""
    found = {check.verdict for check in checks}
    if Verdict.CONTRADICTED in found:
        return Verdict.CONTRADICTED
    is_complete = {check.field for check in checks} == NEEDED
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
    if line.get("outcome") not in [*_VERDICTS]:
        return False
    contract = as_text(line.get("contract"))
    # Only a line that plainly names another tool, and nothing of a build, is somebody else's.
    is_named = tool and re.fullmatch(_CONTRACT, contract) and contract.partition("@")[0] != tool
    is_about_a_build = any(line.get(key) is not None for key in ("build_job", "commit"))
    return not is_named or is_about_a_build


def _unreadable(number: int, fields: set[str]) -> CallProof:
    why = "missing in the record, or not in its form"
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
    )


def _commit(claim: Claim, job: BuildJob, result: BuildResult, evidence: Evidence) -> Check:
    """What was asked for, what a worker built, and whether that is what the call is about.

    The build tool may send files that nobody has pushed under a commit of its own. Then the
    commits differ and the trees do not.
    """
    ways = ("sha", "commit")
    said = {job.sha, *job.said("commit"), result.source.commit, *result.said(*ways)}
    if None in said:
        return _unproven("commit", _NOT_SAID)
    if len(said) > 1:
        return _contradicted("commit", "a worker built another commit than it was asked for")
    is_the_same = said == {claim.commit}
    wanted = evidence.tree(claim.commit)
    if wanted is None:
        why = "the service built another commit, and nobody here can say if it has the same files"
        return _proven("commit") if is_the_same else _unproven("commit", why)
    return _compare("commit", wanted, result.source.tree)


def _outcome(claim: Claim, job: BuildJob, result: BuildResult) -> Check:
    if job.state in _WITHOUT_A_VERDICT:
        return _contradicted("outcome", f"the service says the job is {job.state}")
    if job.state != "done" or job.outcome is None:
        return _unproven("outcome", _NOT_SAID)
    if job.outcome not in _REPORTED[ExitClass(claim.outcome)]:
        return _contradicted("outcome", f"the service says {_shown(job.outcome)}")
    if result.outcome != job.outcome or not _is_supported(job, result):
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
    checks = (
        _compare("cost", claim.build_secs, result.build_secs),
        _compare("cost", claim.crates_compiled, result.crates_compiled),
    )
    order = (Verdict.CONTRADICTED, Verdict.UNPROVEN, Verdict.PROVEN)
    return min(checks, key=lambda check: order.index(check.verdict))


def _time(claim: Claim, result: BuildResult) -> Check:
    if result.finished_unix is None or result.wall_secs is None:
        return _unproven("time", _NOT_SAID)
    ended = claim.at.timestamp()
    earliest, latest = ended - claim.seconds - CLOCK_SLACK_S, ended + CLOCK_SLACK_S
    if earliest <= result.finished_unix - result.wall_secs <= result.finished_unix <= latest:
        return _proven("time")
    return _contradicted("time", "the service ran the job outside the time of the call")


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
            return compare(claim, evidence, evidence.job(claim.build_job))
        except NoAnswerError as err:
            return (_unproven("build_job", str(err)),)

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


def _before(end: float, history: History, job_id: str) -> BuildJob:
    left = end - time.monotonic()
    if left <= 0:
        msg = f"not asked: all requests together may take {COMMAND_LIMIT_S:g} s"
        raise NoAnswerError(msg)
    return history.job(job_id, left)


def _tree_in(clone: Path | None, commit: str) -> str | None:
    if clone is None:
        return None
    try:
        wanted = f"{commit}^{{tree}}"
        # A clone that is not complete must not ask its server.
        offline = {"GIT_NO_LAZY_FETCH": "1"}
        return git("rev-parse", "--verify", wanted, cwd=clone, env=offline, limit_s=_GIT_LIMIT_S)
    except (GitError, OSError, subprocess.TimeoutExpired):
        return None


# --- the answer ---------------------------------------------------------------


def cleaned(proof: JobProof, clean: Callable[[str], str]) -> JobProof:
    """Every text that somebody else could have chosen. Verdicts, numbers and names stay."""

    def claim_of(claim: Claim) -> Claim:
        texts = {name: clean(getattr(claim, name)) for name in ("job", "contract", "commit")}
        texts["build_job"] = clean(claim.build_job)
        inputs = claim.inputs.model_copy(update={"package": clean(claim.inputs.package)})
        return claim.model_copy(update=texts | {"inputs": inputs})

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
    if args.tool is not None and not re.fullmatch(_CONTRACT, f"{args.tool}@1.0.0"):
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
    ask = partial(_before, time.monotonic() + COMMAND_LIMIT_S, history)
    evidence = Evidence(args.repo, ask, partial(_tree_in, args.clone), args.tool)
    # Nothing here repeats the credential. The service or the record could.
    proof = cleaned(check(record, evidence), history.without_credential)
    print(proof.model_dump_json(by_alias=True, indent=2))
    print(in_words(proof), file=sys.stderr)
    sys.exit(_EXITS[proof.verdict])


if __name__ == "__main__":
    main()
