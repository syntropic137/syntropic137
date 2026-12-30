"""Finish what must not be left half done, also if whoever waits for it is cancelled."""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Awaitable


async def see_through[T](work: Awaitable[T]) -> T:
    """Wait for ``work`` to its end. A cancellation meanwhile is raised then, and not before.

    ``asyncio.shield`` alone protects the work but lets the CALLER go on, which leaves the work
    to finish unowned: a loop that is torn down right after cancels it. ``work`` has to have
    limits of its own, because a cancellation is not one.
    """
    ending = asyncio.ensure_future(work)
    cancelled: asyncio.CancelledError | None = None
    while not ending.done():
        try:
            await asyncio.wait([ending])
        except asyncio.CancelledError as err:
            cancelled = err
    if cancelled is None or ending.cancelled():
        return ending.result()
    raise cancelled from ending.exception()
