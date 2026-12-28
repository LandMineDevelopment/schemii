"""Trusted private ingress discovery for admitted application members."""

from __future__ import annotations

import asyncio
import os
import socket
from collections.abc import AsyncIterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, asynccontextmanager
from ipaddress import IPv4Address, IPv4Network
from time import monotonic
from uuid import UUID

from fastapi import FastAPI
from pydantic import BaseModel, ConfigDict, Field

from schemii.common.api.placements import OwnerRequests
from schemii.common.metadata.member_lease import MemberLease
from schemii.common.metadata.membership import MembershipLost
from schemii.common.metadata.routing import Routes
from schemii.common.tasks import join
from schemii.product_placement import serving

_NETWORKS = tuple(
    IPv4Network(cidr) for cidr in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16")
)
_LOOKUP_SECONDS = 1.5


def _ipv4(name: str) -> frozenset[str]:
    records = socket.getaddrinfo(name, None, socket.AF_INET, socket.SOCK_STREAM)
    return frozenset(str(row[4][0]) for row in records)


_LABEL = r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?"
_NAME = rf"^{_LABEL}(?:\.{_LABEL})*$"


class Discovery(BaseModel):
    """Names from the trusted operator, never request headers or a peer list."""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)
    owner: str = Field(max_length=253, pattern=_NAME)
    ingress: str = Field(max_length=253, pattern=_NAME)

    def matches(self, route_id: UUID) -> bool:
        return (
            self.owner != self.ingress
            and self.owner.partition(".")[0].endswith(route_id.hex)
            and not self.ingress.rpartition(".")[-1].isdigit()
        )


class IngressDirectory:
    """Only exact, live listener addresses on a dedicated private network."""

    def __init__(self, discovery: Discovery):
        self._route = discovery.owner + "."
        self._ingress = discovery.ingress + "."
        self._pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="ingress-dns")
        self._pending: asyncio.Future[frozenset[str]] | None = None
        self._deadline = 0.0
        self._closed = False

    def _lookup(self) -> frozenset[str]:
        try:
            owner = _ipv4(self._route)
            local = _ipv4(socket.gethostname())
            peers = _ipv4(self._ingress)
            # Broad subnet checks alone are never authorization. Reject a
            # missing, conflicting or public answer, including our own alias.
            if len(owner) != 1 or not owner <= local or peers & local:
                return frozenset()
            if all(
                any(IPv4Address(ip) in net for net in _NETWORKS) for ip in peers | owner
            ):
                return peers
        except (OSError, ValueError):
            pass
        return frozenset()

    async def __call__(self) -> frozenset[str]:
        if self._closed:
            raise MembershipLost("Ingress retired")
        # One native lookup at a time, independent of application worker pools.
        # Concurrent callers share only work in progress, never a past result.
        if self._pending is None or self._pending.done():
            self._deadline = monotonic() + _LOOKUP_SECONDS
            self._pending = asyncio.get_running_loop().run_in_executor(
                self._pool, self._lookup
            )
        limit = self._deadline
        try:
            peers = await asyncio.wait_for(
                asyncio.shield(self._pending), limit - monotonic()
            )
        except asyncio.TimeoutError:
            raise MembershipLost("Ingress discovery timed out") from None
        if self._closed or not peers or monotonic() >= limit:
            raise MembershipLost("Ingress discovery unavailable")
        return peers

    async def close(self) -> None:
        self._closed = True
        await join(asyncio.create_task(asyncio.to_thread(self._pool.shutdown)))


@asynccontextmanager
async def serve(
    application: FastAPI,
    member: MemberLease,
    *,
    discovery: Discovery | None,
    concurrency: int,
) -> AsyncIterator[OwnerRequests]:
    """Install after local activation and resource custody, before readiness."""
    services = application.state.services
    permits = services.connections.permits
    auth = application.state.auth
    if (
        not services.metadata.durable
        or not auth.enabled
        or auth.store.factory is None
        or not member.accepting
        or "api" not in member.identity.roles
        or member.ref is None
        or not permits
        or permits.role != "api"
        or permits.owner is not member
        or permits.ref != member.ref
        or type(concurrency) is not int
        or concurrency < 1
    ):
        raise RuntimeError("Expected one admitted API owner and its control allocation")
    if discovery is None:
        if os.getenv("SCHEMII_PRIVATE_REHEARSAL") != "1":
            raise RuntimeError("Private DNS defaults require the isolated launcher")
        discovery = Discovery(
            owner=f"schemii-route-{member.ref.route_id.hex}", ingress="schemii-ingress"
        )
    if not discovery.matches(member.ref.route_id):
        raise RuntimeError("Route does not belong to this member")
    directory = IngressDirectory(discovery)
    routes = Routes(member.membership, member)
    contexts = ExitStack()

    def start() -> OwnerRequests:
        with routes.transaction() as cursor:
            member.guard(cursor, role="api")
        # Native publication can probe large mounted files. Keep the membership
        # heartbeat live and join the entire admission before advertising ready.
        return contexts.enter_context(
            serving(application, routes, directory, concurrency=concurrency)
        )

    try:
        await directory()
        ingress = await join(asyncio.create_task(asyncio.to_thread(start)))
        await directory()
        if not member.accepting:
            raise MembershipLost("Owner changed during admission")
        yield ingress
    finally:
        try:
            await join(asyncio.create_task(asyncio.to_thread(contexts.close)))
        finally:
            await directory.close()
