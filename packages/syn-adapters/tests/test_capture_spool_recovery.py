"""Durable spool cursors fence expired workers and survive replay/restart."""

from __future__ import annotations

from typing import TYPE_CHECKING
from uuid import uuid4

import pytest

from syn_adapters.session_inventory.evidence_reader import PostgresSessionEvidence
from syn_adapters.session_inventory.postgres_spools import PostgresCaptureSpools
from syn_domain.contexts.agent_sessions import (
    CaptureSpool,
    CaptureSpoolLease,
    CaptureSpoolLeaseLost,
    RunIdentity,
)

if TYPE_CHECKING:
    import asyncpg

pytestmark = pytest.mark.integration


async def test_replay_preserves_cursor_and_expired_worker_cannot_advance(
    db_pool: asyncpg.Pool,
) -> None:
    await PostgresSessionEvidence(db_pool).ensure_ready()
    source_id = str(uuid4())
    spools = PostgresCaptureSpools(db_pool, source_id)
    spool = CaptureSpool(
        run=RunIdentity(source_instance_id=source_id, execution_id="run"),
        session_id="session",
        phase_id="phase",
    )
    await spools.project(spool)
    other_installation = PostgresCaptureSpools(db_pool, str(uuid4()))
    assert await other_installation.claim(lease_seconds=60, backends=("docker",)) is None
    with pytest.raises(ValueError, match="installation"):
        await other_installation.project(spool)
    lease = await spools.claim(lease_seconds=60, backends=("docker",))
    assert lease is not None
    assert lease.spool == spool
    assert await spools.claim(lease_seconds=60, backends=("docker",)) is None
    await spools.advance(lease, after=5, watermark=10, retry_seconds=0)
    await spools.project(spool)
    restarted = PostgresCaptureSpools(db_pool, source_id)
    next_lease = await restarted.claim(lease_seconds=60, backends=("docker",))
    assert next_lease is not None
    assert next_lease.after == 5 and next_lease.watermark == 10
    with pytest.raises(CaptureSpoolLeaseLost):
        await spools.advance(lease, after=10, watermark=None, retry_seconds=0)
    with pytest.raises(ValueError, match="incomplete"):
        await restarted.advance(next_lease, after=7, watermark=None, retry_seconds=0)
    async with db_pool.acquire() as conn:
        await conn.execute(
            "UPDATE session_capture_spools SET leased_until=now()-interval '1 second' WHERE source_instance_id=$1",
            spool.run.source_instance_id,
        )
    replacement = await restarted.claim(lease_seconds=60, backends=("docker",))
    assert replacement is not None and replacement.token > next_lease.token
    with pytest.raises(CaptureSpoolLeaseLost):
        await spools.advance(next_lease, after=10, watermark=None, retry_seconds=0)
    await restarted.advance(replacement, after=10, watermark=None, retry_seconds=0)
    await restarted.project(spool)
    await restarted.mark_drained(replacement)
    # Fully traversed and live: not re-swept until settlement or the live interval (#2107).
    assert await restarted.claim(lease_seconds=60, backends=("docker",)) is None
    await restarted.settle("session")
    final = await restarted.claim(lease_seconds=60, backends=("docker",))
    assert final is not None and final.after == 10 and final.watermark is None
    with pytest.raises(ValueError, match="rebound"):
        await restarted.project(spool.model_copy(update={"phase_id": "other"}))


async def test_child_cursor_is_independent_restart_safe_and_fenced(db_pool: asyncpg.Pool) -> None:
    await PostgresSessionEvidence(db_pool).ensure_ready()
    source = str(uuid4())
    spools = PostgresCaptureSpools(db_pool, source)
    spool = CaptureSpool(
        run=RunIdentity(source_instance_id=source, execution_id="run"),
        session_id="session",
        phase_id="phase",
    )
    await spools.project(spool)
    lease = await spools.claim(lease_seconds=60, backends=("docker",))
    assert lease is not None
    assert lease.child_after == 0 and lease.child_watermark is None
    await spools.advance_children(lease, after=2, watermark=5)
    # Advancing child work neither releases the lease nor changes envelope progress.
    assert await spools.claim(lease_seconds=60, backends=("docker",)) is None
    with pytest.raises(CaptureSpoolLeaseLost):
        await spools.advance_children(lease, after=1, watermark=5)
    await spools.advance(lease, after=40, watermark=50, retry_seconds=0)
    restarted = PostgresCaptureSpools(db_pool, source)
    current = await restarted.claim(lease_seconds=60, backends=("docker",))
    assert current is not None
    assert (current.after, current.watermark) == (40, 50)
    assert (current.child_after, current.child_watermark) == (2, 5)
    with pytest.raises(ValueError, match="incomplete"):
        await restarted.advance_children(current, after=3, watermark=None)
    with pytest.raises(ValueError, match="watermark"):
        await restarted.advance_children(current, after=3, watermark=6)
    with pytest.raises(CaptureSpoolLeaseLost):
        await spools.advance_children(lease, after=5, watermark=None)
    await restarted.advance_children(current, after=5, watermark=None)
    await restarted.advance(current, after=50, watermark=None, retry_seconds=0)
    await restarted.mark_drained(current)
    assert await restarted.claim(lease_seconds=60, backends=("docker",)) is None
    await restarted.settle("session")
    final = await restarted.claim(lease_seconds=60, backends=("docker",))
    assert final is not None
    assert (final.after, final.child_after, final.child_watermark) == (50, 5, None)


