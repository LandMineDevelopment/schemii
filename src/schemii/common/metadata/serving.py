"""Serving ownership for a single durable deployment. Helpers never acquire it."""

from __future__ import annotations

import asyncio
from contextlib import ExitStack, asynccontextmanager, closing, contextmanager
from threading import local
from time import monotonic
from typing import Any, AsyncIterator, Callable, Iterator

from .config import MetadataConfig
from .database import MetadataConnectionFactory, MetadataMigrator, packaged_migrations
from .membership import SERVING_LOCK, ClusterContract

# Separate from the short migration lock. The owning session is never pooled.
_PROBE_SECONDS = 1
_MAX_AGE = 5


class AlreadyServing(RuntimeError):
    """A competing server owns this metadata database."""


class ApplicationConnections(MetadataConnectionFactory):
    """Pin synchronous startup recovery to the session holding the lock."""

    def __init__(self, config: MetadataConfig):
        super().__init__(config)
        self._startup = local()

    def recover(self, owner: ServingOwner, work: Callable[[], None]) -> None:
        self._startup.owner = owner
        try:
            work()
        finally:
            del self._startup.owner

    def __call__(self) -> Any:
        owner = getattr(self._startup, "owner", None)
        return super().__call__() if owner is None else owner.transaction()


class ServingOwner:
    def __init__(self, config: MetadataConfig | None = None):
        self.config = config
        self._session: Any = None
        self._expected: ClusterContract | None = None
        self._deadline = 0.0

    @property
    def live(self) -> bool:
        return monotonic() < self._deadline

    @contextmanager
    def transaction(self) -> Iterator[Any]:
        # Never reopen a lost connection. The same backend that owns the lock
        # must execute each recovery statement, including delayed callbacks.
        session = self._session
        if session is None or not self.live:
            raise RuntimeError("No serving owner for recovery")
        with session.transaction():
            self._probe(session)
            yield session

    def _probe(self, connection: Any) -> None:
        bound = self._expected
        key = (
            (
                bound.deployment_id,
                bound.epoch,
                bound.protocol,
                bound.schema_digest,
                bound.policy_version,
                bound.key_version,
            )
            if bound
            else (None,) * 6
        )
        row = connection.execute(
            """SELECT EXISTS (
                SELECT FROM pg_locks
                WHERE pid = pg_backend_pid() AND locktype = 'advisory'
                  AND mode = 'ExclusiveLock' AND granted AND objsubid = 1
                  AND classid = %s AND objid = %s
            ) AND EXISTS (
                SELECT FROM metadata.deployment WHERE profile = 'single' AND phase = 'open'
                   AND (deployment_id,epoch,protocol,schema_digest,policy_version,key_version)
                       IS NOT DISTINCT FROM (COALESCE(%s,deployment_id), COALESCE(%s,epoch),%s,%s,%s,%s)
            ) AS owned""",
            (SERVING_LOCK >> 32, SERVING_LOCK & 0xFFFFFFFF, *key),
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
    async def admit(
        self, packages: tuple[str, ...], *, expected: ClusterContract | None = None
    ) -> AsyncIterator[None]:
        if self.config is None:
            if expected is not None:
                raise AlreadyServing("Bound serving requires durable metadata")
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
                "SELECT pg_try_advisory_lock(%s) AS admitted", (SERVING_LOCK,)
            ).fetchone()
            if not row["admitted"]:
                raise AlreadyServing(
                    "Another Schemii server owns this metadata database"
                )
            # A cluster never holds this session lock between joins. Even with
            # no live peers, its durable profile excludes all single recovery.
            gate = connection.execute(
                "SELECT to_regclass('metadata.deployment') IS NOT NULL AS installed, session_user AS login"
            ).fetchone()
            row = None
            if gate["installed"]:
                row = connection.execute(
                    """SELECT deployment_id,epoch,protocol,schema_digest,policy_version,key_version
                       FROM metadata.deployment WHERE profile='single' AND phase='open'"""
                ).fetchone()
                if row is None:
                    raise AlreadyServing("Deployment does not admit a single server")
            plan = MetadataMigrator(packaged_migrations(packages))
            if (
                expected
                or (row and row["protocol"] is not None)
                or gate["login"] == "schemii_metadata_single"
            ):
                # A cluster reversal uses a version-pinned, non-DDL deployment.
                # Omitted operator configuration must never select local bootstrap.
                if (
                    expected is None
                    or gate["login"] != "schemii_metadata_single"
                    or row is None
                    or ClusterContract(**row) != expected
                    or expected
                    != ClusterContract.for_packages(
                        packages,
                        deployment_id=expected.deployment_id,
                        epoch=expected.epoch,
                        policy_version=expected.policy_version,
                        key_version=expected.key_version,
                    )
                    or plan.pending(connection)
                ):
                    raise AlreadyServing("Incompatible single-server deployment")
                connection.commit()
            else:
                # Keep the same physical session across migration commits.
                plan.migrate(connection)
            connection.autocommit = True
            connection.execute("SET statement_timeout = 2000")
            self._expected = expected
            self._probe(connection)
            self._deadline = monotonic() + _MAX_AGE
            self._session = connection
            stop = asyncio.Event()
            task = asyncio.current_task()
            assert task is not None
            monitor = asyncio.create_task(
                self._monitor(connection, task, stop), name="metadata-serving"
            )
            try:
                yield
            finally:
                self._session = None
                stop.set()
                try:
                    await monitor
                finally:
                    self._deadline = 0
