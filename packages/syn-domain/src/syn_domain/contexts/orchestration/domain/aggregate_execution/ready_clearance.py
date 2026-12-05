"""Ready means verified: whether a PR head may be marked ready or merged (#2057).

`finalize_pr` marks a draft ready only on a `certified` Review Verdict, but
nothing stopped a draft left `blocked`, or never reviewed, from being merged
anyway, and a certification of an older head was taken as cover for commits
pushed after it. This is the rule that closes both, as a pure function of
recorded facts so the merge-time gate (a commit status, an orchestrator
helper) has one answer to read instead of free text in PR comments.

THE RULE. Only words recorded on THE HEAD count: a Head Verdict or a Ready
Override whose `head_sha` is the PR's current head. Of those, the latest
recorded one decides. `certified` clears, a Ready Override clears, `blocked`
refuses, and nothing on the head refuses. A later word replaces an earlier
one in both directions: a certified reverify clears a blocked head, and a
`blocked` verdict after an override refuses again, because it is newer
information about the same commit.

Records are read in recorded (event-store) order, never sorted by a
timestamp: the order is the fact, a clock is not.

Carrying a certification forward across commits that only merge the base or
touch `.mutations/` is a later slice of #2057, not part of this rule.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum
from typing import TYPE_CHECKING, Annotated

from pydantic import BaseModel, ConfigDict, StringConstraints, TypeAdapter, field_validator

from syn_domain.contexts.orchestration.domain.aggregate_execution.value_objects import (
    ReviewVerdict,
)

if TYPE_CHECKING:
    from collections.abc import Sequence


#: A full 40-hex commit id, lowercased so one commit has one spelling. Blank,
#: abbreviated or non-hex SHAs are refused: a SHA that matches loosely could
#: let one commit's verdict clear another, or hide a newer `blocked`. Same id
#: as `evidence_contract.HeadSha`, but accepts either case and stores lowercase
#: (pydantic checks the pattern before `to_lower`, so the pattern allows both).
FullHeadSha = Annotated[str, StringConstraints(to_lower=True, pattern=r"^[0-9a-fA-F]{40}$")]
_FULL_HEAD_SHA: TypeAdapter[str] = TypeAdapter(FullHeadSha)


class HeadVerdict(BaseModel):
    """A Review Verdict as given on one commit, by the Execution that gave it."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    head_sha: FullHeadSha
    verdict: ReviewVerdict
    execution_id: str


class ReadyOverride(BaseModel):
    """A recorded decision to clear one head without a `certified` verdict on it."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    head_sha: FullHeadSha
    reason: str
    #: What the override rests on: a run id, a review URL. Never empty.
    evidence: str

    @field_validator("reason", "evidence")
    @classmethod
    def _not_blank(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("a Ready Override needs a reason and evidence, not a blank")
        return value


class ReadyClearanceReason(StrEnum):
    """Why a head is or is not cleared."""

    CERTIFIED = "certified"
    OVERRIDDEN = "overridden"
    BLOCKED = "blocked"
    NO_VERDICT = "no_verdict"


@dataclass(frozen=True)
class ReadyClearance:
    """The answer for one head: cleared or not, why, and whose word decided it."""

    head_sha: str
    reason: ReadyClearanceReason
    #: The deciding Execution, or the override's evidence. None with no verdict.
    decided_by: str | None = None

    @property
    def cleared(self) -> bool:
        """Whether the head may be marked ready and merged."""
        return self.reason in (ReadyClearanceReason.CERTIFIED, ReadyClearanceReason.OVERRIDDEN)


def clear_for_ready(
    head_sha: str, records: Sequence[HeadVerdict | ReadyOverride]
) -> ReadyClearance:
    """Whether `head_sha` is cleared, from every record in recorded order.

    Raises `ValidationError` when `head_sha` is not a full commit id.
    """
    head_sha = _FULL_HEAD_SHA.validate_python(head_sha)
    on_head = [record for record in records if record.head_sha == head_sha]
    if not on_head:
        return ReadyClearance(head_sha=head_sha, reason=ReadyClearanceReason.NO_VERDICT)
    latest = on_head[-1]
    if isinstance(latest, ReadyOverride):
        return ReadyClearance(head_sha, ReadyClearanceReason.OVERRIDDEN, latest.evidence)
    reason = (
        ReadyClearanceReason.CERTIFIED
        if latest.verdict is ReviewVerdict.CERTIFIED
        else ReadyClearanceReason.BLOCKED
    )
    return ReadyClearance(head_sha, reason, latest.execution_id)
