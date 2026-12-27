"""PostgreSQL connection and schema migration support for application metadata."""

from __future__ import annotations

import hashlib
from dataclasses import dataclass, replace
from datetime import timedelta
from importlib import resources
import re
from threading import BoundedSemaphore, Condition, Lock, Thread
from time import monotonic
from typing import Any, Callable

import psycopg
from psycopg.rows import dict_row

from schemii.common.errors import MetadataCapacityError, MetadataStorageUnavailableError

from .config import MetadataConfig
from .secrets import read_secret_file

METADATA_FAILURES = (psycopg.Error, MetadataStorageUnavailableError)
_MIGRATION_FILE = re.compile(r"^(\d{4})_[a-z0-9_]+\.sql$")
_MIGRATION_LOCK = 0x534348454D4949
_REPORT_ORIGIN_SHA256 = "195a4c2a5af4b5eb1fc0a5c45070964a787368b72e8a9098e4c5439afda5c5c5"
_IMPORT_SAFETY_SHA256 = "0f164c4990be15053bfd6b55509a4403a963a0e8e25222470bd5ff07b0a98349"
_CONNECTION_FAILURES = (
    psycopg.OperationalError,
    psycopg.InterfaceError,
    # PostgreSQL classifies this enforced connection deadline as InternalError.
    psycopg.errors.IdleInTransactionSessionTimeout,
)


@dataclass(frozen=True)
class Migration:
    version: int
    name: str
    checksum: str
    sql: str


class MetadataMigrationError(RuntimeError):
    """The durable metadata schema cannot be trusted or migrated."""


def packaged_migrations(migration_packages: tuple[str, ...]) -> tuple[Migration, ...]:
    """Load and validate one explicitly composed migration history."""

    if not migration_packages:
        raise MetadataMigrationError("metadata migration composition must not be empty")
    found: list[Migration] = []
    if len(set(migration_packages)) != len(migration_packages):
        raise MetadataMigrationError("metadata migration package is registered twice")
    for migration_package in migration_packages:
        root = resources.files(migration_package)
        for entry in root.iterdir():
            match = _MIGRATION_FILE.fullmatch(entry.name)
            if match is None:
                continue
            sql = entry.read_text(encoding="utf-8")
            found.append(
                Migration(
                    version=int(match.group(1)),
                    name=entry.name,
                    checksum=hashlib.sha256(sql.encode("utf-8")).hexdigest(),
                    sql=sql,
                )
            )
    return _validated_migrations(tuple(found))


def _validated_migrations(migrations: tuple[Migration, ...]) -> tuple[Migration, ...]:
    ordered = tuple(sorted(migrations, key=lambda migration: migration.version))
    if not ordered:
        raise MetadataMigrationError("metadata migration composition must not be empty")
    versions = [migration.version for migration in ordered]
    if len(set(versions)) != len(versions):
        raise MetadataMigrationError("metadata migration versions must be unique")
    names = [migration.name for migration in ordered]
    if len(set(names)) != len(names):
        raise MetadataMigrationError("metadata migration names must be unique")
    if versions != list(range(1, len(ordered) + 1)):
        raise MetadataMigrationError(
            "metadata migrations must form one contiguous history beginning at version 1"
        )
    return ordered


@dataclass(frozen=True)
class MetadataAdmissionSnapshot:
    maximum_connections: int
    active: int
    peak_active: int
    admitted: int
    rejected: int
    connection_failures: int
    connection_seconds: float
    closed: bool
    idle: int
    peak_reserved: int
    physical_opens: int
    reuse_hits: int
    reset_seconds: float
    reset_failures: int
    eviction_failures: int


# Factories never share sessions. Only the two idle slots are process-wide.
_IDLE_SLOTS = BoundedSemaphore(2)
_IDLE_SECONDS = 2.0


@dataclass(frozen=True)
class _IdleRead:
    connection: Any
    generation: int
    expires: float


