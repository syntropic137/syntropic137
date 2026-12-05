"""Ready means verified: a head is cleared only by a word recorded ON it (#2057).

The hazard measured on the owner VPS: a draft left BLOCKED, or never reviewed,
was merged anyway, and a certification on an older head was taken as cover for
commits pushed after it. Each test below is one of those paths.
"""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from syn_domain.contexts.orchestration.domain.aggregate_execution.ready_clearance import (
    HeadVerdict,
    ReadyClearanceReason,
    ReadyOverride,
    clear_for_ready,
)
from syn_domain.contexts.orchestration.domain.aggregate_execution.value_objects import (
    ReviewVerdict,
)

pytestmark = pytest.mark.unit

HEAD = "b" * 40
OLDER = "a" * 40


def _verdict(verdict: ReviewVerdict, sha: str = HEAD, run: str = "exec-1") -> HeadVerdict:
    return HeadVerdict(head_sha=sha, verdict=verdict, execution_id=run)


def _override(sha: str = HEAD) -> ReadyOverride:
    return ReadyOverride(head_sha=sha, reason="owner read the diff", evidence="exec-9")


def test_a_blocked_verdict_on_the_head_refuses_ready() -> None:
    clearance = clear_for_ready(HEAD, [_verdict(ReviewVerdict.BLOCKED)])

    assert not clearance.cleared
    assert clearance.reason is ReadyClearanceReason.BLOCKED


def test_a_later_certified_reverify_on_the_same_head_clears_it() -> None:
    records = [
        _verdict(ReviewVerdict.BLOCKED, run="implement"),
        _verdict(ReviewVerdict.CERTIFIED, run="reverify"),
    ]

    clearance = clear_for_ready(HEAD, records)

    assert clearance.cleared
    assert clearance.reason is ReadyClearanceReason.CERTIFIED
    assert clearance.decided_by == "reverify"


def test_no_verdict_on_the_head_refuses_ready() -> None:
    clearance = clear_for_ready(HEAD, [])

    assert not clearance.cleared
    assert clearance.reason is ReadyClearanceReason.NO_VERDICT


def test_a_certification_of_an_older_head_does_not_cover_the_current_one() -> None:
    clearance = clear_for_ready(HEAD, [_verdict(ReviewVerdict.CERTIFIED, sha=OLDER)])

    assert not clearance.cleared
    assert clearance.reason is ReadyClearanceReason.NO_VERDICT


def test_a_blocked_verdict_after_a_certification_on_the_same_head_refuses() -> None:
    records = [_verdict(ReviewVerdict.CERTIFIED), _verdict(ReviewVerdict.BLOCKED)]

    assert clear_for_ready(HEAD, records).reason is ReadyClearanceReason.BLOCKED


def test_a_recorded_override_on_the_head_clears_a_blocked_head() -> None:
    clearance = clear_for_ready(HEAD, [_verdict(ReviewVerdict.BLOCKED), _override()])

    assert clearance.cleared
    assert clearance.reason is ReadyClearanceReason.OVERRIDDEN


def test_an_override_of_an_older_head_does_not_clear_the_current_one() -> None:
    clearance = clear_for_ready(HEAD, [_verdict(ReviewVerdict.BLOCKED), _override(OLDER)])

    assert clearance.reason is ReadyClearanceReason.BLOCKED


def test_a_blocked_verdict_after_an_override_refuses_again() -> None:
    records = [_override(), _verdict(ReviewVerdict.BLOCKED, run="reverify")]

    assert clear_for_ready(HEAD, records).reason is ReadyClearanceReason.BLOCKED


def test_a_newer_block_spelled_in_uppercase_still_refuses_the_same_head() -> None:
    mixed = "Ab" * 20
    records = [
        _verdict(ReviewVerdict.CERTIFIED, sha=mixed.lower()),
        _verdict(ReviewVerdict.BLOCKED, sha=mixed.upper()),
    ]

    assert clear_for_ready(mixed, records).reason is ReadyClearanceReason.BLOCKED


@pytest.mark.parametrize("sha", ["", "   ", HEAD[:7], HEAD[:39], "g" * 40, HEAD + "b"])
def test_a_sha_that_is_not_a_full_commit_id_is_refused(sha: str) -> None:
    with pytest.raises(ValidationError):
        _verdict(ReviewVerdict.CERTIFIED, sha=sha)
    with pytest.raises(ValidationError):
        _override(sha)
    with pytest.raises(ValidationError):
        clear_for_ready(sha, [])


def test_an_override_must_say_why() -> None:
    with pytest.raises(ValueError, match="needs a reason"):
        ReadyOverride(head_sha=HEAD, reason="  ", evidence="exec-9")
