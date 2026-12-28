"""Serving ownership for a single durable deployment. Helpers never acquire it."""

from __future__ import annotations

import asyncio
from contextlib import ExitStack, asynccontextmanager, closing
from time import monotonic
from typing import Any, AsyncIterator

from .config import MetadataConfig
from .database import MetadataConnectionFactory, MetadataMigrator, packaged_migrations

# Separate from the short migration lock. The owning session is never pooled.
_SERVING_LOCK = 0x534348454D5356
_PROBE_SECONDS = 1
_MAX_AGE = 5


class AlreadyServing(RuntimeError):
    """A competing server owns this metadata database."""


class ServingOwner:
    def __init__(self, config: MetadataConfig | None = None):
        self.config = config
        self._deadline = 0.0

    @property
    def live(self) -> bool:
        return monotonic() < self._deadline

    @staticmethod
    def _probe(connection: Any) -> None:
        row = connection.execute(
            """SELECT EXISTS (
                SELECT FROM pg_locks
                WHERE pid = pg_backend_pid() AND locktype = 'advisory'
                  AND mode = 'ExclusiveLock' AND granted AND objsubid = 1
                  AND classid = %s AND objid = %s
            ) AS owned""",
            (_SERVING_LOCK >> 32, _SERVING_LOCK & 0xFFFFFFFF),
        ).fetchone()
        if not row["owned"]:
            raise RuntimeError("Metadata serving lock lost")

    def _renew(self, start: float) -> None:
        # Only the event loop extends authority, never a late native probe.
        if not self.live or monotonic() - start >= _MAX_AGE:
            raise RuntimeError("Serving ownership expired")
        self._deadline = start + _MAX_AGE

    async def _monitor(
        self, connection: Any, lifetime: asyncio.Task, stop: asyncio.Event
    ) -> None:
        try:
            while not stop.is_set():
                try:
                    await asyncio.wait_for(stop.wait(), _PROBE_SECONDS)
                except asyncio.TimeoutError:
                    start = monotonic()
                    await asyncio.wait_for(
                        asyncio.to_thread(self._probe, connection),
                        max(0.0, self._deadline - start),
                    )
                    self._renew(start)
        except Exception:
            self._deadline = 0
            lifetime.cancel()
            raise RuntimeError("Lost metadata serving ownership") from None

    @asynccontextmanager
    async def admit(self, packages: tuple[str, ...]) -> AsyncIterator[None]:
        if self.config is None:
            self._deadline = float("inf")
            try:
                yield
            finally:
                self._deadline = 0
            return

        # Open synchronously before accepting requests. No orphaned thread can
        # outlive a cancelled startup and migrate after ownership is released.
        config = self.config
        with ExitStack() as stack:
            owners = stack.enter_context(
                closing(
                    MetadataConnectionFactory(
                        config,
                        statement_timeout_ms=config.migration_statement_timeout_ms,
                        lock_timeout_ms=config.migration_lock_timeout_ms,
                        idle_transaction_timeout_ms=config.migration_statement_timeout_ms,
                        maximum_connections=1,
                        application_name="schemii-serving-owner",
                    )
                )
            )
            connection = stack.enter_context(closing(owners()))
            row = connection.execute(
                "SELECT pg_try_advisory_lock(%s) AS admitted", (_SERVING_LOCK,)
            ).fetchone()
            if not row["admitted"]:
                raise AlreadyServing(
                    "Another Schemii server owns this metadata database"
                )
            # Keep the same physical session across migration commits.
            MetadataMigrator(packaged_migrations(packages)).migrate(connection)
            connection.autocommit = True
            connection.execute("SET statement_timeout = 2000")
            self._probe(connection)
            self._deadline = monotonic() + _MAX_AGE
            stop = asyncio.Event()
            task = asyncio.current_task()
            assert task is not None
            monitor = asyncio.create_task(
                self._monitor(connection, task, stop), name="metadata-serving"
            )
            try:
                yield
            finally:
                stop.set()
                try:
                    await monitor
                finally:
                    self._deadline = 0
