"""A phase that is cancelled during its last capture still gives its workspace back (ADR-082).

The runtime forgets the workspace before it captures the sessions in there. A cancellation in that
capture used to end the method, and then nobody was left who could close the workspace, or the
tools of a recipe that are served to it.
"""

from __future__ import annotations

import asyncio
import contextlib
from typing import TYPE_CHECKING, cast

import pytest

from syn_domain.contexts.orchestration.slices.execute_workflow import (
    phase_delegate_import,
    phase_runtime,
)
from syn_domain.contexts.orchestration.slices.execute_workflow.phase_runtime import PhaseRuntime

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Awaitable

    from syn_adapters.workspace_backends.service.managed_workspace import ManagedWorkspace

pytestmark = pytest.mark.unit


def _finalize(runtime: PhaseRuntime) -> Awaitable[None]:
    return runtime.finalize(
        "p-1",
        input_tokens=0,
        output_tokens=0,
        cache_creation_tokens=0,
        cache_read_tokens=0,
        total_tokens=0,
        duration_seconds=0,
    )


def _abandon(runtime: PhaseRuntime) -> Awaitable[None]:
    return runtime.abandon_phase("e-1", "p-1", reason="it failed")


def _abandon_all(runtime: PhaseRuntime) -> Awaitable[None]:
    return runtime.abandon_all("shutdown")


@pytest.mark.parametrize("end", [_finalize, _abandon, _abandon_all])
async def test_a_cancelled_capture_closes_the_workspace(
    monkeypatch: pytest.MonkeyPatch, end: object
) -> None:
    capturing, closed = asyncio.Event(), []

    async def never_done(*_args: object, **_kwargs: object) -> None:
        capturing.set()
        await asyncio.Event().wait()

    @contextlib.asynccontextmanager
    async def opened() -> AsyncIterator[None]:
        try:
            yield
        finally:
            closed.append("p-1")

    for module in (phase_runtime, phase_delegate_import):
        monkeypatch.setattr(module, "capture_and_import_phase", never_done)
    runtime = PhaseRuntime(capture_port=None, session_store=None, writer=None, ledger=None)
    workspace = opened()
    await workspace.__aenter__()
    runtime._workspace_cms["p-1"] = workspace
    runtime._workspaces["p-1"] = cast("ManagedWorkspace", object())

    task = asyncio.ensure_future(end(runtime))  # type: ignore[operator]
    await capturing.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert closed == ["p-1"]


async def test_a_shutdown_that_is_cancelled_closes_the_workspaces_of_all_phases(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    capturing, closed = asyncio.Event(), []

    async def once_never_done(*_args: object, phase_id: str, **_kwargs: object) -> None:
        if phase_id == "p-1":
            capturing.set()
            await asyncio.Event().wait()

    @contextlib.asynccontextmanager
    async def opened(phase_id: str) -> AsyncIterator[None]:
        try:
            yield
        finally:
            closed.append(phase_id)

    monkeypatch.setattr(phase_delegate_import, "capture_and_import_phase", once_never_done)
    runtime = PhaseRuntime(capture_port=None, session_store=None, writer=None, ledger=None)
    for phase_id in ("p-1", "p-2"):
        runtime._workspace_cms[phase_id] = opened(phase_id)
        await runtime._workspace_cms[phase_id].__aenter__()

    task = asyncio.ensure_future(runtime.abandon_all("shutdown"))
    await capturing.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert closed == ["p-1", "p-2"]


@pytest.mark.parametrize("end", [_finalize, _abandon, _abandon_all])
async def test_a_cancelled_close_is_seen_through(
    monkeypatch: pytest.MonkeyPatch, end: object
) -> None:
    """The container goes after the credentials, so half an exit leaves it running."""
    revoking, revoked, steps = asyncio.Event(), asyncio.Event(), []

    async def captured(*_args: object, **_kwargs: object) -> None:
        return None

    @contextlib.asynccontextmanager
    async def opened() -> AsyncIterator[None]:
        try:
            yield
        finally:
            revoking.set()
            await revoked.wait()
            steps.append("container removed")

    for module in (phase_runtime, phase_delegate_import):
        monkeypatch.setattr(module, "capture_and_import_phase", captured)
    runtime = PhaseRuntime(capture_port=None, session_store=None, writer=None, ledger=None)
    workspace = opened()
    await workspace.__aenter__()
    runtime._workspace_cms["p-1"] = workspace
    runtime._workspaces["p-1"] = cast("ManagedWorkspace", object())

    task = asyncio.ensure_future(end(runtime))  # type: ignore[operator]
    await revoking.wait()
    for _ in range(2):  # a shutdown cancels more than once
        task.cancel()
        await asyncio.sleep(0)
    assert not task.done()
    revoked.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert steps == ["container removed"]
