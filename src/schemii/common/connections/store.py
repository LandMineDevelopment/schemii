"""Owner-scoped connection repository contracts and prototype implementation."""

from __future__ import annotations

import builtins
import secrets
import threading
from collections.abc import Callable, Iterator
from contextlib import AbstractContextManager, contextmanager
from datetime import datetime, timezone
from typing import Any, Literal, Protocol, runtime_checkable

from pydantic import SecretStr

from schemii.common.errors import MetadataStorageUnavailableError

from .models import (
    SCHEMII_CONNECTION_OWNER_ID,
    ManagedSnapshotMetadata,
    ManagedSnapshotProfile,
    ManagedWorkingMetadata,
    ManagedWorkingProfile,
    PostgresConnectionCreate,
    PostgresConnectionMetadata,
    PostgresConnectionProfile,
    PostgresConnectionUpdate,
    ResolvedManagedSnapshot,
    ResolvedPostgresConnection,
    ResolvedWorkingCopy,
    ownership_for_owner,
)

MAX_CONNECTIONS_PER_OWNER = 100

# A caller-specific check runs inside the writer after waiting for dependencies.
# Durable stores supply the current transaction cursor. Memory stores pass None.
WriteCheck = Callable[[Any | None], None]


class ConnectionRepositoryError(RuntimeError):
    """Base error for connection repository operations."""


class WriteCancelledError(ConnectionRepositoryError):
    """The caller stopped an approved write while it waited for metadata."""


class ConnectionNotFoundError(ConnectionRepositoryError):
    """The requested owner-scoped connection does not exist."""


class ConnectionConflictError(ConnectionRepositoryError):
    """The connection changed after the caller read it."""

    def __init__(self, current_revision: int) -> None:
        self.current_revision = current_revision
        super().__init__("PostgreSQL connection changed in another request")


class ConnectionLimitError(ConnectionRepositoryError):
    """The prototype owner has reached its bounded connection capacity."""

    def __init__(self, limit: int) -> None:
        self.limit = limit
        super().__init__("The PostgreSQL connection limit has been reached")


class ConnectionStorageUnavailableError(
    ConnectionRepositoryError,
    MetadataStorageUnavailableError,
):
    """Durable connection metadata cannot currently be read or changed."""


class ConnectionCredentialUnreadableError(ConnectionRepositoryError):
    """A stored credential failed authenticated decryption."""


class ConnectionInUseError(ConnectionRepositoryError):
    """Product-owned metadata currently prevents a connection mutation."""

    def __init__(self, dependencies: dict[str, int]) -> None:
        self.dependencies = dependencies
        super().__init__("The PostgreSQL connection is used by product resources")


ConnectionMutationOperation = Literal["update", "delete"]


class ConnectionMutationGuard(Protocol):
    """Validate a connection mutation inside its metadata transaction."""

    def __call__(
        self,
        cursor: Any,
        owner_id: str,
        connection_id: str,
        operation: ConnectionMutationOperation,
        changed_fields: frozenset[str],
    ) -> None: ...


@runtime_checkable
class ConnectionMutationGuardRegistrar(Protocol):
    """Repository capability for transaction-aware product dependency checks."""

    def set_mutation_guard(self, guard: ConnectionMutationGuard) -> None: ...


@runtime_checkable
class ConnectionRepository(Protocol):
    def list(self, owner_id: str) -> list[PostgresConnectionProfile]: ...

    def list_for_picker(
        self, actor_id: str, managed_ids: set[str],
    ) -> builtins.list[PostgresConnectionProfile]: ...

    def list_for_owners(self, owner_ids: tuple[str, ...]) -> builtins.list[PostgresConnectionProfile]: ...

    def get(self, owner_id: str, connection_id: str) -> PostgresConnectionProfile: ...

    def create(
        self, owner_id: str, request: PostgresConnectionCreate, *, authorize: WriteCheck | None = None,
    ) -> PostgresConnectionProfile: ...

    def update(
        self,
        owner_id: str,
        connection_id: str,
        request: PostgresConnectionUpdate,
        *, authorize: WriteCheck | None = None,
    ) -> PostgresConnectionProfile: ...

    def delete(
        self, owner_id: str, connection_id: str, expected_revision: int, *, authorize: WriteCheck | None = None,
    ) -> None: ...

    def resolve(self, owner_id: str, connection_id: str) -> ResolvedPostgresConnection: ...


@runtime_checkable
class ManagedSQLiteRepository(Protocol):
    """Check the budget across waits and authorize inside the final writer lock."""

    def create_sqlite(
        self, request: ManagedSnapshotMetadata | ManagedWorkingMetadata, *, sha256: str | None = None,
        check: Callable[[], None] | None = None,
        authorize: WriteCheck | None = None,
    ) -> ManagedSnapshotProfile | ManagedWorkingProfile: ...

    def list_snapshots(self) -> list[ManagedSnapshotProfile]: ...

    def get_snapshot(self, connection_id: str) -> ManagedSnapshotProfile: ...

    def resolve_snapshot(self, connection_id: str) -> ResolvedManagedSnapshot: ...

    def list_working(self) -> list[ManagedWorkingProfile]: ...

    def resolve_working(self, connection_id: str) -> ResolvedWorkingCopy: ...

    def pin_working(self, profile: ResolvedWorkingCopy) -> AbstractContextManager[Any | None]: ...

    def delete_sqlite(
        self, connection_id: str, expected_revision: int, *,
        check: Callable[[], None] | None = None,
        authorize: WriteCheck | None = None,
    ) -> None: ...


