"""Coordinated lifecycle for connections and product-owned references."""

from __future__ import annotations

import builtins
import threading
from collections.abc import Callable
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from time import monotonic
from typing import TYPE_CHECKING, Any, Iterator, Protocol, runtime_checkable

from schemii.common.backends import (
    BackendRegistry,
    BackendUnavailableError,
    TargetBackend,
    TargetIdentity,
)
from schemii.common.postgres.admission import admission_scope
from schemii.common.sqlite import reader as snapshot_reads
from schemii.common.sqlite.snapshots import SnapshotInfo, SnapshotRegistry

from .dependencies import ConnectionDeletionImpact, ConnectionDependentResource
from .models import (
    ManagedSnapshotMetadata,
    ManagedSnapshotProfile,
    PostgresConnectionCreate,
    PostgresConnectionMetadata,
    PostgresConnectionProfile,
    PostgresConnectionUpdate,
    ResolvedManagedSnapshot,
    ResolvedPostgresConnection,
    SCHEMII_CONNECTION_OWNER_ID,
    ownership_for_owner,
)
from .operations import (
    AuthorizedSnapshot,
    AuthorizedTarget,
    TargetBinding,
    TargetChangedError,
    TargetOperation,
    require_operation,
)
from .policy import AllowAllConnectionTargetPolicy, ConnectionTargetForbiddenError, ConnectionTargetPolicy
from .snapshots import (
    authorized_snapshot,
    available_generations,
    is_snapshot_id,
    require_current_file,
    require_postgres_id,
    snapshot_binding,
)
from .store import (
    ConnectionConflictError,
    ConnectionInUseError,
    ConnectionMutationGuard,
    WriteCheck,
    ConnectionMutationGuardRegistrar,
    ConnectionMutationOperation,
    ConnectionRepository,
    ConnectionNotFoundError,
    ManagedSnapshotRepository,
)

if TYPE_CHECKING:
    from schemii.common.postgres.gateway import PostgresGateway


