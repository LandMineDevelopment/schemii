"""Coordinated lifecycle for connections and product-owned references."""

from __future__ import annotations

import builtins
import threading
from collections.abc import Callable
from contextlib import contextmanager
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Iterator, Protocol, runtime_checkable

from schemii.common.backends import (
    BackendRegistry,
    BackendUnavailableError,
    TargetBackend,
    TargetIdentity,
)
from schemii.common.postgres.admission import admission_scope
from schemii.common.sqlite import reader as snapshot_reads
from schemii.common.sqlite.snapshots import SnapshotRegistry

from .dependencies import ConnectionDeletionImpact, ConnectionDependentResource
from .models import (
    ManagedSnapshotProfile,
    ManagedWorkingProfile,
    is_sqlite_id,
    is_working_id,
    PostgresConnectionCreate,
    PostgresConnectionMetadata,
    PostgresConnectionProfile,
    PostgresConnectionUpdate,
    ResolvedPostgresConnection,
    SCHEMII_CONNECTION_OWNER_ID,
    ownership_for_owner,
)
from .operations import (
    AuthorizedSnapshot,
    AuthorizedTarget,
    AuthorizedWorking,
    TargetBinding,
    TargetChangedError,
    TargetOperation,
    require_operation,
)
from .policy import AllowAllConnectionTargetPolicy, ConnectionTargetForbiddenError, ConnectionTargetPolicy
from .snapshots import ManagedSnapshotService, is_snapshot_id, require_postgres_id
from .working import ManagedWorkingService
from .store import (
    ConnectionInUseError,
    ConnectionMutationGuard,
    WriteCheck,
    ConnectionMutationGuardRegistrar,
    ConnectionMutationOperation,
    ConnectionRepository,
    ConnectionNotFoundError,
    ManagedSQLiteRepository,
)

if TYPE_CHECKING:
    from schemii.common.auth.service import AuthService
    from schemii.common.postgres.gateway import PostgresGateway


class ConnectionDependencyProvider(Protocol):
    dependency_name: str

    def count_for_connection(self, owner_id: str, connection_id: str) -> int: ...

    def dependencies_for_connection(
        self,
        owner_id: str,
        connection_id: str,
    ) -> tuple[ConnectionDependentResource, ...]: ...


@runtime_checkable
class TransactionalConnectionDependencyProvider(Protocol):
    """Product dependency checks that share a durable connection transaction."""

    def guard_connection_mutation(
        self,
        cursor: Any,
        owner_id: str,
        connection_id: str,
        operation: ConnectionMutationOperation,
        changed_fields: frozenset[str],
    ) -> None: ...


