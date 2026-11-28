"""Only a fully drained page can advance the durable capture cursor."""

import logging
from contextlib import asynccontextmanager
from unittest.mock import AsyncMock

import pytest

from syn_adapters.session_inventory.recovery_worker import (
    CaptureRecoveryWorker,
    CaptureVolumeMissingError,
    RecoveryReaders,
)
from syn_adapters.session_inventory.spool_drain import SpoolDrainProgress
from syn_domain.contexts.agent_sessions import (
    CaptureSpool,
    CaptureSpoolLease,
    CaptureSpoolLeaseLost,
    RunIdentity,
)

pytestmark = pytest.mark.unit


class Recovery:
    @asynccontextmanager
    async def open(self, lease, *, fence):
        yield RecoveryReaders(transcripts=AsyncMock(), children=AsyncMock())


async def test_failed_page_preserves_cursor_and_success_advances_frozen_watermark() -> None:
    lease = CaptureSpoolLease(
        spool=CaptureSpool(
            run=RunIdentity(source_instance_id="source", execution_id="run"),
            session_id="session",
            phase_id="phase",
        ),
        token=1,
        after=5,
        watermark=10,
    )
    spools = AsyncMock()
    spools.claim.return_value = lease
    drain = AsyncMock()
    drain.page.side_effect = OSError("archive unavailable")
    worker = CaptureRecoveryWorker(
        spools, {"docker": Recovery()}, drain, lease_seconds=120, retry_seconds=10
    )
    assert await worker.step()
    spools.advance.assert_awaited_once_with(lease, after=5, watermark=10, retry_seconds=10)
    # Once before the spool is reopened, once before the first page.
    assert spools.renew.await_count == 2
    spools.renew.assert_awaited_with(lease, lease_seconds=120)
    spools.advance.reset_mock()
    drain.page.side_effect = None
    drain.page.return_value = SpoolDrainProgress(watermark=10, next_after=None, captured=5)
    assert await worker.step()
    spools.advance.assert_awaited_once_with(
        lease, after=10, watermark=None, retry_seconds=10, staged_bytes=0
    )


async def test_no_work_does_not_open_or_drain_a_spool() -> None:
    spools, drain = AsyncMock(), AsyncMock()
    spools.claim.return_value = None
    assert not await CaptureRecoveryWorker(
        spools, {"docker": Recovery()}, drain, lease_seconds=120, retry_seconds=10
    ).step()
    drain.page.assert_not_awaited()


async def test_child_failure_keeps_child_cursor_without_blocking_transcript_progress() -> None:
    from syn_adapters.session_inventory.child_journal import ChildDrainProgress

    lease = CaptureSpoolLease(
        spool=CaptureSpool(
            run=RunIdentity(source_instance_id="source", execution_id="run"),
            session_id="session",
            phase_id="phase",
        ),
        token=1,
        after=10,
        child_after=2,
        child_watermark=5,
    )
    spools, drain, children = AsyncMock(), AsyncMock(), AsyncMock()
    spools.claim.return_value = lease
    drain.page.return_value = SpoolDrainProgress(watermark=20, next_after=None, captured=10)
    children.page.side_effect = OSError("journal unavailable")
    worker = CaptureRecoveryWorker(
        spools,
        {"docker": Recovery()},
        drain,
        children=children,
        lease_seconds=120,
        retry_seconds=10,
    )
    assert await worker.step()
    spools.advance_children.assert_not_awaited()
    spools.advance.assert_awaited_once_with(
        lease, after=20, watermark=None, retry_seconds=10, staged_bytes=0
    )
    children.page.side_effect = None
    children.page.return_value = ChildDrainProgress(watermark=5, next_after=4, persisted=2)
    spools.advance.reset_mock()
    assert await worker.step()
    assert children.page.await_args.kwargs["after"] == 2
    assert children.page.await_args.kwargs["watermark"] == 5
    spools.advance_children.assert_awaited_once_with(lease, after=4, watermark=5)
    spools.advance.assert_awaited_once_with(
        lease, after=20, watermark=None, retry_seconds=0, staged_bytes=0
    )


class ExclusiveRecovery:
    def __init__(self, exclusive: bool) -> None:
        self.exclusive = exclusive
        self.open_now = False

    @asynccontextmanager
    async def open(self, lease, *, fence):
        self.open_now = True
        try:
            yield RecoveryReaders(
                transcripts=AsyncMock(), children=AsyncMock(), exclusive=self.exclusive
            )
        finally:
            self.open_now = False


def _lease() -> CaptureSpoolLease:
    return CaptureSpoolLease(
        spool=CaptureSpool(
            run=RunIdentity(source_instance_id="source", execution_id="run"),
            session_id="session",
            phase_id="phase",
        ),
        token=3,
        after=0,
    )


@pytest.mark.parametrize("exclusive", [True, False])
async def test_complete_traversal_marks_drained_then_offers_release_after_helper_exits(
    exclusive: bool,
) -> None:
    lease = _lease()
    spools, drain, release = AsyncMock(), AsyncMock(), AsyncMock()
    spools.claim.return_value = lease
    drain.page.return_value = SpoolDrainProgress(
        watermark=4, next_after=None, captured=4, staged_bytes=900
    )
    recovery = ExclusiveRecovery(exclusive)

    async def after_drain(value, *, exclusive):
        # The helper container must be gone, or its mount would block removal.
        assert not recovery.open_now
        return exclusive

    release.after_drain.side_effect = after_drain
    worker = CaptureRecoveryWorker(
        spools,
        {"docker": recovery},
        drain,
        lease_seconds=120,
        retry_seconds=10,
        release={"docker": release},
    )
    assert await worker.step()
    spools.advance.assert_awaited_once_with(
        lease, after=4, watermark=None, retry_seconds=10, staged_bytes=900
    )
    spools.mark_drained.assert_awaited_once_with(lease)
    release.after_drain.assert_awaited_once_with(lease, exclusive=exclusive)