class _AdmittedConnection:
    """A permit belongs to the native connection, never an awaiting asyncio task."""

    def __init__(self, connection: Any, release: Callable[[], None]) -> None:
        self._connection = connection
        self._release = release
        self._close_lock = Lock()
        self._released = False

    def __getattr__(self, name: str) -> Any:
        return getattr(self._connection, name)

    @property
    def autocommit(self) -> bool:
        return self._connection.autocommit

    @autocommit.setter
    def autocommit(self, value: bool) -> None:
        self._connection.autocommit = value

    def __enter__(self) -> _AdmittedConnection:
        try:
            self._connection.__enter__()
        except _CONNECTION_FAILURES as error:
            self.close()
            raise MetadataStorageUnavailableError(
                "Durable metadata is temporarily unavailable"
            ) from error
        except BaseException:
            self.close()
            raise
        return self

    def __exit__(self, exc_type: Any, exc_value: Any, traceback: Any) -> None:
        try:
            try:
                self._connection.__exit__(exc_type, exc_value, traceback)
            except _CONNECTION_FAILURES as error:
                raise MetadataStorageUnavailableError(
                    "Durable metadata is temporarily unavailable"
                ) from error
        finally:
            # A failed commit can leave psycopg's context manager without closing.
            self.close()
        if isinstance(exc_value, _CONNECTION_FAILURES):
            raise MetadataStorageUnavailableError(
                "Durable metadata is temporarily unavailable"
            ) from exc_value

    def close(self) -> None:
        with self._close_lock:
            if self._released:
                return
            self._connection.close()
            self._released = True
            self._release()


