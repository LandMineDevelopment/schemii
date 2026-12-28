"""Wait for native work and cleanup before releasing ownership."""

import asyncio
from typing import TypeVar

import anyio

_T = TypeVar("_T")


async def join(task: asyncio.Task[_T]) -> _T:
    """A cancelled await never proves a native operation has stopped."""
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        with anyio.CancelScope(shield=True):
            while not task.done():
                try:
                    await asyncio.shield(task)
                except asyncio.CancelledError:
                    continue
            task.result()  # Surface failures, including failed cleanup.
        raise
