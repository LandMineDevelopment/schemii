"""One app incarnation, one heartbeat for all its verified roles."""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from random import uniform
from typing import Any, AsyncIterator, Callable

from schemii.common.tasks import join

from .membership import (
    LEASE_SECONDS,
    MemberIdentity,
    MemberRef,
    Membership,
    MembershipLost,
)


class MemberLease:
    """Internal lifecycle for a trusted app. A failed lease cannot be reused."""

    def __init__(self, membership: Membership, identity: MemberIdentity):
        self.membership = membership
        self.identity = identity
        self.ref: MemberRef | None = None
        self.lost = asyncio.Event()
        self.on_withdraw: Callable[[], None] | None = None
        self._stop = asyncio.Event()
        self._lock = asyncio.Lock()
        self._state = "new"
        self._lifetime: asyncio.Task | None = None
        self._alarm: asyncio.TimerHandle | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._deadline = 0.0

    @property
    def live(self) -> bool:
        return (
            self._loop is not None
            and self._loop.time() < self._deadline
            and not self.lost.is_set()
            and self._state in ("joining", "ready", "draining")
        )

    @property
    def accepting(self) -> bool:
        return self.live and self._state == "ready" and not self._stop.is_set()

    def guard(
        self, cursor: Any, *, role: str | None = None, existing: bool = False
    ) -> None:
        if not self.live or self.ref is None or not (self.accepting or existing):
            raise MembershipLost("Application is unavailable")
        self.membership.guard(cursor, self.ref, role=role, existing=existing)
        if not self.live or not (self.accepting or existing):
            raise MembershipLost("Local authority changed during admission")

    def _lose(self) -> None:
        if self.lost.is_set():
            return
        self.lost.set()
        self._stop.set()
        if self._lifetime is not None and self._lifetime is not asyncio.current_task():
            self._lifetime.cancel()

    def _arm(self, started: float) -> None:
        # A late native heartbeat never restores a missed local deadline. The
        # independent timer also fires while the database driver is blocked.
        assert self._loop is not None
        if self._alarm is not None:
            self._alarm.cancel()
        if self._loop.time() >= started + LEASE_SECONDS or self.lost.is_set():
            self._lose()
            raise MembershipLost("Membership acknowledgement expired")
        self._deadline = started + LEASE_SECONDS
        self._alarm = self._loop.call_at(self._deadline, self._lose)

    async def _change(
        self, action: Callable[[MemberRef], str | None], state: str | None = None
    ) -> None:
        async with self._lock:
            if not self.live or self.ref is None:
                self._lose()
                raise MembershipLost("Member no longer admitted")
            started = asyncio.get_running_loop().time()
            try:
                observed = await join(
                    asyncio.create_task(asyncio.to_thread(action, self.ref))
                )
                if not self.live:
                    raise MembershipLost("Lost membership during transition")
                self._arm(started)
                if observed == "draining" and self._state == "ready":
                    self._state = "draining"
                    if self.on_withdraw:
                        self.on_withdraw()
                    await join(
                        asyncio.create_task(
                            asyncio.to_thread(
                                self.membership.acknowledge_drain, self.ref
                            )
                        )
                    )
                elif state:
                    self._state = state
            except BaseException:
                self._lose()
                raise

    async def activate(self) -> None:
        """Call only after verifying the offered roles and their required resources."""
        await self._change(self.membership.activate, "ready")

    async def drain(self) -> None:
        """Withdraw from new placement while retaining leases for existing work."""
        self._state = "draining"
        await self._change(self.membership.drain, "draining")

    async def _heartbeat(self) -> None:
        while not self._stop.is_set():
            try:
                await asyncio.wait_for(
                    self._stop.wait(), uniform(0.2, 0.30) * LEASE_SECONDS
                )
            except asyncio.TimeoutError:
                await self._change(self.membership.renew)

    async def _close(self, monitor: asyncio.Task) -> None:
        try:
            await monitor
            if not self.lost.is_set():
                if self._state == "ready":
                    await self.drain()
                await self._change(self.membership.retire, "retired")
        finally:
            if self._alarm is not None:
                self._alarm.cancel()

    @asynccontextmanager
    async def admit(self) -> AsyncIterator[MemberLease]:
        if self._state != "new":
            raise MembershipLost("Create a fresh process incarnation")
        self._state = "joining"
        self._loop = asyncio.get_running_loop()
        started = self._loop.time()
        self.ref = await join(
            asyncio.create_task(asyncio.to_thread(self.membership.join, self.identity))
        )
        self._arm(started)
        self._lifetime = asyncio.current_task()
        monitor = asyncio.create_task(self._heartbeat(), name="member-heartbeat")
        try:
            yield self
        finally:
            self._lifetime = None
            self._stop.set()
            await join(asyncio.create_task(self._close(monitor)))