class MetadataConnectionFactory:
    """Fail-fast process admission with PostgreSQL-enforced native work deadlines."""

    def __init__(
        self,
        config: MetadataConfig,
        connect: Callable[..., Any] | None = None,
        *,
        statement_timeout_ms: int | None = None,
        lock_timeout_ms: int | None = None,
        idle_transaction_timeout_ms: int | None = None,
        maximum_connections: int | None = None,
        connect_timeout: int | None = None,
        application_name: str | None = None,
    ) -> None:
        self._config = config
        self._connect = connect
        self._statement_timeout_ms = (
            config.statement_timeout_ms
            if statement_timeout_ms is None
            else statement_timeout_ms
        )
        self._lock_timeout_ms = (
            config.lock_timeout_ms if lock_timeout_ms is None else lock_timeout_ms
        )
        self._idle_transaction_timeout_ms = (
            config.idle_transaction_timeout_ms
            if idle_transaction_timeout_ms is None
            else idle_transaction_timeout_ms
        )
        self._maximum_connections = (
            config.maximum_connections
            if maximum_connections is None
            else maximum_connections
        )
        self._connect_timeout = (
            config.connect_timeout if connect_timeout is None else connect_timeout
        )
        self._application_name = application_name or config.application_name
        for name, value in (
            ("statement_timeout_ms", self._statement_timeout_ms),
            ("lock_timeout_ms", self._lock_timeout_ms),
            ("idle_transaction_timeout_ms", self._idle_transaction_timeout_ms),
            ("maximum_connections", self._maximum_connections),
            ("connect_timeout", self._connect_timeout),
        ):
            if type(value) is not int or value < 1:
                raise ValueError(f"metadata {name} must be a positive integer")
        self._condition = Condition()
        self._active = self._peak_active = self._admitted = self._rejected = 0
        self._connection_failures = 0
        self._connection_seconds = 0.0
        self._closed = False
        self._idle: list[_IdleRead] = []
        self._reaping = False
        self._unclosed: list[Any] = []
        self._generation = 0
        self._credential_digest: bytes | None = None
        self._physical_opens = self._reuse_hits = self._peak_reserved = 0
        self._reset_seconds = 0.0
        self._reset_failures = self._eviction_failures = 0

    def __call__(self) -> Any:
        connection, _ = self._checkout(reusable=False)
        return _AdmittedConnection(connection, self._release)

    def _admit(self, reusable: bool) -> _IdleRead | None:
        with self._condition:
            if self._closed:
                raise MetadataStorageUnavailableError(
                    "Durable metadata is shutting down"
                )
            full = self._active + len(self._idle) >= self._maximum_connections
            if full and not self._idle:
                self._rejected += 1
                raise MetadataCapacityError("Metadata is busy. Try again shortly.")
            # Transfer an idle permit directly. A normal caller at capacity
            # closes the old socket before opening its unrestricted connection.
            idle = None
            if self._idle and (reusable or full):
                idle = self._idle.pop()
                _IDLE_SLOTS.release()
            self._active += 1
            self._admitted += 1
            self._peak_active = max(self._active, self._peak_active)
            self._peak_reserved = max(
                self._active + len(self._idle), self._peak_reserved
            )
            return idle

    def _credentials(self) -> tuple[str, int]:
        # File I/O may overlap rotation. An older observation must never
        # republish a generation superseded while the read was in flight.
        with self._condition:
            observed = self._generation
        try:
            password = read_secret_file(
                self._config.password_file, "SCHEMII_METADATA_PASSWORD_FILE"
            )
        except ValueError as error:
            with self._condition:
                self._credential_digest = None
                self._generation += 1
                self._condition.notify_all()
            raise MetadataStorageUnavailableError(
                "Durable metadata is temporarily unavailable"
            ) from error
        digest = hashlib.sha256(password.encode()).digest()
        with self._condition:
            if digest != self._credential_digest:
                if observed != self._generation:
                    raise MetadataStorageUnavailableError(
                        "Durable metadata credentials changed"
                    )
                self._credential_digest = digest
                self._generation += 1
                self._condition.notify_all()
            return password, self._generation

    def _checkout(self, *, reusable: bool) -> tuple[Any, int]:
        idle = self._admit(reusable)
        try:
            password, generation = self._credentials()
            if (
                reusable
                and idle is not None
                and idle.generation == generation
                and monotonic() < idle.expires
                and not idle.connection.closed
            ):
                # Probe before submitting any application SQL. Never replay it.
                try:
                    idle.connection.execute("")
                except psycopg.Error:
                    pass
                else:
                    with self._condition:
                        self._reuse_hits += 1
                    return idle.connection, generation
        except BaseException:
            if idle is not None:
                self._close_read(idle.connection)
            self._release()
            raise
        if idle is not None:
            self._close_read(idle.connection)
        return self._open(password, reusable), generation

    def _open(self, password: str, reusable: bool) -> Any:
        started = monotonic()
        try:
            connect = self._connect or psycopg.connect
            options: dict[str, Any] = {}
            if reusable:
                options.update(autocommit=True, prepare_threshold=None)
            connection = connect(
                self._config.dsn,
                password=password,
                **options,
                connect_timeout=self._connect_timeout,
                application_name=self._application_name,
                row_factory=dict_row,
                options=(
                    f"-c statement_timeout={self._statement_timeout_ms} "
                    f"-c lock_timeout={self._lock_timeout_ms} "
                    f"-c idle_in_transaction_session_timeout={self._idle_transaction_timeout_ms}"
                ),
            )
            with self._condition:
                self._physical_opens += 1
            return connection
        except BaseException as error:
            with self._condition:
                self._connection_failures += 1
            self._release()
            if isinstance(error, _CONNECTION_FAILURES):
                raise MetadataStorageUnavailableError(
                    "Durable metadata is temporarily unavailable"
                ) from error
            raise
        finally:
            with self._condition:
                self._connection_seconds += monotonic() - started

    def query_auth(self, sql: str, parameters: Any) -> list[dict[str, Any]]:
        """Fully own a single targeted read, including fetch, commit and reset."""
        connection, generation = self._checkout(reusable=True)
        parked = False
        try:
            with self._condition:
                if generation != self._generation:
                    raise MetadataStorageUnavailableError(
                        "Durable metadata credentials changed"
                    )
            connection.read_only = True
            with connection.transaction(), connection.cursor() as cursor:
                cursor.execute(sql, parameters)
                rows = cursor.fetchall()
            self._reset_read(connection)
            _, current = self._credentials()
            if generation == current:
                parked = self._park(connection, generation)
            return rows
        except _CONNECTION_FAILURES as error:
            raise MetadataStorageUnavailableError(
                "Durable metadata is temporarily unavailable"
            ) from error
        finally:
            if not parked:
                self._close_read(connection)
                self._release()

    def _reset_read(self, connection: Any) -> None:
        started = monotonic()
        try:
            connection.execute("DISCARD ALL")
            # Text intervals depend on the server's IntervalStyle.
            settings = connection.execute(
                "SELECT current_setting('statement_timeout')::interval AS statement, "
                "current_setting('lock_timeout')::interval AS lock, "
                "current_setting('idle_in_transaction_session_timeout')::interval AS idle",
                binary=True,
            ).fetchone()
            if (
                connection.info.transaction_status != psycopg.pq.TransactionStatus.IDLE
                or settings
                != {
                    "statement": timedelta(milliseconds=self._statement_timeout_ms),
                    "lock": timedelta(milliseconds=self._lock_timeout_ms),
                    "idle": timedelta(milliseconds=self._idle_transaction_timeout_ms),
                }
            ):
                raise psycopg.InterfaceError("metadata read reset incomplete")
        except Exception as error:
            with self._condition:
                self._reset_failures += 1
            raise MetadataStorageUnavailableError(
                "Durable metadata is temporarily unavailable"
            ) from error
        finally:
            with self._condition:
                self._reset_seconds += monotonic() - started

    def _park(self, connection: Any, generation: int) -> bool:
        with self._condition:
            if self._closed or generation != self._generation:
                return False
            if not _IDLE_SLOTS.acquire(blocking=False):
                return False
            try:
                if not self._reaping:
                    Thread(
                        target=self._expire_reads, daemon=True, name="metadata-idle"
                    ).start()
                    self._reaping = True
                self._idle.append(
                    _IdleRead(connection, generation, monotonic() + _IDLE_SECONDS)
                )
            except BaseException:
                _IDLE_SLOTS.release()
                raise
            self._active -= 1
            return True

    def _expire_reads(self) -> None:
        # No warmup or permanent worker. The oldest deadline also bounds the
        # worker lifetime when all idle sockets have since been checked out.
        while True:
            with self._condition:
                if not self._idle:
                    self._reaping = False
                    self._condition.notify_all()
                    return
                oldest = self._idle[0]
                remaining = oldest.expires - monotonic()
                if (
                    not self._closed
                    and oldest.generation == self._generation
                    and remaining > 0
                ):
                    self._condition.wait(remaining)
                    continue
                self._idle.pop(0)
                _IDLE_SLOTS.release()
                self._active += 1
                self._peak_active = max(self._active, self._peak_active)
            self._close_retained([oldest.connection])

    def _close_read(self, connection: Any) -> None:
        try:
            connection.close()
        except Exception as error:
            with self._condition:
                self._eviction_failures += 1
                self._unclosed.append(connection)
                self._condition.notify_all()
            raise MetadataStorageUnavailableError(
                "Durable metadata is temporarily unavailable"
            ) from error

    def _close_retained(self, retained: list[Any]) -> None:
        for connection in retained:
            try:
                self._close_read(connection)
            except MetadataStorageUnavailableError:
                continue
            self._release()

    def _release(self) -> None:
        with self._condition:
            self._active -= 1
            if self._closed:
                self._condition.notify_all()

    def admission_snapshot(self) -> MetadataAdmissionSnapshot:
        with self._condition:
            return MetadataAdmissionSnapshot(
                self._maximum_connections,
                self._active,
                self._peak_active,
                self._admitted,
                self._rejected,
                self._connection_failures,
                self._connection_seconds,
                self._closed,
                len(self._idle),
                self._peak_reserved,
                self._physical_opens,
                self._reuse_hits,
                self._reset_seconds,
                self._reset_failures,
                self._eviction_failures,
            )

    def close(self) -> None:
        """Reject new work and drain leases without freeing live native permits."""
        with self._condition:
            self._closed = True
            if self._unclosed:
                # Only an explicit shutdown retries an unconfirmed native close.
                Thread(
                    target=self._close_retained, args=(self._unclosed,), daemon=True
                ).start()
                self._unclosed = []
            self._condition.notify_all()
            if not self._condition.wait_for(
                lambda: (
                    bool(self._unclosed) or (self._active == 0 and not self._reaping)
                ),
                timeout=self._config.shutdown_timeout_seconds,
            ):
                raise MetadataStorageUnavailableError(
                    "Metadata shutdown timed out waiting for active connections"
                )
            if self._unclosed:
                raise MetadataStorageUnavailableError(
                    "Metadata connection failed to close"
                )