@contextmanager
def _snapshot_write_lock(lock, budget: snapshot_reads.ReadBudget, wait: float) -> Iterator[None]:
    """Allow brief handoffs, never queue a snapshot writer behind long target work."""
    budget.check()
    remaining = max(0.0, budget.deadline - monotonic())
    if not lock.acquire(timeout=min(wait, remaining)):
        budget.check()
        raise snapshot_reads.SnapshotReadError("snapshot_busy")
    try:
        budget.check()
        yield
    finally:
        lock.release()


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
        target_policy: ConnectionTargetPolicy | None = None,
        snapshot_registry: SnapshotRegistry | None = None,
    ) -> None:
        # The gateway package itself imports connection models during startup.
        from schemii.common.postgres.adapter import PostgresAdapter

        factories: dict[str, type[TargetBackend]] = {"postgresql": PostgresAdapter}
        self._snapshot_registry = snapshot_registry
        self._snapshot_reader = None
        if snapshot_registry is not None:
            from schemii.common.sqlite.adapter import SQLiteAdapter

            if not isinstance(snapshot_registry, SnapshotRegistry) or not isinstance(
                repository, ManagedSnapshotRepository
            ):
                raise BackendUnavailableError()
            self._snapshot_reader = snapshot_reads.SnapshotReader(snapshot_registry)
            factories["sqlite"] = SQLiteAdapter
        self.backends = BackendRegistry(factories)
        self._repository = repository
        self._dependency_providers = dependency_providers
        self._target_policy = target_policy or AllowAllConnectionTargetPolicy()
        self._locks = tuple(threading.RLock() for _ in range(64))
        self._snapshot_grants = threading.RLock()
        self._auth: Any | None = None
        if isinstance(repository, ConnectionMutationGuardRegistrar):
            repository.set_mutation_guard(self._transactional_guard())

    def register_dependency_provider(self, provider: ConnectionDependencyProvider) -> None:
        """Attach a composed service's dependency guard before serving requests."""
        self._dependency_providers = tuple(
            current for current in self._dependency_providers
            if current.dependency_name != provider.dependency_name
        ) + (provider,)

    def set_authority(self, auth: Any) -> None:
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

    @contextmanager
    def _snapshot_writer(
        self, actor_id: str, budget: snapshot_reads.ReadBudget,
    ) -> Iterator[WriteCheck]:
        self._require_admin(actor_id)
        budget.check()
        with ExitStack() as locks:
            def authorize(cursor: Any | None) -> None:
                budget.check()
                # Acquire in repository -> account order. PostgreSQL holds the
                # membership through commit. In memory, hold it through publication.
                if cursor is None and self._auth is not None:
                    locks.enter_context(_snapshot_write_lock(self._auth.store.lock, budget, wait=0.25))
                self._require_admin(actor_id, cursor=cursor)

            yield authorize

    def _snapshot_store(self) -> ManagedSnapshotRepository:
        if not isinstance(self._repository, ManagedSnapshotRepository):
            raise BackendUnavailableError()
        return self._repository

    def _registry(self) -> SnapshotRegistry:
        if self._snapshot_registry is None:
            raise BackendUnavailableError()
        return self._snapshot_registry

    def list_available_snapshots(
        self, actor_id: str, *,
        deadline: float | None = None, cancel: snapshot_reads.ReadCancellation | None = None,
    ) -> tuple[SnapshotInfo, ...]:
        budget = snapshot_reads.ReadBudget.start(deadline, cancel)
        self._require_admin(actor_id)
        available = self._registry().list_snapshots(deadline=budget.deadline, check=budget.check)
        self._require_admin(actor_id)
        budget.check()
        return available

    def refresh_snapshots(self, actor_id: str) -> None:
        self._require_admin(actor_id)
        self._registry().refresh()

    def list_managed_snapshots(
        self, actor_id: str, *,
        deadline: float | None = None, cancel: snapshot_reads.ReadCancellation | None = None,
    ) -> builtins.list[ManagedSnapshotProfile]:
        """Retired registrations remain visible to the administrator for removal."""
        budget = snapshot_reads.ReadBudget.start(deadline, cancel)
        self._require_admin(actor_id)
        budget.check()
        profiles = self._snapshot_store().list_snapshots()
        budget.check()
        self._require_admin(actor_id)
        budget.check()
        return profiles

    def register_snapshot(
        self, actor_id: str, snapshot_id: str, generation: int,
        *, deadline: float | None = None, cancel: snapshot_reads.ReadCancellation | None = None,
    ) -> ManagedSnapshotProfile:
        budget = snapshot_reads.ReadBudget.start(deadline, cancel)
        self._require_admin(actor_id)
        registry = self._registry()
        with budget.admit(actor_id, snapshot_id):
            info = registry.validate(
                snapshot_id, generation, deadline=budget.deadline, check=budget.check,
            )
            budget.check()
            digest = registry.fingerprint(
                snapshot_id, generation, deadline=budget.deadline, check=budget.check,
            )
        request = ManagedSnapshotMetadata(
            backend="sqlite", profile_version=1, name=info.label,
            snapshot_id=info.snapshot_id, generation=info.generation,
        )
        with self._snapshot_writer(actor_id, budget) as authorize:
            return self._snapshot_store().create_snapshot(
                request, sha256=digest, check=budget.check, authorize=authorize,
            )

    @contextmanager
    def snapshot_grant_guard(
        self, *, deadline: float | None = None, cancel: snapshot_reads.ReadCancellation | None = None,
    ) -> Iterator[snapshot_reads.ReadBudget]:
        """Serialize snapshot assignment (validation through write) with deletion.

        Take this before any profile or account lock. Durable stores still use
        their own transaction guards and foreign keys across processes.
        """
        budget = snapshot_reads.ReadBudget.start(deadline, cancel)
        with _snapshot_write_lock(self._snapshot_grants, budget, wait=0.5):
            yield budget

    def delete_snapshot(
        self, actor_id: str, connection_id: str, expected_revision: int,
        *, deadline: float | None = None, cancel: snapshot_reads.ReadCancellation | None = None,
    ) -> None:
        """Delete metadata only. Never require access to a retired source file."""
        with (
            self.snapshot_grant_guard(deadline=deadline, cancel=cancel) as budget,
            # Release the global guard before unrelated waiters exhaust their handoff.
            _snapshot_write_lock(
                self._lock_for(SCHEMII_CONNECTION_OWNER_ID, connection_id), budget, wait=0.25,
            ),
        ):
            self._require_admin(actor_id)
            budget.check()
            store = self._snapshot_store()
            profile = store.get_snapshot(connection_id)
            budget.check()
            if profile.revision != expected_revision:
                raise ConnectionConflictError(profile.revision)
            self._require_unused(SCHEMII_CONNECTION_OWNER_ID, connection_id)
            budget.check()
            with self._snapshot_writer(actor_id, budget) as authorize:
                store.delete_snapshot(
                    connection_id, expected_revision, check=budget.check, authorize=authorize,
                )

    def get(self, owner_id: str, connection_id: str) -> PostgresConnectionProfile:
        require_postgres_id(connection_id)
        return self._repository.get(owner_id, connection_id)

    def target_identity(
        self, profile: PostgresConnectionProfile | ManagedSnapshotProfile,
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
        gateway: PostgresGateway,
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
            backend = self.backends.resolve(resolved, gateway)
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
        if is_snapshot_id(connection_id):
            if operation is TargetOperation.ASSIGN_ROLE:
                with self._use_snapshot(
                    actor_id, "admin", connection_id, operation, deadline=deadline, cancel=cancel,
                ) as snapshot:
                    snapshot.backend.validate_grant()
                    return snapshot.binding
            return self._check_snapshot(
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

    def _authorize_snapshot(self, actor_id: str, product: str, connection_id: str) -> None:
        if product == "admin":
            self._require_admin(actor_id)
            return
        auth = self._auth
        if product == "schemii" and auth is not None and auth.enabled:
            # This lookup requires an enabled account, product access and
            # allow_authoring on the same role. No personal-owner fallback.
            grant = auth.connection_access(actor_id, connection_id, product)
            if (
                grant is not None
                and grant["owner_id"] == SCHEMII_CONNECTION_OWNER_ID
                and grant["connection_id"] == connection_id
            ):
                return
        raise ConnectionNotFoundError("Managed snapshot was not found")

    def _select_snapshot(
        self, actor_id: str, product: str, connection_id: str, operation: TargetOperation,
        expected: TargetBinding | None,
    ) -> tuple[TargetBinding, ResolvedManagedSnapshot]:
        # Snapshot resolution reads only immutable metadata. Do not query the
        # same row twice or route through a PostgreSQL credential lookup.
        resolved = self._snapshot_store().resolve_snapshot(connection_id)
        adapter = self.backends.for_target(resolved)
        if type(resolved) is not ResolvedManagedSnapshot or resolved.id != connection_id:
            raise ConnectionNotFoundError("Managed snapshot was not found")
        require_operation(product, operation, adapter.operations, managed=True)
        binding = TargetBinding(actor_id, product, adapter.identity_for(resolved))
        if expected is not None:
            expected.require_current(binding)
        return binding, resolved

    def _check_snapshot(
        self, actor_id: str, product: str, connection_id: str, operation: TargetOperation,
        expected: TargetBinding | None = None,
        *, deadline: float | None, cancel: snapshot_reads.ReadCancellation | None,
    ) -> TargetBinding:
        budget = snapshot_reads.ReadBudget.start(deadline, cancel)
        self._authorize_snapshot(actor_id, product, connection_id)
        budget.check()
        binding, target = self._select_snapshot(
            actor_id, product, connection_id, operation, expected,
        )
        require_current_file(self._registry(), target, actor_id, budget)
        self._authorize_snapshot(actor_id, product, connection_id)
        budget.check()
        return binding

    @contextmanager
    def _use_snapshot(
        self, actor_id: str, product: str, connection_id: str, operation: TargetOperation,
        expected: TargetBinding | None = None,
        *, deadline: float | None, cancel: snapshot_reads.ReadCancellation | None,
        check_access: Callable[[], None] | None = None,
    ) -> Iterator[AuthorizedSnapshot]:
        budget = snapshot_reads.ReadBudget.start(deadline, cancel)

        def select() -> tuple[TargetBinding, ResolvedManagedSnapshot]:
            budget.check()
            result = self._select_snapshot(actor_id, product, connection_id, operation, expected)
            if check_access is not None:
                budget.check()
                check_access()
            # The metadata read itself can outlive a grant. Check it last,
            # including on the reader's final call immediately before delivery.
            budget.check()
            self._authorize_snapshot(actor_id, product, connection_id)
            budget.check()
            return result

        self._authorize_snapshot(actor_id, product, connection_id)
        budget.check()
        lock = self._lock_for(SCHEMII_CONNECTION_OWNER_ID, connection_id)
        # Another target on the same stripe can hold this lock indefinitely.
        # Discovery must not queue behind it or outlive its worker budget.
        if not lock.acquire(blocking=False):
            raise snapshot_reads.SnapshotReadError("snapshot_busy")
        try:
            if self._snapshot_reader is None:
                raise BackendUnavailableError()
            with authorized_snapshot(
                self.backends, self._registry(), self._snapshot_reader, operation, select, budget,
            ) as snapshot:
                yield snapshot
        finally:
            lock.release()

    @contextmanager
    def use_managed_test(
        self, actor_id: str, connection_id: str, gateway: PostgresGateway,
        *, deadline: float | None = None, cancel: snapshot_reads.ReadCancellation | None = None,
    ) -> Iterator[AuthorizedTarget | AuthorizedSnapshot]:
        operation = TargetOperation.TEST_CONNECTION
        if is_snapshot_id(connection_id):
            with self._use_snapshot(
                actor_id, "admin", connection_id, operation, deadline=deadline, cancel=cancel,
            ) as snapshot:
                yield snapshot
            return
        with self.use_checked_operation(
            lambda: self.check_managed_operation(actor_id, connection_id, operation),
            operation,
            gateway,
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
                or is_snapshot_id(expected.identity.profile_id)
            ):
                raise TargetChangedError()
            profile = self._locked_profile(actor_id, connection_id, locked)
        elif is_snapshot_id(connection_id):
            return self._connections._check_snapshot(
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
        gateway: PostgresGateway, *, expected: TargetBinding | None = None,
        deadline: float | None = None, cancel: snapshot_reads.ReadCancellation | None = None,
        check_access: Callable[[], None] | None = None,
    ) -> Iterator[AuthorizedTarget | AuthorizedSnapshot]:
        """Bind one operation, including any extra authority needed after waits.

        check_access must raise on denial and release metadata before returning.
        Recheck retained results separately via check_operation.
        """
        if is_snapshot_id(connection_id):
            with self._connections._use_snapshot(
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

        with self._connections.use_checked_operation(check, operation, gateway) as target:
            yield target

    def list(self, actor_id: str) -> list[PostgresConnectionProfile]:
        auth = self._authority(actor_id)
        return self._listed_profiles(actor_id, auth, self._connections._repository)

    def list_snapshots(
        self, actor_id: str, *,
        deadline: float | None = None, cancel: snapshot_reads.ReadCancellation | None = None,
    ) -> builtins.list[ManagedSnapshotProfile]:
        """Granted metadata only. An inventory item never authorizes execution."""
        budget = snapshot_reads.ReadBudget.start(deadline, cancel)
        auth = self._connections._auth
        if (
            self.product != "schemii" or auth is None or not auth.enabled
            or self._connections._snapshot_registry is None
        ):
            return []
        profiles = self._connections._snapshot_store().list_snapshots()
        budget.check()
        visible = auth.authorized_connection_ids(actor_id, self.product)
        budget.check()
        return [profile for profile in profiles if profile.id in visible]

    def snapshot_workspace_inventory(
        self, actor_id: str,
    ) -> tuple[bool, builtins.list[ManagedSnapshotProfile], set[TargetBinding]]:
        """Separate live picker entries from grants that still cover saved work."""
        auth = self._connections._auth
        if self.product != "schemii" or auth is None or not auth.enabled:
            raise ConnectionNotFoundError("Managed snapshot was not found")
        registry = self._connections._snapshot_registry
        if registry is None:
            profiles = self._connections._snapshot_store().list_snapshots()
            live: set[tuple[str, int]] = set()
        else:
            # Do not touch the mount for accounts without a snapshot grant.
            profiles = self.list_snapshots(actor_id)
            if not profiles:
                return True, [], set()
            live = available_generations(registry)
        # Recheck the whole owner index after waiting for the registry.
        visible = auth.authorized_connection_ids(actor_id, self.product)
        granted = [profile for profile in profiles if profile.id in visible]
        return (
            registry is not None,
            [p for p in granted if (p.snapshot_id, p.generation) in live],
            {snapshot_binding(actor_id, p) for p in granted},
        )

    def snapshot_workspace_profile(
        self, actor_id: str, connection_id: str, *, expected: TargetBinding | None = None,
    ) -> tuple[TargetBinding, str]:
        """Authorize saved metadata only. New selections require live support.

        The caller supplies the signed-in actor separately from the saved
        binding. This cannot authorize a file read or return a credential.
        """
        if self.product != "schemii" or not is_snapshot_id(connection_id):
            raise ConnectionNotFoundError("Managed snapshot was not found")
        service = self._connections
        service._authorize_snapshot(actor_id, self.product, connection_id)
        if expected is None:
            service._registry()
        profile = service._snapshot_store().get_snapshot(connection_id)
        service._authorize_snapshot(actor_id, self.product, connection_id)
        binding = snapshot_binding(actor_id, profile)
        if profile.id != connection_id:
            raise TargetChangedError()
        if expected is not None:
            expected.require_current(binding)
        return binding, profile.name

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