class ConnectionService:
    """Keep connection mutations and product references coherent.

    Process locks serialize in-memory mutations with live uses. Durable
    repositories additionally run product dependency checks under the same
    transaction and row lock as the connection mutation, closing cross-process
    check-then-change races without coupling common code to product tables.
    """

    def __init__(
        self,
        repository: ConnectionRepository,
        dependency_providers: tuple[ConnectionDependencyProvider, ...],
        *,
        postgres: PostgresGateway,
        target_policy: ConnectionTargetPolicy | None = None,
        snapshot_registry: SnapshotRegistry | None = None,
        working_enabled: bool = False,
    ) -> None:
        # The gateway package itself imports connection models during startup.
        from schemii.common.postgres.adapter import PostgresAdapter

        factories: list[tuple[str, type[TargetBackend]]] = [("postgresql", PostgresAdapter)]
        self._postgres = postgres
        sqlite_store = repository if isinstance(repository, ManagedSQLiteRepository) else None
        if snapshot_registry is not None:
            from schemii.common.sqlite.adapter import SQLiteAdapter

            if not isinstance(snapshot_registry, SnapshotRegistry) or sqlite_store is None:
                raise BackendUnavailableError()
            factories.append(("sqlite", SQLiteAdapter))
        if working_enabled:
            from schemii.common.sqlite.working import WorkingAdapter

            if sqlite_store is None:
                raise BackendUnavailableError()
            factories.append(("sqlite", WorkingAdapter))
        self.backends = BackendRegistry(factories)
        self._repository = repository
        self._dependency_providers = dependency_providers
        self._target_policy = target_policy or AllowAllConnectionTargetPolicy()
        self._locks = tuple(threading.RLock() for _ in range(64))
        self._auth: AuthService | None = None
        sqlite = dict(
            repository=sqlite_store, backends=self.backends, grants=threading.RLock(),
            authority=lambda: self._auth, require_admin=self._require_admin,
            lock_for=self._lock_for, require_unused=self._require_unused,
        )
        self.snapshots = ManagedSnapshotService(registry=snapshot_registry, **sqlite)
        self.working = ManagedWorkingService(enabled=working_enabled, **sqlite)
        if isinstance(repository, ConnectionMutationGuardRegistrar):
            repository.set_mutation_guard(self._transactional_guard())

    def register_dependency_provider(self, provider: ConnectionDependencyProvider) -> None:
        """Attach a composed service's dependency guard before serving requests."""
        self._dependency_providers = tuple(
            current for current in self._dependency_providers
            if current.dependency_name != provider.dependency_name
        ) + (provider,)

    def set_authority(self, auth: AuthService) -> None:
        """Install the account authority after the application is assembled."""
        self._auth = auth

    def for_product(self, product: str) -> ProductConnectionAccess:
        if product not in {"schemii", "schemoo", "schemer"}:
            raise ValueError("Unknown product")
        return ProductConnectionAccess(self, product)

    def _transactional_guard(self) -> ConnectionMutationGuard:
        def guard(
            cursor: Any,
            owner_id: str,
            connection_id: str,
            operation: ConnectionMutationOperation,
            changed_fields: frozenset[str],
        ) -> None:
            for provider in self._dependency_providers:
                if not isinstance(provider, TransactionalConnectionDependencyProvider):
                    continue
                provider.guard_connection_mutation(
                    cursor,
                    owner_id,
                    connection_id,
                    operation,
                    changed_fields,
                )

        return guard

    def _lock_for(self, owner_id: str, connection_id: str) -> threading.RLock:
        return self._locks[hash((owner_id, connection_id)) % len(self._locks)]

    def list(self, owner_id: str) -> list[PostgresConnectionProfile]:
        return self._repository.list(owner_id)

    def metadata_snapshot(self, owner_ids: tuple[str, ...]) -> ConnectionMetadataSnapshot:
        """Read only explicitly selected owners for one inventory request."""
        return ConnectionMetadataSnapshot(self._repository.list_for_owners(owner_ids))

    def list_schemii_owned(self) -> builtins.list[PostgresConnectionProfile]:
        """Inventory the application-owned pool, never a person's private profiles."""
        return self._repository.list(SCHEMII_CONNECTION_OWNER_ID)

    def create_schemii_owned(self, request: PostgresConnectionCreate) -> PostgresConnectionProfile:
        """Store a database-admin-provisioned read-only login in the shared pool."""
        if not isinstance(request, PostgresConnectionCreate):
            raise BackendUnavailableError()
        if request.password is None:
            raise ValueError("Schemii-owned profiles require an explicit credential")
        return self.create(SCHEMII_CONNECTION_OWNER_ID, request)

    def get_schemii_owned(self, connection_id: str) -> PostgresConnectionProfile:
        return self.get(SCHEMII_CONNECTION_OWNER_ID, connection_id)

    def update_schemii_owned(
        self, connection_id: str, request: PostgresConnectionUpdate,
    ) -> PostgresConnectionProfile:
        return self.update(SCHEMII_CONNECTION_OWNER_ID, connection_id, request)

    def delete_schemii_owned(self, connection_id: str, expected_revision: int) -> None:
        self.delete(SCHEMII_CONNECTION_OWNER_ID, connection_id, expected_revision)

    def _require_admin(self, actor_id: str, *, cursor: Any | None = None) -> None:
        from schemii.common.auth.service import PROVISION_CAPABILITY

        auth = self._auth
        if auth is None or not auth.enabled or not (
            auth.is_admin(actor_id) if cursor is None
            else auth.lock_capability(cursor, actor_id, PROVISION_CAPABILITY)
        ):
            raise ConnectionTargetForbiddenError(
                "Administrator access required", code="target_operation_forbidden",
            )

    def get(self, owner_id: str, connection_id: str) -> PostgresConnectionProfile:
        require_postgres_id(connection_id)
        return self._repository.get(owner_id, connection_id)

    def target_identity(
        self, profile: PostgresConnectionProfile | ManagedSnapshotProfile | ManagedWorkingProfile,
    ) -> TargetIdentity:
        """Compare already-visible metadata without opening a target or a credential."""
        adapter = self.backends.for_profile(profile)
        if isinstance(profile, PostgresConnectionProfile):
            self._target_policy.validate(profile)
        return adapter.identity_for(profile)

    def check_profile_operation(
        self,
        actor_id: str,
        product: str,
        profile: PostgresConnectionProfile,
        operation: TargetOperation,
        *,
        expected: TargetBinding | None = None,
    ) -> TargetBinding:
        """Check a profile after the caller's product, admin or report grant check."""
        if type(profile) is not PostgresConnectionProfile:
            raise BackendUnavailableError()
        adapter = self.backends.for_profile(profile)
        require_operation(
            product, operation, adapter.operations, managed=profile.ownership == "schemii",
        )
        self._target_policy.validate(profile)
        binding = TargetBinding(actor_id, product, adapter.identity_for(profile))
        if expected is not None:
            expected.require_current(binding)
        return binding

    @contextmanager
    def use_checked_operation(
        self,
        check: Callable[[], TargetBinding],
        operation: TargetOperation,
    ) -> Iterator[AuthorizedTarget]:
        """Bind work with a path-specific authorization check, e.g. a report.

        Each check must freshly authorize this operation for the actor and
        return the binding from check_profile_operation. A retained binding
        alone cannot establish permission.
        """
        from schemii.common.postgres.adapter import PostgresAdapter

        selected = check()
        identity = selected.identity
        if not identity.owner_id or identity.resource.backend != "postgresql":
            raise ConnectionNotFoundError("PostgreSQL connection was not found")
        with self.use(identity.owner_id, identity.profile_id) as resolved:
            # Waiting for the owner lock or resolving the credential can outlive
            # the grant. Recheck the original selection before binding a driver.
            selected.require_current(check())
            adapter = self.backends.for_target(resolved)
            require_operation(
                selected.product, operation, adapter.operations,
                managed=resolved.ownership == "schemii",
            )
            backend = self.backends.resolve(resolved, self._postgres)
            if not isinstance(backend, PostgresAdapter):
                raise BackendUnavailableError()
            if backend.identity != identity:
                raise TargetChangedError()

            def recheck() -> None:
                selected.require_current(check())

            with admission_scope(resolved, recheck):
                yield AuthorizedTarget(selected, operation, resolved, backend)
            # Discovery can wait on the gateway. Withhold its result if access
            # changed during the probe. Mutations have separate outcome rules.
            if operation in {TargetOperation.TEST_CONNECTION, TargetOperation.LIST_NAMESPACES}:
                recheck()

    def check_managed_operation(
        self, actor_id: str, connection_id: str, operation: TargetOperation,
        *, deadline: float | None = None, cancel: snapshot_reads.ReadCancellation | None = None,
    ) -> TargetBinding:
        """Provisioners can grant or test a pool login without product access."""
        if is_working_id(connection_id):
            with self.working.use_operation(
                actor_id, connection_id, operation, None, deadline=deadline, cancel=cancel,
            ) as working:
                if operation is TargetOperation.ASSIGN_ROLE:
                    working.backend.validate_grant()
                return working.binding
        if is_snapshot_id(connection_id):
            return self.snapshots.check_operation(
                actor_id, "admin", connection_id, operation, deadline=deadline, cancel=cancel,
            )
        self._require_admin(actor_id)
        profile = self.get_schemii_owned(connection_id)
        if (
            profile.id != connection_id
            or profile.owner_id != SCHEMII_CONNECTION_OWNER_ID
            or profile.ownership != "schemii"
        ):
            raise ConnectionNotFoundError("PostgreSQL connection was not found")
        return self.check_profile_operation(actor_id, "admin", profile, operation)

    @contextmanager
    def use_managed_test(
        self, actor_id: str, connection_id: str,
        *, deadline: float | None = None, cancel: snapshot_reads.ReadCancellation | None = None,
    ) -> Iterator[AuthorizedTarget | AuthorizedSnapshot | AuthorizedWorking]:
        operation = TargetOperation.TEST_CONNECTION
        if is_working_id(connection_id):
            with self.working.use_operation(
                actor_id, connection_id, operation, None, deadline=deadline, cancel=cancel,
            ) as working:
                yield working
            return
        if is_snapshot_id(connection_id):
            with self.snapshots.use_operation(
                actor_id, "admin", connection_id, operation, deadline=deadline, cancel=cancel,
            ) as snapshot:
                yield snapshot
            return
        with self.use_checked_operation(
            lambda: self.check_managed_operation(actor_id, connection_id, operation),
            operation,
        ) as target:
            yield target

    def deletion_impact(
        self,
        owner_id: str,
        connection_id: str,
    ) -> ConnectionDeletionImpact:
        """Describe the exact owner-scoped resources retaining a connection."""

        with self._lock_for(owner_id, connection_id):
            connection = self.get(owner_id, connection_id)
            dependencies = tuple(
                dependency
                for provider in self._dependency_providers
                for dependency in provider.dependencies_for_connection(
                    owner_id,
                    connection_id,
                )
            )
            return ConnectionDeletionImpact.build(
                connection.id,
                connection.revision,
                dependencies,
            )

    def create(
        self,
        owner_id: str,
        request: PostgresConnectionCreate,
        *, authorize: WriteCheck | None = None,
    ) -> PostgresConnectionProfile:
        if not isinstance(request, PostgresConnectionCreate):
            raise BackendUnavailableError()
        self._target_policy.validate(request)
        return self._repository.create(owner_id, request, authorize=authorize)

    def update(
        self,
        owner_id: str,
        connection_id: str,
        request: PostgresConnectionUpdate,
        *, authorize: WriteCheck | None = None,
    ) -> PostgresConnectionProfile:
        with self._lock_for(owner_id, connection_id):
            current = self.get(owner_id, connection_id)
            changes = request.model_dump(
                exclude_unset=True,
                exclude={"expected_revision", "password"},
            )
            target = PostgresConnectionMetadata.model_validate(
                {
                    **current.model_dump(
                        include={
                            "name",
                            "host",
                            "port",
                            "database",
                            "username",
                            "ssl_mode",
                            "connect_timeout",
                        }
                    ),
                    **changes,
                }
            )
            self._target_policy.validate(target)
            identity_fields = frozenset(
                field
                for field in ("host", "port", "database", "username")
                if getattr(current, field) != getattr(target, field)
            )
            if identity_fields:
                self._require_unused(owner_id, connection_id)
            return self._repository.update(owner_id, connection_id, request, authorize=authorize)

    @contextmanager
    def use(
        self,
        owner_id: str,
        connection_id: str,
    ) -> Iterator[ResolvedPostgresConnection]:
        """Keep legacy callers on a trusted, owner-scoped PostgreSQL target."""
        require_postgres_id(connection_id)
        with self._lock_for(owner_id, connection_id):
            resolved = self._repository.resolve(owner_id, connection_id)
            self.backends.for_target(resolved)
            if type(resolved) is not ResolvedPostgresConnection or resolved.backend != "postgresql":
                raise BackendUnavailableError()
            if (
                resolved.id != connection_id
                or (resolved.owner_id is None and owner_id == SCHEMII_CONNECTION_OWNER_ID)
                or resolved.owner_id not in (None, owner_id)
                or resolved.ownership != ownership_for_owner(owner_id)
            ):
                raise ConnectionNotFoundError("PostgreSQL connection was not found")
            self._target_policy.validate(resolved)
            yield resolved if resolved.owner_id else resolved.model_copy(update={"owner_id": owner_id})

    def _require_unused(self, owner_id: str, connection_id: str) -> None:
        dependencies = {
            provider.dependency_name: count
            for provider in self._dependency_providers
            if (count := provider.count_for_connection(owner_id, connection_id))
        }
        if dependencies:
            raise ConnectionInUseError(dependencies)

    def delete(
        self, owner_id: str, connection_id: str, expected_revision: int, *, authorize: WriteCheck | None = None,
    ) -> None:
        with self._lock_for(owner_id, connection_id):
            # Resolve first so a nonexistent connection reports not-found even
            # if a damaged product adapter contains an orphaned reference.
            self.get(owner_id, connection_id)
            self._require_unused(owner_id, connection_id)
            self._repository.delete(owner_id, connection_id, expected_revision, authorize=authorize)