def new_sqlite(
    request: ManagedSnapshotMetadata | ManagedWorkingMetadata, *, sha256: str | None = None,
) -> ResolvedManagedSnapshot | ResolvedWorkingCopy:
    """Give each validated registration its own immutable pool identity."""
    now = datetime.now(timezone.utc)
    fields = dict(
        owner_id=SCHEMII_CONNECTION_OWNER_ID,
        ownership="schemii",
        revision=1,
        created_at=now,
        updated_at=now,
    )
    if type(request) is ManagedWorkingMetadata and sha256 is None:
        return ResolvedWorkingCopy(
            **request.model_dump(), **fields, id=f"work_{secrets.token_hex(16)}",
        )
    if type(request) is ManagedSnapshotMetadata and sha256 is not None:
        return ResolvedManagedSnapshot(
            **request.model_dump(), **fields, id=f"sqlite_{secrets.token_hex(16)}", sha256=sha256,
        )
    raise ValueError("Invalid SQLite registration")


class _ConnectionRecord:
    def __init__(
        self,
        profile: PostgresConnectionProfile,
        password: SecretStr | None,
    ) -> None:
        self.profile = profile
        self.password = password


class InMemoryConnectionRepository:
    """Ephemeral single-process adapter used until metadata PostgreSQL exists."""

    def __init__(self, *, max_connections_per_owner: int = MAX_CONNECTIONS_PER_OWNER) -> None:
        if max_connections_per_owner < 1:
            raise ValueError("max_connections_per_owner must be positive")
        self._records: dict[str, dict[str, _ConnectionRecord]] = {}
        self._sqlite: dict[str, ResolvedManagedSnapshot | ResolvedWorkingCopy] = {}
        self._lock = threading.RLock()
        self._max_connections_per_owner = max_connections_per_owner

    def list(self, owner_id: str) -> list[PostgresConnectionProfile]:
        with self._lock:
            records = self._records.get(owner_id, {})
            profiles = [record.profile.model_copy(deep=True) for record in records.values()]
        return sorted(profiles, key=lambda profile: (profile.name.casefold(), profile.id))

    def list_for_picker(
        self, actor_id: str, managed_ids: set[str],
    ) -> builtins.list[PostgresConnectionProfile]:
        with self._lock:
            personal = self._records.get(actor_id, {})
            pool = self._records.get(SCHEMII_CONNECTION_OWNER_ID, {})
            return [record.profile.model_copy(deep=True) for record in personal.values()] + [
                pool[key].profile.model_copy(deep=True) for key in managed_ids if key in pool
            ]

    def list_for_owners(self, owner_ids: tuple[str, ...]) -> builtins.list[PostgresConnectionProfile]:
        """Read selected owners' metadata together, without resolving passwords."""
        with self._lock:
            profiles = [record.profile.model_copy(deep=True)
                        for owner_id in dict.fromkeys(owner_ids)
                        for record in self._records.get(owner_id, {}).values()]
        return sorted(profiles, key=lambda profile: (profile.owner_id or '', profile.name.casefold(), profile.id))

    def get(self, owner_id: str, connection_id: str) -> PostgresConnectionProfile:
        with self._lock:
            return self._record(owner_id, connection_id).profile.model_copy(deep=True)

    def _check_capacity(self, owner_id: str) -> None:
        count = len(self._records.get(owner_id, {}))
        if owner_id == SCHEMII_CONNECTION_OWNER_ID:
            count += len(self._sqlite)
        if count >= self._max_connections_per_owner:
            raise ConnectionLimitError(self._max_connections_per_owner)

    def create_sqlite(
        self, request: ManagedSnapshotMetadata | ManagedWorkingMetadata, *, sha256: str | None = None,
        check: Callable[[], None] | None = None,
        authorize: WriteCheck | None = None,
    ) -> ManagedSnapshotProfile | ManagedWorkingProfile:
        target = new_sqlite(request, sha256=sha256)
        profile = target.public_profile()
        with self._lock:
            if check is not None:
                check()
            self._check_capacity(target.owner_id)
            if target.id in self._sqlite:
                raise ConnectionStorageUnavailableError("SQLite identity already exists")
            if authorize is not None:
                authorize(None)
            if check is not None:
                check()
            self._sqlite[target.id] = target
            return profile

    def list_snapshots(self) -> builtins.list[ManagedSnapshotProfile]:
        with self._lock:
            profiles = [item.public_profile() for item in self._sqlite.values()
                        if type(item) is ResolvedManagedSnapshot]
        return sorted(profiles, key=lambda profile: (profile.name.casefold(), profile.id))

    def get_snapshot(self, connection_id: str) -> ManagedSnapshotProfile:
        return self.resolve_snapshot(connection_id).public_profile()

    def resolve_snapshot(self, connection_id: str) -> ResolvedManagedSnapshot:
        with self._lock:
            current = self._sqlite.get(connection_id)
            if type(current) is not ResolvedManagedSnapshot:
                raise ConnectionNotFoundError("Managed snapshot was not found")
            return current.model_copy(deep=True)

    def list_working(self) -> builtins.list[ManagedWorkingProfile]:
        with self._lock:
            profiles = [item.public_profile() for item in self._sqlite.values()
                        if type(item) is ResolvedWorkingCopy]
        return sorted(profiles, key=lambda profile: (profile.name.casefold(), profile.id))

    def resolve_working(self, connection_id: str) -> ResolvedWorkingCopy:
        with self._lock:
            current = self._sqlite.get(connection_id)
            if type(current) is not ResolvedWorkingCopy:
                raise ConnectionNotFoundError("Working copy was not found")
            return current.model_copy(deep=True)

    @contextmanager
    def pin_working(self, profile: ResolvedWorkingCopy) -> Iterator[None]:
        with self._lock:
            if self.resolve_working(profile.id) != profile:
                raise ConnectionNotFoundError("Working copy was not found")
            yield None

    def delete_sqlite(
        self, connection_id: str, expected_revision: int, *,
        check: Callable[[], None] | None = None,
        authorize: WriteCheck | None = None,
    ) -> None:
        with self._lock:
            if check is not None:
                check()
            current = self._sqlite.get(connection_id)
            if current is None:
                raise ConnectionNotFoundError("SQLite profile was not found")
            if current.revision != expected_revision:
                raise ConnectionConflictError(current.revision)
            if authorize is not None:
                authorize(None)
            if check is not None:
                check()
            del self._sqlite[connection_id]

    def create(
        self, owner_id: str, request: PostgresConnectionCreate, *, authorize: WriteCheck | None = None,
    ) -> PostgresConnectionProfile:
        request = PostgresConnectionCreate.model_validate(request)
        with self._lock:
            self._check_capacity(owner_id)
            owner_records = self._records.setdefault(owner_id, {})
            now = datetime.now(timezone.utc)
            connection_id = f"pg_{secrets.token_hex(16)}"
            profile = PostgresConnectionProfile(
                id=connection_id,
                owner_id=owner_id,
                ownership=ownership_for_owner(owner_id),
                revision=1,
                **request.model_dump(exclude={"password"}),
                credential_stored=request.password is not None,
                created_at=now,
                updated_at=now,
            )
            if authorize is not None:
                authorize(None)
            owner_records[connection_id] = _ConnectionRecord(
                profile,
                request.password,
            )
            return profile.model_copy(deep=True)

    def update(
        self,
        owner_id: str,
        connection_id: str,
        request: PostgresConnectionUpdate,
        *, authorize: WriteCheck | None = None,
    ) -> PostgresConnectionProfile:
        with self._lock:
            record = self._record(owner_id, connection_id)
            if record.profile.revision != request.expected_revision:
                raise ConnectionConflictError(record.profile.revision)
            changes = request.model_dump(
                exclude_unset=True,
                exclude={"expected_revision", "password"},
            )
            metadata = PostgresConnectionMetadata.model_validate(
                {**self._metadata(record.profile), **changes}
            )
            password = (
                request.password
                if "password" in request.model_fields_set
                else record.password
            )
            updated = PostgresConnectionProfile(
                id=record.profile.id,
                owner_id=record.profile.owner_id,
                ownership=record.profile.ownership,
                revision=record.profile.revision + 1,
                **metadata.model_dump(),
                credential_stored=password is not None,
                created_at=record.profile.created_at,
                updated_at=datetime.now(timezone.utc),
            )
            if authorize is not None:
                authorize(None)
            record.profile = updated
            record.password = password
            return updated.model_copy(deep=True)

    def delete(
        self, owner_id: str, connection_id: str, expected_revision: int, *, authorize: WriteCheck | None = None,
    ) -> None:
        with self._lock:
            record = self._record(owner_id, connection_id)
            if record.profile.revision != expected_revision:
                raise ConnectionConflictError(record.profile.revision)
            if authorize is not None:
                authorize(None)
            del self._records[owner_id][connection_id]

    def resolve(self, owner_id: str, connection_id: str) -> ResolvedPostgresConnection:
        with self._lock:
            record = self._record(owner_id, connection_id)
            return ResolvedPostgresConnection(
                id=record.profile.id,
                owner_id=record.profile.owner_id,
                ownership=record.profile.ownership,
                revision=record.profile.revision,
                **self._metadata(record.profile),
                password=record.password,
            )

    def _record(self, owner_id: str, connection_id: str) -> _ConnectionRecord:
        try:
            return self._records[owner_id][connection_id]
        except KeyError as error:
            raise ConnectionNotFoundError("PostgreSQL connection was not found") from error

    @staticmethod
    def _metadata(profile: PostgresConnectionProfile) -> dict[str, Any]:
        return {
            field: getattr(profile, field)
            for field in PostgresConnectionMetadata.model_fields
        }