async def test_live_spool_is_reswept_only_on_settlement_or_live_interval(
    db_pool: asyncpg.Pool,
) -> None:
    """#2107: each re-sweep of a live transcript archives a full new revision.

    Only a complete traversal (``mark_drained``) starts the live cooldown; a
    failed, partial or abandoned one stays due at its retry or lease expiry."""
    await PostgresSessionEvidence(db_pool).ensure_ready()
    source = str(uuid4())
    spools = PostgresCaptureSpools(db_pool, source, live_resweep_seconds=600)
    with pytest.raises(ValueError, match="positive"):
        PostgresCaptureSpools(db_pool, source, live_resweep_seconds=0)
    run = RunIdentity(source_instance_id=source, execution_id="run")
    sessions = ("aged", "settled", "failed", "partial", "child_failed", "abandoned")
    for session in sessions:
        await spools.project(CaptureSpool(run=run, session_id=session, phase_id="phase"))

    leases: dict[str, CaptureSpoolLease] = {}
    while (lease := await spools.claim(lease_seconds=60, backends=("docker",))) is not None:
        leases[lease.spool.session_id] = lease
    assert set(leases) == set(sessions)  # never traversed: all due at once
    for session in ("aged", "settled"):
        await spools.advance(leases[session], after=1, watermark=None, retry_seconds=0)
        await spools.mark_drained(leases[session])
    # The worker's failure path: cursors kept, retried after retry_seconds.
    await spools.advance(leases["failed"], after=0, watermark=None, retry_seconds=0)
    await spools.advance(leases["partial"], after=1, watermark=9, retry_seconds=0)
    # Transcript complete, child journal failed: never marked drained.
    await spools.advance(leases["child_failed"], after=1, watermark=None, retry_seconds=0)
    # "abandoned": the process died holding the lease; it expires below.
    assert {lease.spool.session_id for lease in await _claim_all(spools)} == {
        "failed",
        "partial",
        "child_failed",
    }
    async with db_pool.acquire() as conn:
        await conn.execute(
            """UPDATE session_capture_spools SET leased_until=now()-interval '1 second'
            WHERE source_instance_id=$1""",
            source,
        )
    assert {lease.spool.session_id for lease in await _claim_all(spools)} == {
        "failed",
        "partial",
        "child_failed",
        "abandoned",
    }
    async with db_pool.acquire() as conn:
        await conn.execute(
            """UPDATE session_capture_spools SET leased_until=now()-interval '1 second'
            WHERE source_instance_id=$1""",
            source,
        )
        await conn.execute(
            """UPDATE session_capture_spools SET drained_at=drained_at-interval '601 seconds'
            WHERE source_instance_id=$1 AND session_id='aged'""",
            source,
        )
    await spools.settle("settled")
    assert {lease.spool.session_id for lease in await _claim_all(spools)} == set(sessions)


async def _claim_all(spools: PostgresCaptureSpools) -> list[CaptureSpoolLease]:
    leases: list[CaptureSpoolLease] = []
    while (lease := await spools.claim(lease_seconds=60, backends=("docker",))) is not None:
        leases.append(lease)
    return leases


async def test_claim_takes_only_reachable_backends_and_only_settled_sandboxes(
    db_pool: asyncpg.Pool,
) -> None:
    """#1916: the store, not the worker, keeps a spool from a worker that cannot reach it.

    A Docker-only worker never leases a sandbox row, a legacy row with no
    ``backend`` key is Docker, and a sandbox row is leased only once settled:
    recovering one stops its agent, which a live executor may still resume."""
    await PostgresSessionEvidence(db_pool).ensure_ready()
    source = str(uuid4())
    spools = PostgresCaptureSpools(db_pool, source)
    run = RunIdentity(source_instance_id=source, execution_id="run")
    for session in ("sandbox", "running-sandbox"):
        await spools.project(
            CaptureSpool(
                run=run,
                session_id=session,
                phase_id="phase",
                profile="sandbox-spool/1",
                backend="e2b",
                executor_id="executor",
                sandbox_id=f"sbx-{session}",
            )
        )
    await spools.project(CaptureSpool(run=run, session_id="legacy", phase_id="phase"))
    async with db_pool.acquire() as conn:
        # A row written before remote backends existed carries no backend key.
        await conn.execute(
            """UPDATE session_capture_spools SET payload=payload-'backend'
            WHERE source_instance_id=$1 AND session_id='legacy'""",
            source,
        )
    await spools.settle("sandbox")

    assert await spools.claim(lease_seconds=60, backends=()) is None
    docker = await spools.claim(lease_seconds=60, backends=("docker",))
    assert docker is not None and docker.spool.session_id == "legacy"
    assert docker.spool.backend == "docker"
    assert await spools.claim(lease_seconds=60, backends=("docker",)) is None

    remote = await spools.claim(lease_seconds=60, backends=("e2b",))
    assert remote is not None and remote.spool.session_id == "sandbox" and remote.settled
    # The unsettled sandbox stays with its executor.
    assert await spools.claim(lease_seconds=60, backends=("docker", "e2b")) is None


