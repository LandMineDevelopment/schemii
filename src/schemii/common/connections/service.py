"""Coordinated lifecycle for connections and product-owned references."""

from __future__ import annotations

import builtins
import threading
from collections.abc import Callable
from contextlib import AbstractContextManager
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Protocol, runtime_checkable

from schemii.common.backends import BackendUnavailableError, TargetIdentity
from schemii.common.backends.budgets import ReadCancellation
from schemii.common.backends.registry import BackendRegistry

from .access import ProfileLock, checked_decision, open_operation
from .dependencies import ConnectionDeletionImpact, ConnectionDependentResource
from .models import (
    SCHEMII_CONNECTION_OWNER_ID,
    ConnectionProfile,
    ManagedFileProfile,
    ManagedSnapshotProfile,
    ManagedWorkingProfile,
    PostgresConnectionCreate,
    PostgresConnectionMetadata,
    PostgresConnectionProfile,
    PostgresConnectionUpdate,
    is_file_id,
    ownership_for_owner,
)
from .operations import (
    AuthorizedTarget,
    TargetBinding,
    TargetOperation,
    TargetPermissions,
    file_permitted,
    require_operation,
)
from .permissions import ProductConnectionAccess
from .policy import (
    AllowAllConnectionTargetPolicy,
    ConnectionTargetForbiddenError,
    ConnectionTargetPolicy,
)
from .snapshots import ManagedFileService
from .store import (
    ConnectionInUseError,
    ConnectionMutationGuard,
    ConnectionMutationGuardRegistrar,
    ConnectionMutationOperation,
    ConnectionNotFoundError,
    ConnectionRepository,
    WriteCheck,
)
from .working import ManagedWorkingService

