from __future__ import annotations

import asyncio

import pytest

from syn_domain.contexts.orchestration._shared.through_cancellation import see_through

pytestmark = pytest.mark.unit


async def test_the_result_and_the_error_of_the_work_come_through() -> None:
    async def fails() -> None:
        raise ValueError("no")

    assert await see_through(asyncio.sleep(0, "done")) == "done"
    with pytest.raises(ValueError, match="no"):
        await see_through(fails())


async def test_a_cancellation_waits_for_the_end_and_names_the_error_of_the_work() -> None:
    started, goes_on = asyncio.Event(), asyncio.Event()

    async def fails_later() -> None:
        started.set()
        await goes_on.wait()
        raise ValueError("no")

    waiting = asyncio.ensure_future(see_through(fails_later()))
    await started.wait()
    waiting.cancel()
    await asyncio.sleep(0)
    assert not waiting.done()
    goes_on.set()
    with pytest.raises(asyncio.CancelledError) as caught:
        await waiting
    assert isinstance(caught.value.__cause__, ValueError)
