"""Session-capture status: what was captured, and what still needs a backfill.

Capture writes its verdict to the observability lane (Lane 2), where until now
nothing could read it back. An operator could see a WARNING at startup and a
log line per phase, but could not ask the one question that matters after the
fact: WHICH sessions did not reach the store.

That question is also what a backfill pass needs answered. This endpoint is
the work-list: every entry carries the spool partition the transcripts were
written to, plus the deployment they were meant to be tagged with, because the
observed values are missing in exactly the failures worth retrying.

Read-only. Nothing here re-sends anything - deciding to retry is a separate
concern from being able to see what needs retrying. Retrying a spool whose
container is gone is session inventory's job: for a Docker-backed workspace
it mounts a per-session spool volume and recovers it after teardown
(session_inventory/recovery_worker.py). E2B workspaces have no such volume.

THE BIAS IS TOWARDS REPORTING WORK. A backfill that re-sends an already-stored
session is a no-op, because the store dedups on content hash. A backfill that
is skipped is a permanently lost transcript. Those costs are not symmetric, so
anything unreadable here reads as UNKNOWN and counts as needing backfill.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Annotated, Literal

from fastapi import APIRouter, HTTPException, Query
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from syn_adapters.workspace_backends.agentic.capability_verdict import (
    CAPABILITY_STATUS_OBSERVATION,
)
from syn_adapters.workspace_backends.agentic.capture_observation import (
    SESSION_CAPTURE_OBSERVATION,
    SUPPORTED_OBSERVATION_SCHEMA_VERSIONS,
    read_agent_session_ids,
)
from syn_adapters.workspace_backends.agentic.capture_result import (
    LOSS_COUNTERS,
)
from syn_adapters.workspace_backends.agentic.capture_status import CaptureState
from syn_api._wiring import get_event_store
from syn_api.types import CapabilityStatusEntry, CaptureStatusEntry, CaptureStatusResponse

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence
    from datetime import datetime

    from syn_adapters.events.store import AgentEventStore

router = APIRouter(prefix="/capture", tags=["capture"])

#: Bounded so a caller cannot ask for the whole event store by accident.
MAX_LIMIT = 500

#: WHY THE DIAGNOSIS TEXT IS NOT IN THIS RESPONSE.
#:
#: The exporter builds its reason by interpolating the store URL - capture_result
#: quotes both the reported and the configured one - and that URL is
#: operator-supplied, so it can carry the write token. An earlier version tried
#: to redact URLs out of the text with a regex. That is boundary-guessing on
#: untrusted free text, and it lost: `//secret@host` was missed entirely,
#: `https://user: secret@host` had its prefix redacted and the credential left
#: behind, and the pattern ate trailing punctuation off the sentences it did
#: match. Each fix would have been another guess.
#:
#: So the field is withheld rather than sanitised. A work-list needs to say
#: WHICH sessions are missing and where to find them; the prose belongs in the
#: logs and the stored observation, where an operator already looks and no new
#: distribution surface is created. If it comes back it should be a structured
#: reason_code with controlled details, not free text.
_REASON_WITHHELD = None

#: Only these close the case. Everything else - including a state this build
#: does not recognise - is work.
_SETTLED = frozenset({CaptureState.CAPTURED, CaptureState.DISABLED})


def _text(value: object) -> str | None:
    """A string, or None for anything else.

    The stored payload is a JSON blob written by another process, so a field
    can hold whatever that process put there. Narrowing here keeps a non-string
    from reaching a typed response field, where it would raise inside the
    serializer or arrive at a client as something it cannot parse.
    """
    return value if isinstance(value, str) else None


def _parsed_time(value: object) -> datetime | None:
    """The query adapter hands back an ISO string, not a datetime."""
    from datetime import datetime as _dt

    text = _text(value)
    if text is None:
        return None
    try:
        return _dt.fromisoformat(text)
    except ValueError:
        return None


def _counted_loss(payload: Mapping[str, object]) -> bool:
    """True when the counters say sessions were seen but not stored."""
    counters = payload.get("counters")
    if not isinstance(counters, dict):
        return False
    return any(isinstance(counters.get(name), int) and counters[name] > 0 for name in LOSS_COUNTERS)


def _state_of(payload: Mapping[str, object]) -> CaptureState:
    """The recorded verdict, or UNKNOWN if it cannot be trusted.

    Three ways to end up UNKNOWN, all deliberate:

    * the RECORDED PAYLOAD schema is a version this build does not understand,
      so its fields may not mean what they are named. This is the observation
      schema, not the exporter's result schema: the two version independently
      and must not be validated against each other's constant;
    * the state is missing;
    * the state is a value this build does not recognise, which is the same
      situation as a version skew but without the version to warn us.

    Guessing in any of these cases risks recording "safely stored" about a
    transcript nobody has.
    """
    version = payload.get("schema_version")
    # `type(...) is int` for the same reason the exporter-result gate does it:
    # Python equality makes True == 1 and 1.0 == 1, and bool subclasses int, so
    # a stored payload declaring `"schema_version": true` would clear a plain
    # membership test and be read as schema 1. This blob is written by another
    # process, as the module docstring says, so the reader cannot assume the
    # writer's type discipline held.
    #
    # Duplicated rather than shared with capture_result deliberately. The two
    # gates guard SEPARATE contracts that must be able to move independently,
    # and importing across them is exactly how the previous coupling bug
    # happened. One repeated predicate is cheaper than that coupling.
    if type(version) is not int or version not in SUPPORTED_OBSERVATION_SCHEMA_VERSIONS:
        return CaptureState.UNKNOWN

    raw = _text(payload.get("state"))
    if raw is None:
        return CaptureState.UNKNOWN

    try:
        return CaptureState(raw)
    except ValueError:
        return CaptureState.UNKNOWN


class _RecordedCapability(BaseModel):
    """The capability verdict as recorded (#1516), parsed rather than probed.

    The payload was written by another process, so it is validated here once.
    A row that breaks it - a wrong type, a verdict the contract does not
    define - reads as no verdict at all, never as a guess at one.
    """

    model_config = ConfigDict(frozen=True, extra="ignore", strict=True)

    capability_status: Literal["ready", "degraded", "failed"] | None = None
    failed_checks: list[str] = Field(default_factory=list)
    doctor_exit: int | None = None


_DISPLAY: Mapping[CaptureState, str] = {
    CaptureState.CAPTURED: "Captured",
    CaptureState.DISABLED: "Capture disabled",
    CaptureState.INCOMPLETE: "Capture incomplete",
    CaptureState.FAILED: "Capture failed",
    CaptureState.DEGRADED: "Capture degraded",
    CaptureState.UNKNOWN: "Capture status unknown",
}


def capture_status_display(state: CaptureState, failed_checks: Sequence[str]) -> str:
    """The verdict as an operator reads it, naming the cause of a degraded start."""
    label = _DISPLAY[state]
    if state is CaptureState.DEGRADED and failed_checks:
        return f"{label}: {', '.join(failed_checks)} failed"
    return label


def _to_entry(event: Mapping[str, object]) -> CaptureStatusEntry | None:
    """Project one stored observation row into the response shape.

    The row is an ENVELOPE: identity and time at the top level, the capture
    payload nested under ``data``. An earlier version read every field from the
    top level, which is the shape the WRITER flattens before insert - not the
    shape the reader returns. Every healthy row projected as UNKNOWN needing
    backfill, and the tests did not catch it because they asserted against the
    invented shape rather than the query adapter's contract.

    Returns None only when there is no session id: such a row cannot be acted
    on, and the caller counts it rather than discarding it silently.
    """
    session_id = _text(event.get("session_id"))
    if not session_id:
        return None

    raw_payload = event.get("data")
    payload: Mapping[str, object] = raw_payload if isinstance(raw_payload, dict) else {}
    state = _state_of(payload)
    if state is CaptureState.CAPTURED and _counted_loss(payload):
        # A stored row claiming success while counting losses contradicts
        # itself. The current producer cannot emit that - capture_result
        # refuses it - but this read path must not TRUST that, because a
        # semantically impossible row is exactly the one whose success claim
        # is worth least.
        state = CaptureState.UNKNOWN

    try:
        capability = _RecordedCapability.model_validate(payload)
    except ValidationError:
        capability = _RecordedCapability()
    return CaptureStatusEntry(
        session_id=session_id,
        execution_id=_text(event.get("execution_id")),
        phase_id=_text(event.get("phase_id")),
        workspace_id=_text(payload.get("workspace_id")),
        recorded_at=_parsed_time(event.get("time")),
        state=state.value,
        # DERIVED from the state, never read from the stored flag. A flag that
        # disagreed with its own state - through version skew or a partial
        # write - would otherwise be trusted to close a case it cannot close.
        needs_backfill=state not in _SETTLED,
        partition=_text(payload.get("partition")),
        expected_deployment=_text(payload.get("expected_deployment")),
        origin_deployment=_text(payload.get("origin_deployment")),
        agent_session_ids=read_agent_session_ids(payload),
        capability_status=capability.capability_status,
        failed_checks=capability.failed_checks,
        doctor_exit=capability.doctor_exit,
        capture_status_display=capture_status_display(state, capability.failed_checks),
    )


async def _execution_entries(
    store: AgentEventStore, execution_id: str, limit: int
) -> list[CaptureStatusEntry | None]:
    """One execution's verdicts, projected by the same `_to_entry`.

    `query_by_execution` FLATTENS the payload into the row and names the time
    `timestamp`, unlike `query_recent_by_types`. Re-nesting it here keeps one
    projection for both reads, rather than a second that drifts from the first.
    """
    rows = await store.query_by_execution(
        execution_id, event_type=SESSION_CAPTURE_OBSERVATION, limit=limit
    )
    return [
        _to_entry(
            {
                "session_id": row.get("session_id"),
                "execution_id": row.get("execution_id"),
                "phase_id": row.get("phase_id"),
                "time": row.get("timestamp"),
                "data": row,
            }
        )
        for row in rows
    ]


class _RecordedStartVerdict(BaseModel):
    """A `capability_status` row as recorded at agent launch (#1516).

    Parsed, not probed, for `_RecordedCapability`'s reason. A row that breaks
    it is skipped: an unreadable verdict is unknown, never a guess at one.
    """

    model_config = ConfigDict(frozen=True, extra="ignore", strict=True)

    capability: str
    status: Literal["ready", "degraded", "failed"]
    failed_checks: list[str] = Field(default_factory=list)
    doctor_exit: int = 0


def capability_status_display(
    status: Literal["ready", "degraded", "failed"], failed_checks: Sequence[str]
) -> str:
    """A start-up verdict as an operator reads it, naming the failed checks."""
    label = {
        "ready": "Capture ready",
        "degraded": "Capture degraded",
        "failed": "Capture failed at start",
    }[status]
    if status != "ready" and failed_checks:
        return f"{label}: {', '.join(failed_checks)} failed"
    return label


async def _execution_capabilities(
    store: AgentEventStore, execution_id: str, limit: int
) -> list[CapabilityStatusEntry]:
    """One execution's start-up verdicts, from the flattened rows."""
    rows = await store.query_by_execution(
        execution_id, event_type=CAPABILITY_STATUS_OBSERVATION, limit=limit
    )
    entries: list[CapabilityStatusEntry] = []
    for row in rows:
        try:
            verdict = _RecordedStartVerdict.model_validate(row)
        except ValidationError:
            continue
        entries.append(
            CapabilityStatusEntry(
                execution_id=_text(row.get("execution_id")),
                phase_id=_text(row.get("phase_id")),
                workspace_id=_text(row.get("workspace_id")),
                capability=verdict.capability,
                status=verdict.status,
                failed_checks=verdict.failed_checks,
                doctor_exit=verdict.doctor_exit,
                capability_status_display=capability_status_display(
                    verdict.status, verdict.failed_checks
                ),
            )
        )
    return entries


@router.get("/status", response_model=CaptureStatusResponse)
async def get_capture_status(
    limit: int = Query(default=50, ge=1, le=MAX_LIMIT),
    needs_backfill: bool = Query(
        default=False,
        description="Return only sessions whose transcripts did not reach the store.",
    ),
    execution_id: Annotated[
        str | None,
        Query(description="Return only verdicts recorded for this execution."),
    ] = None,
) -> CaptureStatusResponse:
    """Recorded session-capture verdicts, newest first."""
    store = get_event_store()
    try:
        capabilities = (
            await _execution_capabilities(store, execution_id, limit) if execution_id else []
        )
        scanned = (
            await _execution_entries(store, execution_id, limit)
            if execution_id
            else [
                _to_entry(event)
                for event in await store.query_recent_by_types(
                    [SESSION_CAPTURE_OBSERVATION], limit=limit
                )
            ]
        )
    except Exception as exc:
        raise HTTPException(status_code=503, detail=f"capture status unavailable: {exc}") from exc

    entries = [entry for entry in scanned if entry is not None]
    # Counted over the scanned window, not over what is returned: an operator
    # filtering to the backlog still wants to know how big it is.
    backlog = sum(1 for entry in entries if entry.needs_backfill)
    # NOT dropped quietly. A verdict with no session id is still evidence that
    # something happened, and a response that omitted it entirely could read as
    # "all clear" while a failure sat unattributable in the store.
    unattributable = len(scanned) - len(entries)

    if needs_backfill:
        entries = [entry for entry in entries if entry.needs_backfill]

    return CaptureStatusResponse(
        total=len(entries),
        needs_backfill_count=backlog,
        unattributable_count=unattributable,
        scanned=len(scanned),
        # The database applies the limit BEFORE this filter, so a full window
        # means older failures may exist beyond it. Without this a caller could
        # read an empty backlog off a page that simply did not reach them,
        # which is a wrong answer rather than a missing feature.
        truncated=len(scanned) >= limit,
        entries=entries,
        capabilities=capabilities,
    )