@dataclass(frozen=True)
class LockedConnection:
    """Profile and cursor owned by the same metadata write transaction."""

    cursor: Any
    profile: PostgresConnectionProfile


class ProductConnectionAccess:
    """Resolve an actor's private or explicitly role-managed database identity.

    Resource owners remain the signed-in actor. Managed credentials remain with
    their original owner and are only resolved while the matching product grant
    is active. Callers persist ``profile.owner_id`` beside ``profile.id``.
    """

    def __init__(self, connections: ConnectionService, product: str) -> None:
        self._connections = connections
        self.product = product

    @property
    def snapshots(self) -> ManagedSnapshotService:
        if self.product != "schemii":
            raise ConnectionNotFoundError("Managed snapshot was not found")
        return self._connections.snapshots

    @property
    def requires_account(self) -> bool:
        auth = self._connections._auth
        return auth is not None and auth.enabled

    def _required_capabilities(self) -> tuple[str, ...]:
        access = f"{self.product}:access"
        return (access, "schemer:author") if self.product == "schemer" else (access,)

    def _authority(self, actor_id: str, authority: Any = None) -> Any | None:
        auth = self._connections._auth if authority is None else authority
        if auth is None or not auth.enabled:
            return None
        capabilities = set(auth.capabilities(actor_id))
        if not capabilities.issuperset(self._required_capabilities()):
            raise ConnectionNotFoundError("PostgreSQL connection was not found")
        return auth

    def get(self, actor_id: str, connection_id: str) -> PostgresConnectionProfile:
        require_postgres_id(connection_id)
        auth = self._authority(actor_id)
        try:
            profile = self._connections.get(actor_id, connection_id)
        except ConnectionNotFoundError:
            if auth is None:
                raise
            grant = auth.connection_access(actor_id, connection_id, self.product)
            if grant is None or grant["owner_id"] != SCHEMII_CONNECTION_OWNER_ID:
                raise
            owner_id = grant["owner_id"]
            profile = self._connections.get(owner_id, connection_id)
            if profile.ownership != "schemii" or profile.owner_id != owner_id:
                raise ConnectionNotFoundError("PostgreSQL connection was not found")
        else:
            owner_id = actor_id
            if profile.ownership != "user":
                raise ConnectionNotFoundError("PostgreSQL connection was not found")
        if profile.id != connection_id or (profile.owner_id or owner_id) != owner_id:
            raise ConnectionNotFoundError("PostgreSQL connection was not found")
        return profile.model_copy(update={"owner_id": owner_id})

    def _locked_profile(
        self, actor_id: str, connection_id: str, locked: LockedConnection,
    ) -> PostgresConnectionProfile:
        """Hold the current account and qualifying role through the caller's write."""
        profile = locked.profile
        auth = self._connections._auth
        if profile.id != connection_id:
            raise ConnectionNotFoundError("PostgreSQL connection was not found")
        if profile.ownership == "user" and profile.owner_id == actor_id:
            if auth is None or not auth.enabled or all(
                auth.lock_capability(locked.cursor, actor_id, capability)
                for capability in self._required_capabilities()
            ):
                return profile
        elif (
            profile.ownership == "schemii"
            and profile.owner_id == SCHEMII_CONNECTION_OWNER_ID
            and profile.owner_id != actor_id
            and auth is not None and auth.enabled
            and auth.lock_authoring_grant(locked.cursor, actor_id, connection_id, self.product)
        ):
            return profile
        raise ConnectionNotFoundError("PostgreSQL connection was not found")

    def check_operation(
        self, actor_id: str, connection_id: str, operation: TargetOperation,
        *, expected: TargetBinding | None = None, locked: LockedConnection | None = None,
        deadline: float | None = None, cancel: snapshot_reads.ReadCancellation | None = None,
    ) -> TargetBinding:
        """Recheck grants and identity, joining a PostgreSQL writer only for its own target."""
        if locked is not None:
            require_postgres_id(connection_id)
            if (
                type(locked.profile) is not PostgresConnectionProfile
                or locked.profile.backend != "postgresql"
            ):
                raise ConnectionNotFoundError("PostgreSQL connection was not found")
            if expected is not None and (
                expected.identity.resource.backend != "postgresql"
                or is_sqlite_id(expected.identity.profile_id)
            ):
                raise TargetChangedError()
            profile = self._locked_profile(actor_id, connection_id, locked)
        elif is_snapshot_id(connection_id):
            return self.snapshots.check_operation(
                actor_id, self.product, connection_id, operation, expected,
                deadline=deadline, cancel=cancel,
            )
        else:
            profile = self.get(actor_id, connection_id)
        return self._connections.check_profile_operation(
            actor_id, self.product, profile, operation, expected=expected,
        )

    @contextmanager
    def use_operation(
        self, actor_id: str, connection_id: str, operation: TargetOperation,
        *, expected: TargetBinding | None = None,
        deadline: float | None = None, cancel: snapshot_reads.ReadCancellation | None = None,
        check_access: Callable[[], None] | None = None,
    ) -> Iterator[AuthorizedTarget | AuthorizedSnapshot]:
        """Bind one operation, including any extra authority needed after waits.

        check_access must raise on denial and release metadata before returning.
        Recheck retained results separately via check_operation.
        """
        if is_snapshot_id(connection_id):
            with self.snapshots.use_operation(
                actor_id, self.product, connection_id, operation, expected,
                deadline=deadline, cancel=cancel, check_access=check_access,
            ) as snapshot:
                yield snapshot
            return

        def check() -> TargetBinding:
            binding = self.check_operation(actor_id, connection_id, operation, expected=expected)
            if check_access is not None:
                check_access()
            return binding

        with self._connections.use_checked_operation(check, operation) as target:
            yield target

    def list(self, actor_id: str) -> list[PostgresConnectionProfile]:
        auth = self._authority(actor_id)
        return self._listed_profiles(actor_id, auth, self._connections._repository)

    def list_from_snapshot(
        self, actor_id: str, authority: Any, metadata: ConnectionMetadataSnapshot,
    ) -> builtins.list[PostgresConnectionProfile]:
        """Use the same product visibility policy with fresh detached metadata."""
        return self._listed_profiles(actor_id, self._authority(actor_id, authority), metadata)

    def _listed_profiles(
        self, actor_id: str, auth: Any, metadata: ConnectionRepository | ConnectionMetadataSnapshot,
    ) -> builtins.list[PostgresConnectionProfile]:
        managed_ids = auth.authorized_connection_ids(actor_id, self.product) if auth is not None else set()
        rows = metadata.list_for_picker(actor_id, managed_ids) if managed_ids else metadata.list(actor_id)
        profiles: dict[str, PostgresConnectionProfile] = {}
        for profile in rows:
            if profile.ownership == "user" and profile.owner_id in (None, actor_id):
                # Match get(): the actor's private profile wins regardless of row order.
                profiles[profile.id] = profile.model_copy(update={"owner_id": actor_id})
            elif (
                profile.ownership == "schemii"
                and profile.owner_id == SCHEMII_CONNECTION_OWNER_ID
                and profile.id in managed_ids
            ):
                profiles.setdefault(profile.id, profile)
        return sorted(profiles.values(), key=lambda item: (item.name.casefold(), item.id))

    @contextmanager
    def use(
        self, actor_id: str, connection_id: str
    ) -> Iterator[ResolvedPostgresConnection]:
        selected = self.get(actor_id, connection_id)
        owner_id = selected.owner_id or actor_id
        identity = self._connections.target_identity(selected)
        with self._connections.use(owner_id, connection_id) as resolved:
            # The wait for this owner's lock can outlive the grant or profile.
            # Re-read metadata only. Never acquire a second owner's use lock.
            current = self.get(actor_id, connection_id)
            adapter = self._connections.backends.for_target(resolved)
            if (
                self._connections.target_identity(current) != identity
                or adapter.identity_for(resolved) != identity
            ):
                raise ConnectionNotFoundError("PostgreSQL connection was not found")
            yield resolved


class ConnectionMetadataSnapshot:
    """Request-local owner-fenced profiles, without credential or mutation APIs."""

    def __init__(self, profiles: list[PostgresConnectionProfile]) -> None:
        self._owners: dict[str, dict[str, PostgresConnectionProfile]] = {}
        for profile in profiles:
            self._owners.setdefault(profile.owner_id or '', {})[profile.id] = profile

    def list(self, owner_id: str) -> list[PostgresConnectionProfile]:
        return list(self._owners.get(owner_id, {}).values())

    def list_for_picker(
        self, actor_id: str, managed_ids: set[str],
    ) -> builtins.list[PostgresConnectionProfile]:
        pool = self._owners.get(SCHEMII_CONNECTION_OWNER_ID, {})
        return self.list(actor_id) + [pool[key].model_copy() for key in managed_ids if key in pool]

    def get(self, owner_id: str, connection_id: str) -> PostgresConnectionProfile:
        try:
            return self._owners[owner_id][connection_id]
        except KeyError as error:
            raise ConnectionNotFoundError('PostgreSQL connection was not found') from error