async def test_unrecoverable_spool_is_never_claimed_again_and_keeps_its_reason(
    db_pool: asyncpg.Pool,
) -> None:
    """#2396: a recovery that cannot succeed is recorded once, under the lease,
    and every later claim passes it over, even once settled; its neighbour is
    still claimed, and the row is not drained or released."""
    await PostgresSessionEvidence(db_pool).ensure_ready()
    source = str(uuid4())
    spools = PostgresCaptureSpools(db_pool, source)
    run = RunIdentity(source_instance_id=source, execution_id="run")
    for session in ("gone", "healthy"):
        await spools.project(CaptureSpool(run=run, session_id=session, phase_id="phase"))
    async with db_pool.acquire() as conn:
        # Claim order is retry_at, and a new spool's is '-infinity': moving the
        # neighbour later (still due) makes the doomed spool the one leased first.
        await conn.execute(
            """UPDATE session_capture_spools SET retry_at=now()-interval '1 hour'
            WHERE source_instance_id=$1 AND session_id='healthy'""",
            source,
        )
    lease = await spools.claim(lease_seconds=60, backends=("docker",))
    assert lease is not None and lease.spool.session_id == "gone"

    await spools.mark_unrecoverable(lease, reason="Registered capture volume is not available")

    # The lease is given up: it cannot mark or advance the row again.
    with pytest.raises(CaptureSpoolLeaseLost):
        await spools.mark_unrecoverable(lease, reason="overwritten")
    with pytest.raises(CaptureSpoolLeaseLost):
        await spools.advance(lease, after=0, watermark=None, retry_seconds=0)
    await spools.settle_run(run)
    other = await spools.claim(lease_seconds=60, backends=("docker",))
    assert other is not None and other.spool.session_id == "healthy"
    await spools.advance(other, after=0, watermark=None, retry_seconds=0)
    await spools.mark_drained(other)
    async with db_pool.acquire() as conn:
        # Due, unleased and settled: only the unrecoverable mark keeps it unclaimed.
        await conn.execute(
            """UPDATE session_capture_spools SET leased_until='-infinity',retry_at='-infinity'
            WHERE source_instance_id=$1""",
            source,
        )
    claimed = await spools.claim(lease_seconds=60, backends=("docker",))
    assert claimed is not None and claimed.spool.session_id == "healthy"
    assert await spools.claim(lease_seconds=60, backends=("docker",)) is None
    async with db_pool.acquire() as conn:
        row = await conn.fetchrow(
            """SELECT unrecoverable_at IS NOT NULL AS marked,unrecoverable_reason,
            drained_at,release_reason FROM session_capture_spools
            WHERE source_instance_id=$1 AND session_id='gone'""",
            source,
        )
    assert row is not None and row["marked"]
    assert row["unrecoverable_reason"] == "Registered capture volume is not available"
    assert row["drained_at"] is None and row["release_reason"] is None


async def test_unrecoverable_mark_is_fenced_on_the_current_lease(db_pool: asyncpg.Pool) -> None:
    await PostgresSessionEvidence(db_pool).ensure_ready()
    source = str(uuid4())
    spools = PostgresCaptureSpools(db_pool, source)
    await spools.project(
        CaptureSpool(
            run=RunIdentity(source_instance_id=source, execution_id="run"),
            session_id="session",
            phase_id="phase",
        )
    )
    stale = await spools.claim(lease_seconds=60, backends=("docker",))
    assert stale is not None
    async with db_pool.acquire() as conn:
        await conn.execute(
            "UPDATE session_capture_spools SET leased_until=now()-interval '1 second' WHERE source_instance_id=$1",
            source,
        )
    with pytest.raises(CaptureSpoolLeaseLost):
        await spools.mark_unrecoverable(stale, reason="expired lease")
    current = await spools.claim(lease_seconds=60, backends=("docker",))
    assert current is not None and current.token > stale.token
    with pytest.raises(CaptureSpoolLeaseLost):
        await spools.mark_unrecoverable(stale, reason="superseded lease")
    with pytest.raises(ValueError, match="why"):
        await spools.mark_unrecoverable(current, reason=" ")
    async with db_pool.acquire() as conn:
        assert (
            await conn.fetchval(
                "SELECT unrecoverable_at FROM session_capture_spools WHERE source_instance_id=$1",
                source,
            )
            is None
        )
    # The current holder is unaffected by the stale attempts.
    await spools.advance(current, after=0, watermark=None, retry_seconds=0)
