"""A decoy transcript must not make a lost session read as CAPTURED (#859).

The spool is agent-writable. An agent can delete its real transcript and leave
one valid decoy; the real, root-owned exporter then uploads the decoy and
honestly reports a clean sweep. Counters and `expect_sessions` cannot tell the
difference. Only the session id the host saw the harness announce can.

The documents are shaped like real result schema 2 output (see `_CLEAN_V2` in
test_capture_result.py): the `sessions` array is what the store confirmed.
"""

from __future__ import annotations

import json

import pytest
from pydantic import ValidationError

from syn_adapters.workspace_backends.agentic.capture_result import (
    CaptureExpectations,
    parse_capture_result,
)
from syn_adapters.workspace_backends.agentic.capture_status import CaptureState
from syn_adapters.workspace_backends.agentic.session_capture_service import (
    SessionCaptureService,
)
from syn_domain.contexts.orchestration.domain.aggregate_workspace.value_objects import (
    ExecutionResult,
)
from syn_shared.settings.session_store import SessionStoreSettings

_STORE = "http://store:8799"
_DEPLOYMENT = "syntropic137__dev"
_REAL = "11111111-2222-3333-4444-555555555555"
_DECOY = "99999999-8888-7777-6666-555555555555"


def _clean_sweep(sessions: list[str] | None, *, schema_version: int = 2) -> str:
    """A clean, honest sweep of ONE transcript: whichever one was in the spool."""
    document = {
        "schema_version": schema_version,
        "scs_version": "1.0",
        "captured_everything": True,
        "store_url": _STORE,
        "origin": {"environment": "container", "deployment": _DEPLOYMENT},
        "counters": {
            "discovered": 1,
            "skipped_unchanged": 0,
            "uploaded": 1,
            "accepted": 1,
            "duplicate": 0,
            "rejected": 0,
            "skipped_oversize": 0,
            "failed": 0,
            "unconfirmed": 0,
        },
    }
    extra = {} if sessions is None else {"sessions": sessions}
    return json.dumps({**document, **extra})


def _expect(expected: str | None) -> CaptureExpectations:
    return CaptureExpectations(
        store_url=_STORE,
        deployment=_DEPLOYMENT,
        expect_sessions=True,
        expected_agent_session_id=expected,
    )


@pytest.mark.unit
class TestTheVerdictIsBoundToTheExpectedSession:
    def test_a_decoy_in_place_of_the_real_session_is_not_captured(self) -> None:
        out = parse_capture_result(_clean_sweep([_DECOY]), 0, expectations=_expect(_REAL))

        assert out.state is not CaptureState.CAPTURED
        assert out.state is CaptureState.INCOMPLETE
        assert out.needs_backfill
        assert _REAL in (out.reason or "")
        # What the store DID confirm is still recorded, so an operator can see
        # what was swept in place of the expected session.
        assert out.agent_session_ids == (_DECOY,)

    def test_the_real_session_confirmed_is_captured(self) -> None:
        out = parse_capture_result(_clean_sweep([_REAL]), 0, expectations=_expect(_REAL))

        assert out.state is CaptureState.CAPTURED
        assert not out.needs_backfill

    def test_the_real_session_among_delegates_is_captured(self) -> None:
        out = parse_capture_result(
            _clean_sweep(["delegate-a", _REAL, "delegate-b"]), 0, expectations=_expect(_REAL)
        )

        assert out.state is CaptureState.CAPTURED

    def test_a_sweep_that_confirmed_nothing_is_not_captured(self) -> None:
        out = parse_capture_result(_clean_sweep([]), 0, expectations=_expect(_REAL))

        assert out.state is CaptureState.INCOMPLETE
        assert out.needs_backfill

    def test_a_schema_1_result_cannot_confirm_an_expected_session(self) -> None:
        # Schema 1 names no sessions. Reading that as a match would reopen the
        # decoy under version skew.
        out = parse_capture_result(
            _clean_sweep(None, schema_version=1), 0, expectations=_expect(_REAL)
        )

        assert out.state is CaptureState.UNKNOWN
        assert out.needs_backfill
        assert _REAL in (out.reason or "")

    def test_no_announced_id_fails_closed(self) -> None:
        # The race shape: a session was expected, but a cancel lost the id's
        # handoff, so only a clean decoy sweep is left to judge. With nothing
        # binding the sweep to the real session it must not read CAPTURED.
        out = parse_capture_result(_clean_sweep([_DECOY]), 0, expectations=_expect(None))

        assert out.state is not CaptureState.CAPTURED
        assert out.state is CaptureState.UNKNOWN
        assert out.needs_backfill
        assert "no announced session id" in (out.reason or "")

    def test_no_announced_id_fails_closed_on_schema_1_too(self) -> None:
        out = parse_capture_result(
            _clean_sweep(None, schema_version=1), 0, expectations=_expect(None)
        )

        assert out.state is CaptureState.UNKNOWN
        assert out.needs_backfill

    def test_nothing_expected_and_nothing_announced_is_still_captured(self) -> None:
        # The only path that skips binding: the caller expected no session.
        unbound = CaptureExpectations(
            store_url=_STORE,
            deployment=_DEPLOYMENT,
            expect_sessions=False,
            expected_agent_session_id=None,
        )

        out = parse_capture_result(_clean_sweep([_DECOY]), 0, expectations=unbound)

        assert out.state is CaptureState.CAPTURED


@pytest.mark.unit
class TestTheExpectationCannotContradictItself:
    def test_an_expected_id_with_no_sessions_expected_is_refused(self) -> None:
        with pytest.raises(ValidationError):
            CaptureExpectations(
                store_url=_STORE,
                deployment=None,
                expect_sessions=False,
                expected_agent_session_id=_REAL,
            )

    def test_a_blank_expected_id_is_refused(self) -> None:
        with pytest.raises(ValidationError):
            _expect("")


def _exec_returning(stdout: str):
    async def _exec(
        _command: list[str], *, timeout_seconds: int, environment: dict[str, str] | None = None
    ) -> ExecutionResult:
        return ExecutionResult(exit_code=0, success=True, duration_ms=1.0, stdout=stdout)

    return _exec


@pytest.mark.unit
class TestTheServiceCarriesTheExpectedId:
    @pytest.mark.asyncio
    async def test_the_assembled_service_refuses_the_decoy(self) -> None:
        service = SessionCaptureService(SessionStoreSettings(url=_STORE), "dev", None)

        out = await service.capture_and_record(
            _exec_returning(_clean_sweep([_DECOY])),
            session_id="s-1",
            execution_id="e-1",
            workspace_id="w-1",
            phase_id="p-1",
            expect_sessions=True,
            expected_agent_session_id=_REAL,
        )

        assert out.state is not CaptureState.CAPTURED
        assert out.needs_backfill
