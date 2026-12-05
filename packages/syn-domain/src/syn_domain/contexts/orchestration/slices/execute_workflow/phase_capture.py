"""Ask a workspace whether its transcripts reached the store, before teardown.

Lives beside the processor rather than inside it for two reasons. The processor
is already over its size budget, and this is a genuinely separable step: it
reads no processor state, decides nothing about the execution, and its only
tie to the phase is the identity it stamps on the observation.

The ORDERING is not separable, and stays at the call site: the probe must run
while the container is up. See `test_capture_before_teardown.py`, which asserts
the exec happens before `__aexit__`.
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from syn_adapters.workspace_backends.agentic.capability_verdict import (
        CapabilityVerdict,
    )
    from syn_adapters.workspace_backends.agentic.capture_result import (
        AuthoritativeCapture,
    )
    from syn_adapters.workspace_backends.agentic.session_capture_service import (
        SessionCapturePort,
    )
    from syn_adapters.workspace_backends.service.managed_workspace import (
        ManagedWorkspace,
    )

__all__ = ["capture_phase_session", "record_phase_capability"]

logger = logging.getLogger(__name__)


async def capture_phase_session(
    capture: SessionCapturePort | None,
    workspace: ManagedWorkspace | None,
    *,
    session_id: str,
    phase_id: str,
    leader_native_session_id: str | None,
) -> AuthoritativeCapture | None:
    """Record whether this phase's session was captured.

    Fail-open by construction: capture is telemetry, and a phase that did an
    hour of successful agent work must not be failed by a transcript that did
    not land. The service absorbs its own errors; this guards only the two
    cases where there is nothing to ask.
    """
    if capture is None or workspace is None:
        return None

    # An observation keyed to "" is attributed to no session and cannot be
    # acted on: it neither identifies a transcript to backfill nor tells an
    # operator which run lost one. Refusing to write it, loudly, is better
    # than a row that looks like data. Reaching here without a session id
    # means a phase was torn down before _handle_run_agent recorded one, so
    # the agent had not started and there is nothing to have captured.
    if not session_id:
        logger.warning(
            "Skipping session capture for phase %s: no session id was recorded "
            "for it, so any observation would be attributed to no session.",
            phase_id,
        )
        return None

    # The service absorbs its own operational failures, so this catches what
    # it cannot: a programming error in the capture path, or an adapter that
    # raises before the service's own guard runs. Either would otherwise
    # propagate into teardown and fail a phase whose agent work succeeded,
    # which is the one outcome capture must never cause.
    #
    # Exception, not BaseException: cancellation MUST keep propagating, or a
    # shutdown hangs waiting on a probe.
    try:
        # The verdict is RETURNED as well as recorded, because it names the
        # session ids the store confirmed - which is the input the delegate
        # import subtracts the leader from. Returning None on any failure keeps
        # capture fail-open: no import is strictly better than an import that
        # mistakes a partial sweep for a complete one.
        return await _record(
            capture,
            workspace,
            session_id=session_id,
            phase_id=phase_id,
            leader_native_session_id=leader_native_session_id,
        )
    except Exception:
        logger.exception("Session capture failed for phase %s; continuing with teardown", phase_id)
        return None


async def _record(
    capture: SessionCapturePort,
    workspace: ManagedWorkspace,
    *,
    session_id: str,
    phase_id: str,
    leader_native_session_id: str | None,
) -> AuthoritativeCapture:
    return await capture.capture_and_record(
        workspace.execute,
        session_id=session_id,
        execution_id=workspace.execution_id,
        workspace_id=workspace.workspace_id,
        phase_id=phase_id,
        # The agent ran, so a workspace that captures should have produced a
        # transcript. This is what turns an honest empty sweep into a reported
        # gap rather than a silent success.
        expect_sessions=True,
        # The id the harness announced on its own stdout, which the agent
        # cannot rewrite. Without it a decoy transcript left in the spool reads
        # as this phase's session (#859). None when nothing was announced.
        expected_agent_session_id=leader_native_session_id,
    )


async def record_phase_capability(
    capture: SessionCapturePort | None,
    workspace: ManagedWorkspace | None,
    *,
    session_id: str,
    phase_id: str,
) -> CapabilityVerdict | None:
    """Record how this phase's session store came up, as its agent launches (#1516).

    At launch rather than at teardown: the verdict is a fact about the start,
    so a degraded workspace should read as degraded while its agent runs, and
    a phase that dies before teardown must not take the explanation with it.
    Fail-open for the reason `capture_phase_session` is.
    """
    if capture is None or workspace is None or not session_id:
        return None
    try:
        return await capture.record_capability(
            workspace.execute,
            session_id=session_id,
            execution_id=workspace.execution_id,
            workspace_id=workspace.workspace_id,
            phase_id=phase_id,
        )
    except Exception:
        logger.exception("Capability status read failed for phase %s; continuing", phase_id)
        return None