@pytest.mark.parametrize("case", ["more_pages", "child_failed", "child_more", "capture_failed"])
async def test_incomplete_traversal_never_marks_drained_or_releases(case: str) -> None:
    from syn_adapters.session_inventory.child_journal import ChildDrainProgress

    lease = _lease()
    spools, drain, children, release = AsyncMock(), AsyncMock(), AsyncMock(), AsyncMock()
    spools.claim.return_value = lease
    drain.page.return_value = SpoolDrainProgress(
        watermark=8, next_after=4 if case == "more_pages" else None, captured=4
    )
    if case == "capture_failed":
        drain.page.side_effect = OSError("archive unavailable")
    children.page.return_value = ChildDrainProgress(
        watermark=5, next_after=2 if case == "child_more" else None, persisted=2
    )
    if case == "child_failed":
        children.page.side_effect = OSError("journal unavailable")
    worker = CaptureRecoveryWorker(
        spools,
        {"docker": ExclusiveRecovery(True)},
        drain,
        children=children,
        lease_seconds=120,
        retry_seconds=10,
        release={"docker": release},
    )
    assert await worker.step()
    spools.mark_drained.assert_not_awaited()
    release.after_drain.assert_not_awaited()


@pytest.mark.parametrize("carried", ["watermark", "child_watermark"])
async def test_traversal_frozen_by_an_earlier_claim_never_releases(carried: str) -> None:
    """Codex review of #2078: page one read while a writer ran and froze the
    watermark; this claim's stop was confirmed, but bytes written between the
    two lie beyond that watermark and were never archived. Finishing the old
    traversal marks it drained but must not release: the next, fresh
    traversal, frozen under exclusivity, does."""
    lease = _lease().model_copy(update={carried: 4})
    spools, drain, release = AsyncMock(), AsyncMock(), AsyncMock()
    spools.claim.return_value = lease
    drain.page.return_value = SpoolDrainProgress(
        watermark=4, next_after=None, captured=4, staged_bytes=900
    )
    worker = CaptureRecoveryWorker(
        spools,
        {"docker": ExclusiveRecovery(True)},
        drain,
        lease_seconds=120,
        retry_seconds=10,
        release={"docker": release},
    )
    assert await worker.step()
    spools.mark_drained.assert_awaited_once_with(lease)
    release.after_drain.assert_awaited_once_with(lease, exclusive=False)


def _opening_fails(error: Exception) -> object:
    class Failing:
        @asynccontextmanager
        async def open(self, lease, *, fence):
            raise error
            yield

    return Failing()


async def test_missing_volume_is_marked_unrecoverable_once_without_a_traceback(
    caplog: pytest.LogCaptureFixture,
) -> None:
    lease = _lease()
    spools, drain = AsyncMock(), AsyncMock()
    spools.claim.return_value = lease
    error = CaptureVolumeMissingError("Registered capture volume no longer exists")
    worker = CaptureRecoveryWorker(
        spools, {"docker": _opening_fails(error)}, drain, lease_seconds=120, retry_seconds=10
    )
    with caplog.at_level(logging.WARNING):
        assert await worker.step()
    spools.mark_unrecoverable.assert_awaited_once_with(
        lease, reason="Registered capture volume no longer exists"
    )
    spools.advance.assert_not_awaited()
    [record] = [r for r in caplog.records if r.name.endswith("recovery_worker")]
    assert record.levelno == logging.WARNING
    assert record.exc_info is None
    assert "session" in record.getMessage()
    assert "no longer exists" in record.getMessage()


@pytest.mark.parametrize(
    "error",
    [FileNotFoundError("Registered capture volume is not available"), RuntimeError("daemon")],
)
async def test_any_other_open_failure_stays_retryable(
    error: Exception, caplog: pytest.LogCaptureFixture
) -> None:
    lease = _lease()
    spools, drain = AsyncMock(), AsyncMock()
    spools.claim.return_value = lease
    worker = CaptureRecoveryWorker(
        spools, {"docker": _opening_fails(error)}, drain, lease_seconds=120, retry_seconds=10
    )
    with caplog.at_level(logging.WARNING):
        assert await worker.step()
    spools.mark_unrecoverable.assert_not_awaited()
    spools.advance.assert_awaited_once_with(lease, after=0, watermark=None, retry_seconds=10)
    assert any(r.exc_info is not None for r in caplog.records)


async def test_lease_lost_while_marking_unrecoverable_is_suppressed() -> None:
    lease = _lease()
    spools, drain = AsyncMock(), AsyncMock()
    spools.claim.return_value = lease
    spools.mark_unrecoverable.side_effect = CaptureSpoolLeaseLost("taken")
    error = CaptureVolumeMissingError("Registered capture volume no longer exists")
    worker = CaptureRecoveryWorker(
        spools, {"docker": _opening_fails(error)}, drain, lease_seconds=120, retry_seconds=10
    )
    assert await worker.step()
    spools.mark_unrecoverable.assert_awaited_once()
    spools.advance.assert_not_awaited()