class MetadataReadinessProbe:
    """Perform one bounded, side-effect-free metadata dependency check."""

    def __init__(self, connection_factory: Callable[[], Any]) -> None:
        self._connection_factory = connection_factory

    def __call__(self) -> None:
        connection: Any | None = None
        try:
            connection = self._connection_factory()
            with connection.cursor() as cursor:
                cursor.execute("SELECT 1 AS ready")
                row = cursor.fetchone()
                if row is None or int(row["ready"]) != 1:
                    raise RuntimeError("metadata readiness query returned no row")
        except Exception as error:
            raise MetadataStorageUnavailableError(
                "Durable metadata is temporarily unavailable"
            ) from error
        finally:
            if connection is not None:
                connection.close()


class MetadataMigrator:
    def __init__(
        self,
        connection_factory: Callable[[], Any],
        migrations: tuple[Migration, ...],
    ) -> None:
        self._connection_factory = connection_factory
        self._migrations = _validated_migrations(migrations)

    def migrate(self) -> int:
        connection = self._connection_factory()
        try:
            with connection.cursor() as cursor:
                cursor.execute("SELECT pg_advisory_lock(%s)", (_MIGRATION_LOCK,))
                try:
                    cursor.execute("CREATE SCHEMA IF NOT EXISTS metadata")
                    cursor.execute(
                        """
                        CREATE TABLE IF NOT EXISTS metadata.schema_migrations (
                            version integer PRIMARY KEY CHECK (version > 0),
                            name text NOT NULL UNIQUE,
                            checksum char(64) NOT NULL CHECK (
                                checksum ~ '^[0-9a-f]{64}$'
                            ),
                            applied_at timestamptz NOT NULL DEFAULT clock_timestamp()
                        )
                        """
                    )
                    connection.commit()
                    cursor.execute(
                        """
                        SELECT version, name, checksum
                        FROM metadata.schema_migrations
                        ORDER BY version
                        """
                    )
                    for migration in self._pending_migrations(cursor.fetchall()):
                        cursor.execute(migration.sql)
                        cursor.execute(
                            """
                            INSERT INTO metadata.schema_migrations
                                (version, name, checksum)
                            VALUES (%s, %s, %s)
                            """,
                            (migration.version, migration.name, migration.checksum),
                        )
                        connection.commit()
                except Exception:
                    connection.rollback()
                    raise
                finally:
                    try:
                        cursor.execute(
                            "SELECT pg_advisory_unlock(%s)", (_MIGRATION_LOCK,)
                        )
                        connection.commit()
                    except Exception:
                        connection.rollback()
        except MetadataMigrationError:
            connection.rollback()
            raise
        except Exception as error:
            connection.rollback()
            raise MetadataMigrationError("metadata migration failed") from error
        finally:
            connection.close()
        return len(self._migrations)

    def _pending_migrations(self, rows: list[dict[str, Any]]) -> tuple[Migration, ...]:
        """Validate the entire locked prefix before returning any SQL to run."""
        plan = self._migrations
        if len(rows) > len(plan):
            raise MetadataMigrationError(
                "metadata schema is newer than this application"
            )

        # Two releases shipped different 0046s. Only the safety-first ledger
        # needs the opposite order, using the exact same two packaged bodies.
        if len(rows) >= 46 and len(plan) >= 47:
            report, safety = plan[45:47]
            first = rows[45]
            if (
                report.name == "0046_console_report_origin.sql"
                and report.checksum == _REPORT_ORIGIN_SHA256
                and safety.name == "0047_workspace_import_safety.sql"
                and safety.checksum == _IMPORT_SAFETY_SHA256
                and first["version"] == 46
                and first["name"] == "0046_workspace_import_safety.sql"
                and first["checksum"] == safety.checksum
            ):
                plan = (
                    *plan[:45],
                    replace(safety, version=46, name="0046_workspace_import_safety.sql"),
                    replace(report, version=47, name="0047_console_report_origin.sql"),
                    *plan[47:],
                )

        for index, row in enumerate(rows):
            migration = plan[index]
            if row["version"] != migration.version:
                raise MetadataMigrationError(
                    "metadata migration history is not a contiguous prefix"
                )
            if (row["name"], row["checksum"]) != (
                migration.name,
                migration.checksum,
            ):
                raise MetadataMigrationError(
                    "an applied metadata migration does not match this application"
                )
        return plan[len(rows):]
