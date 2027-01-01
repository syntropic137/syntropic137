"""What the lines of a job's record claim, before anybody asks the build service (``proof``).

Anybody may have written any line. So a verdict is left out only if nothing in the line is about a
build, or if whoever runs the proof wants no look at that contract, and then it is named.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from enum import StrEnum
from typing import TYPE_CHECKING, Annotated, Literal

from pydantic import (
    AwareDatetime,
    ConfigDict,
    Field,
    StringConstraints,
    ValidationError,
    field_validator,
)

from syn_recipe.jobs.build_history import COMMIT_ID, JOB_ID, ROUNDED, Loose, NotNegative
from syn_recipe.jobs.record_line import LEFT_OUT, MOST_LINE_BYTES
from syn_recipe.loader import RecipeError
from syn_recipe.manifest import ExitClass, Strict, is_contract_name
from syn_recipe.runtime.hook_dispatch import HookFailure, as_text, parse_object

if TYPE_CHECKING:
    from collections.abc import Collection

    from syn_recipe.runtime.hook_dispatch import JsonObject

# Each is a request to the service.
MOST_CLAIMS = 200

# What the service calls an operation of the contract.
KINDS = {
    "test": "test",
    "test-report": "test",
    "build": "build",
    "check": "check",
    "clippy": "clippy",
    "doc": "doc",
}
# What a build tool says about its cost and its place.
_COST_AND_PLACE = ("build_secs", "crates_compiled", "place")
# The broker leaves all of these empty for a tool that is not bound to a commit.
_OF_A_BUILD = ("commit", "build_job", *_COST_AND_PLACE)
# An operation of a contract. It is printed, so it may be no other text.
_OPERATION = re.compile(r"[a-z][a-z0-9-]{0,62}")
_VERDICTS = (ExitClass.PASS, ExitClass.FAIL)


class Verdict(StrEnum):
    PROVEN = "PROVEN"
    UNPROVEN = "UNPROVEN"
    CONTRADICTED = "CONTRADICTED"


class RecordError(RecipeError):
    """The record is not one that can be checked at all."""


class Inputs(Strict):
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
    inputs: Inputs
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


class NotLookedAt(Strict):
    """A verdict that was not checked, because the caller said so."""

    # Counted from 1.
    line: int
    # Its id, without the version.
    contract: str
    operation: str


@dataclass(frozen=True)
class Record:
    """The lines of a record that matter here, with their numbers."""

    claims: tuple[tuple[int, Claim], ...]
    # Any of them could have been a claim.
    unreadable: tuple[CallProof, ...]
    others: int
    not_looked_at: tuple[NotLookedAt, ...] = ()


def read_record(raw: bytes, tool: str | None = None, skipped: Collection[str] = ()) -> Record:
    """``tool``: the id of the build tool's contract. Without it every verdict has to be a build.
    ``skipped``: ids of contracts whose verdicts the caller does not want to be looked at."""
    claims: list[tuple[int, Claim]] = []
    unreadable: list[CallProof] = []
    not_looked_at: list[NotLookedAt] = []
    others = 0
    lines = _lines_in(raw)
    names = _names_of(tool, lines)
    for number, line in enumerate(lines, 1):
        if line and _is_skipped(line, names, skipped):
            contract, operation = _tool_of(line), as_text(line["operation"])
            word = NotLookedAt(line=number, contract=contract, operation=operation)
            not_looked_at.append(word)
            continue
        found = {"line"} if line is None else _claim_in(line, tool, names, skipped)
        if found is None:
            others += 1
        elif isinstance(found, Claim):
            claims.append((number, found))
        else:
            unreadable.append(_unreadable(number, found))
        if len(claims) + len(unreadable) > MOST_CLAIMS:
            msg = f"the record has more than {MOST_CLAIMS} calls to check"
            raise RecordError(msg)
    return Record(tuple(claims), tuple(unreadable), others, tuple(not_looked_at))


def _lines_in(raw: bytes) -> list[JsonObject | None]:
    return [_parsed(text) for text in raw.removesuffix(b"\n").split(b"\n")] if raw else []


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


def _claim_in(
    line: JsonObject, tool: str | None, names: set[str], skipped: Collection[str]
) -> Claim | set[str] | None:
    """What it claims, or the fields that are wrong, or None if it claims nothing of a build."""
    # It is no evidence for a build, whatever its outcome is, and may not pass unseen either.
    is_cut = LEFT_OUT in line
    has_a_verdict = is_cut or line.get("outcome") in [*_VERDICTS]
    if not has_a_verdict:
        return None
    # A contract that the caller named is skipped by that rule, or not at all.
    if tool and _tool_of(line) not in skipped and _is_of_another(line, tool, names):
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
    return contract != tool and name not in names and operation not in KINDS


def _is_skipped(line: JsonObject, names: set[str], skipped: Collection[str]) -> bool:
    """Whether the caller named its contract, and nothing in the line speaks against that.

    Its commit and its job do not: a tool that shows a commit has both."""
    if _tool_of(line) not in skipped or line.get("outcome") not in [*_VERDICTS]:
        return False
    name, operation = as_text(line.get("tool")), as_text(line.get("operation"))
    if not name or not _OPERATION.fullmatch(operation):
        return False
    has_more = LEFT_OUT in line or any(line.get(key) is not None for key in _COST_AND_PLACE)
    return not has_more and name not in names and operation not in KINDS


def _unreadable(number: int, fields: set[str]) -> CallProof:
    why = "missing in the record, or not in its form"
    if fields == {LEFT_OUT}:
        why = "the broker left out something of this call that did not fit in the record"
    checks = tuple(Check(field=name, verdict=Verdict.UNPROVEN, why=why) for name in sorted(fields))
    return CallProof(line=number, verdict=Verdict.UNPROVEN, claim=None, checks=checks)