if TYPE_CHECKING:
    from .directory import Directory
    from schemii.common.metadata.custody import Custodian
    from schemii.common.metadata.permits import PermitLedger
    from schemii.common.auth.service import AuthService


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
        backends: BackendRegistry,
        target_policy: ConnectionTargetPolicy | None = None,
        permits: PermitLedger | None = None,
        custodians: tuple[Custodian, ...] = (),
    ) -> None:
        self.directory: Directory | None = None
        self.backends = backends
        self.permits = permits
        self.custodians = custodians
        self._repository = repository
        self._dependency_providers = dependency_providers
        self._target_policy = target_policy or AllowAllConnectionTargetPolicy()
        self._locks = tuple(ProfileLock() for _ in range(64))
        self._auth: AuthService | None = None
        self._grants = threading.RLock()
        self.snapshots = ManagedFileService(ManagedSnapshotProfile, **self._file_services())
        self.working = ManagedWorkingService(ManagedWorkingProfile, **self._file_services())
        if isinstance(repository, ConnectionMutationGuardRegistrar):
            repository.set_mutation_guard(self._transactional_guard())

    def _file_services(self) -> dict:
        return dict(
            repository=self._repository, backends=self.backends, grants=self._grants,
            authority=lambda: self._auth, require_admin=self._require_admin,
            lock_for=self._lock_for, require_unused=self._require_unused,
        )

    def managed_files(self, backend: str) -> ManagedFileService:
        if not self.backends.registered(backend, ManagedFileProfile, 1):
            raise BackendUnavailableError()
        return ManagedFileService(ManagedFileProfile, backend=backend, **self._file_services())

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
        if product not in {"schemii", "schemoo", "schemer", "admin"}:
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

    def _lock_for(self, owner_id: str, connection_id: str) -> ProfileLock:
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
        profile = self.get(SCHEMII_CONNECTION_OWNER_ID, connection_id)
        if type(profile) is not PostgresConnectionProfile:
            raise ConnectionNotFoundError("PostgreSQL connection was not found")
        return profile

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

    def get(self, owner_id: str, connection_id: str) -> ConnectionProfile:
        if is_file_id(connection_id) and owner_id != SCHEMII_CONNECTION_OWNER_ID:
            raise ConnectionNotFoundError("Connection was not found")
        profile = self._repository.get(owner_id, connection_id)
        self.backends.saved_registration(profile)
        if (
            profile.id != connection_id or profile.ownership != ownership_for_owner(owner_id)
            or profile.owner_id not in (None, owner_id)
        ):
            raise ConnectionNotFoundError("Connection was not found")
        return profile

    def target_identity(self, profile: ConnectionProfile) -> TargetIdentity:
        """Compare visible metadata without opening a target or a credential."""
        provider = (self.backends.saved_registration(profile) if self.directory
                    else self.backends.for_profile(profile))
        if isinstance(profile, PostgresConnectionProfile):
            self._target_policy.validate(profile)
        return provider.identity_for(profile)

    def check_profile_operation(
        self, actor_id: str, product: str, profile: ConnectionProfile, operation: TargetOperation,
        *, expected: TargetBinding | None = None, grant: dict | None = None,
        report_only: bool = False, also: tuple[TargetOperation, ...] = (),
    ) -> TargetBinding:
        """Check a scoped projection without checking out another metadata connection."""
        provider = (self.backends.saved_registration(profile) if self.directory
                    else self.backends.for_profile(profile))
        supported = provider.placement.operations if self.directory else provider.operations
        operations = (operation, *also)
        for item in operations:
            require_operation(product, item, supported, managed=profile.ownership == "schemii")
        if report_only and (
            product != "schemer" or TargetOperation.TEST_CONNECTION in operations
            or TargetOperation.LIST_NAMESPACES in operations
        ):
            raise ConnectionNotFoundError("Connection was not found")
        if isinstance(profile, PostgresConnectionProfile):
            self._target_policy.validate(profile)
        else:
            permissions = TargetPermissions.from_grant(profile.id, grant, report_only=report_only)
            if not file_permitted(product, profile.id, operations, permissions):
                raise ConnectionNotFoundError("Connection was not found")
            if report_only and (
                TargetOperation.REPORT_READ not in operations or TargetOperation.AI_READ in operations
                or (TargetOperation.REPORT_EXPORT in operations and (not grant or grant.get("can_export") is not True))
            ):
                raise ConnectionNotFoundError("Connection was not found")
        binding = TargetBinding(actor_id, product, provider.identity_for(profile))
        revision = grant.get("grant_revision", 0) if grant else 0
        return binding.for_operation(operation, revision, expected)

    def use_checked_operation(
        self, check: Callable[[], TargetBinding | tuple[TargetBinding, TargetPermissions]],
        operation: TargetOperation, *,
        deadline: float | None = None, cancel: ReadCancellation | None = None,
    ) -> AbstractContextManager[AuthorizedTarget]:
        """A report or approved action supplies its own complete fresh grant check."""
        return open_operation(
            self, operation, lambda _: checked_decision(self, check(), operation),
            deadline=deadline, cancel=cancel,
        )

    def check_managed_operation(
        self, actor_id: str, connection_id: str, operation: TargetOperation,
        *, deadline: float | None = None, cancel: ReadCancellation | None = None,
    ) -> TargetBinding:
        """Grant saved metadata without resolving credentials. Files also need a live probe."""
        access = self.for_product("admin")
        if self.directory and operation is TargetOperation.ASSIGN_ROLE and is_file_id(connection_id):
            return self.directory.verified_grant(actor_id, connection_id)
        if operation is TargetOperation.ASSIGN_ROLE and not is_file_id(connection_id):
            return access.check_operation(
                actor_id, connection_id, operation, deadline=deadline, cancel=cancel,
            )
        with access.use_operation(
            actor_id, connection_id, operation, deadline=deadline, cancel=cancel,
        ) as use:
            if operation is TargetOperation.ASSIGN_ROLE:
                use.adapter.validate_grant()
            return use.binding

    def use_managed_test(
        self, actor_id: str, connection_id: str,
        *, deadline: float | None = None, cancel: ReadCancellation | None = None,
    ) -> AbstractContextManager[AuthorizedTarget]:
        return self.for_product("admin").use_operation(
            actor_id, connection_id, TargetOperation.TEST_CONNECTION, deadline=deadline, cancel=cancel,
        )

    def deletion_impact(
        self,
        owner_id: str,
        connection_id: str,
    ) -> ConnectionDeletionImpact:
        """Describe the exact owner-scoped resources retaining a connection."""

        with self._lock_for(owner_id, connection_id).lock:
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
        with self._lock_for(owner_id, connection_id).mutation(connection_id):
            current = self.get(owner_id, connection_id)
            if type(current) is not PostgresConnectionProfile:
                raise ConnectionNotFoundError("PostgreSQL connection was not found")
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
        with self._lock_for(owner_id, connection_id).mutation(connection_id):
            # Resolve first so a nonexistent connection reports not-found even
            # if a damaged product adapter contains an orphaned reference.
            if type(self.get(owner_id, connection_id)) is not PostgresConnectionProfile:
                raise ConnectionNotFoundError("PostgreSQL connection was not found")
            self._require_unused(owner_id, connection_id)
            self._repository.delete(owner_id, connection_id, expected_revision, authorize=authorize)


@dataclass(frozen=True)
class LockedConnection:
    """Profile and cursor owned by the same metadata write transaction."""

    cursor: Any
    profile: ConnectionProfile


class ConnectionMetadataSnapshot:
    """Request-local owner-fenced profiles, without credential or mutation APIs."""

    def __init__(self, profiles: list[ConnectionProfile]) -> None:
        self._owners: dict[str, dict[str, ConnectionProfile]] = {}
        for profile in profiles:
            self._owners.setdefault(profile.owner_id or '', {})[profile.id] = profile

    def list(self, owner_id: str) -> list[ConnectionProfile]:
        return list(self._owners.get(owner_id, {}).values())

    def list_for_picker(
        self, actor_id: str, managed_ids: set[str],
    ) -> builtins.list[ConnectionProfile]:
        pool = self._owners.get(SCHEMII_CONNECTION_OWNER_ID, {})
        return self.list(actor_id) + [pool[key].model_copy() for key in managed_ids if key in pool]

    def get(self, owner_id: str, connection_id: str) -> ConnectionProfile:
        try:
            return self._owners[owner_id][connection_id]
        except KeyError as error:
            raise ConnectionNotFoundError('PostgreSQL connection was not found') from error
