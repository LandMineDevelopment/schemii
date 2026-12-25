"""Coordinated lifecycle for connections and product-owned references."""

from __future__ import annotations

import builtins
import threading
from collections.abc import Callable
from contextlib import AbstractContextManager
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Protocol, runtime_checkable

from schemii.common.auth.sessions import WriteSession
from schemii.common.backends import BackendUnavailableError, TargetIdentity
from schemii.common.backends.budgets import ReadBudget, ReadCancellation
from schemii.common.backends.registry import BackendRegistry

from .access import Decision, ProfileLock, check_admission, open_operation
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
    ResolvedWorkingCopy,
    is_file_id,
    is_sqlite_id,
    is_working_id,
)
from .operations import (
    AuthorizedTarget,
    TargetBinding,
    TargetChangedError,
    TargetOperation,
    TargetPermissions,
    require_operation,
)
from .policy import (
    AllowAllConnectionTargetPolicy,
    ConnectionTargetForbiddenError,
    ConnectionTargetPolicy,
)
from .snapshots import ManagedFileService, ManagedSnapshotService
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
    ) -> None:
        self.backends = backends
        self._repository = repository
        self._dependency_providers = dependency_providers
        self._target_policy = target_policy or AllowAllConnectionTargetPolicy()
        self._locks = tuple(ProfileLock() for _ in range(64))
        self._auth: AuthService | None = None
        self._grants = threading.RLock()
        self.snapshots = ManagedSnapshotService(ManagedSnapshotProfile, **self._file_services())
        self.working = ManagedWorkingService(ManagedWorkingProfile, **self._file_services())
        if isinstance(repository, ConnectionMutationGuardRegistrar):
            repository.set_mutation_guard(self._transactional_guard())

    def _file_services(self) -> dict:
        return dict(
            repository=self._repository, backends=self.backends, grants=self._grants,
            authority=lambda: self._auth, require_admin=self._require_admin,
            lock_for=lambda owner, key: self._lock_for(owner, key).lock, require_unused=self._require_unused,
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
        if is_sqlite_id(connection_id):
            raise ConnectionNotFoundError("PostgreSQL connection was not found")
        profile = self._repository.get(owner_id, connection_id)
        if not isinstance(profile, ConnectionProfile) or not self.backends.registered(
            profile.backend, type(profile), profile.profile_version,
        ):
            raise BackendUnavailableError()
        return profile

    def target_identity(self, profile: ConnectionProfile) -> TargetIdentity:
        """Compare visible metadata without opening a target or a credential."""
        provider = self.backends.for_profile(profile)
        if isinstance(profile, PostgresConnectionProfile):
            self._target_policy.validate(profile)
        return provider.identity_for(profile)

    def check_profile_operation(
        self, actor_id: str, product: str, profile: ConnectionProfile, operation: TargetOperation,
        *, expected: TargetBinding | None = None,
    ) -> TargetBinding:
        """Only after the caller's product, admin or report grant check."""
        if not isinstance(profile, ConnectionProfile):
            raise BackendUnavailableError()
        provider = self.backends.for_profile(profile)
        require_operation(product, operation, provider.operations, managed=profile.ownership == "schemii")
        if isinstance(profile, PostgresConnectionProfile):
            self._target_policy.validate(profile)
        binding = TargetBinding(actor_id, product, provider.identity_for(profile))
        if expected is not None:
            expected.require_current(binding)
        return binding

    def use_checked_operation(
        self, check: Callable[[], TargetBinding], operation: TargetOperation, *,
        deadline: float | None = None, cancel: ReadCancellation | None = None,
    ) -> AbstractContextManager[AuthorizedTarget]:
        """A report or approved action supplies its own complete fresh grant check."""
        def decide() -> Decision:
            binding = check()
            if is_sqlite_id(binding.identity.profile_id):
                # Neither snapshot nor writer access can delegate session authority.
                raise ConnectionNotFoundError("Connection was not found")
            return Decision(binding)

        return open_operation(self, operation, decide, deadline=deadline, cancel=cancel)

    def check_managed_operation(
        self, actor_id: str, connection_id: str, operation: TargetOperation,
        *, deadline: float | None = None, cancel: ReadCancellation | None = None,
    ) -> TargetBinding:
        """Grant saved metadata without resolving credentials. Files also need a live probe."""
        access = ProductConnectionAccess(self, "admin")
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
        return ProductConnectionAccess(self, "admin").use_operation(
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
        if not auth.has_capabilities(actor_id, self._required_capabilities()):
            raise ConnectionNotFoundError("PostgreSQL connection was not found")
        return auth

    def get(self, actor_id: str, connection_id: str) -> ConnectionProfile:
        if is_sqlite_id(connection_id):
            raise ConnectionNotFoundError("PostgreSQL connection was not found")
        if self.product == "admin":
            self._connections._require_admin(actor_id)
            profile = self._connections.get(SCHEMII_CONNECTION_OWNER_ID, connection_id)
            self._connections._require_admin(actor_id)
            if profile.id != connection_id or profile.owner_id != SCHEMII_CONNECTION_OWNER_ID:
                raise ConnectionNotFoundError("Connection was not found")
            return profile
        try:
            profile = self._connections.get(actor_id, connection_id)
        except ConnectionNotFoundError:
            auth = self._connections._auth
            if auth is None or not auth.enabled:
                raise
            # Recheck after metadata lookup. A grant can change while a
            # connection waits on the repository, even in the same request.
            owner_id = SCHEMII_CONNECTION_OWNER_ID
            profile = self._connections.get(owner_id, connection_id)
            grant = auth.connection_access(actor_id, connection_id, self.product)
            if not grant or grant["owner_id"] != owner_id or grant["connection_id"] != connection_id:
                raise
            if profile.ownership != "schemii" or profile.owner_id != owner_id:
                raise ConnectionNotFoundError("PostgreSQL connection was not found")
        else:
            self._authority(actor_id)
            owner_id = actor_id
            if profile.ownership != "user":
                raise ConnectionNotFoundError("PostgreSQL connection was not found")
        if profile.id != connection_id or (profile.owner_id or owner_id) != owner_id:
            raise ConnectionNotFoundError("PostgreSQL connection was not found")
        return profile.model_copy(update={"owner_id": owner_id})

    def _locked_profile(
        self, actor_id: str, connection_id: str, locked: LockedConnection,
    ) -> ConnectionProfile:
        """Hold the current account and qualifying role through the caller's write."""
        profile = locked.profile
        auth = self._connections._auth
        if profile.id != connection_id:
            raise ConnectionNotFoundError("PostgreSQL connection was not found")
        if profile.ownership == "user" and profile.owner_id == actor_id:
            if auth is None or not auth.enabled or auth.lock_capability(
                locked.cursor, actor_id, *self._required_capabilities()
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

    def _file_permissions(
        self, actor_id: str, connection_id: str, operation: TargetOperation,
        write_session: WriteSession | None,
    ) -> TargetPermissions:
        auth = self._connections._auth
        if self.product == "admin":
            self._connections._require_admin(actor_id)
            return TargetPermissions()
        if is_working_id(connection_id):
            if self.product == "schemii" and type(write_session) is WriteSession:
                grants = write_session.working_grants(auth, actor_id)
                if connection_id in grants and (
                    operation is not TargetOperation.UPDATE_ROW or grants[connection_id] is True
                ):
                    return TargetPermissions(grants[connection_id])
            raise ConnectionNotFoundError("Working copy was not found")
        if auth and auth.enabled and (not is_sqlite_id(connection_id) or self.product == "schemii"):
            grant = auth.connection_access(actor_id, connection_id, self.product)
            if (
                grant and grant["owner_id"] == SCHEMII_CONNECTION_OWNER_ID
                and grant["connection_id"] == connection_id
            ):
                return TargetPermissions()
        raise ConnectionNotFoundError("Managed snapshot was not found")

    def _decide(
        self, actor_id: str, connection_id: str, operation: TargetOperation, *,
        expected: TargetBinding | None, expected_revision: int | None,
        expected_permissions: TargetPermissions | None, write_session: WriteSession | None,
        check_access: Callable[[], None] | None, locked: LockedConnection | None = None,
    ) -> Decision:
        if expected_revision is not None and type(expected_revision) is not int:
            raise TargetChangedError()
        if check_access is not None:
            check_access()
        if locked is not None:
            if is_sqlite_id(connection_id) or not isinstance(locked.profile, ConnectionProfile):
                raise ConnectionNotFoundError("Connection was not found")
            profile = self._locked_profile(actor_id, connection_id, locked)
        elif is_file_id(connection_id):
            # Fetch only immutable metadata. No transaction or account lock may
            # span a wait for storage. Check the current grant after this lookup.
            target = self._connections._repository.resolve_file(connection_id)
            if target.id != connection_id:
                raise TargetChangedError()
            permissions = self._file_permissions(actor_id, connection_id, operation, write_session)
            provider = self._connections.backends.for_target(target)
            require_operation(self.product, operation, provider.operations, managed=True)
            binding = TargetBinding(actor_id, self.product, provider.identity_for(target))
            if expected is not None:
                expected.require_current(binding)
            if expected_revision is not None and target.revision != expected_revision:
                raise TargetChangedError()
            if expected_permissions is not None and expected_permissions != permissions:
                raise ConnectionNotFoundError("Working copy access changed")
            return Decision(binding, permissions, target)
        else:
            profile = self.get(actor_id, connection_id)
        if expected_revision is not None and profile.revision != expected_revision:
            raise TargetChangedError()
        if expected_permissions is not None and expected_permissions != TargetPermissions():
            raise TargetChangedError()
        return Decision(self._connections.check_profile_operation(
            actor_id, self.product, profile, operation, expected=expected,
        ))

    def check_operation(
        self, actor_id: str, connection_id: str, operation: TargetOperation,
        *, expected: TargetBinding | None = None, locked: LockedConnection | None = None,
        write_session: WriteSession | None = None, expected_revision: int | None = None,
        expected_permissions: TargetPermissions | None = None,
        deadline: float | None = None, cancel: ReadCancellation | None = None,
        check_access: Callable[[], None] | None = None,
    ) -> TargetBinding:
        """Reauthorize on the writer's own cursor, or fence live data delivery."""
        def decide() -> Decision:
            return self._decide(
                actor_id, connection_id, operation, expected=expected, locked=locked,
                expected_revision=expected_revision, expected_permissions=expected_permissions,
                write_session=write_session, check_access=check_access,
            )

        budget = ReadBudget.start(deadline, cancel) if is_file_id(connection_id) else None
        if budget is None:
            check_admission(deadline, cancel)
        selected = decide()
        if budget is None:
            check_admission(deadline, cancel)
        else:
            budget.check()
        if selected.file is None:
            return selected.binding
        target = selected.file
        files = self._connections.backends.for_target(target).files
        if files is None or budget is None:
            raise BackendUnavailableError()
        files.validate(target, actor_id, budget)
        selected.require_current(decide())
        budget.check()
        return selected.binding

    def check_outcome(
        self, actor_id: str, connection_id: str, *,
        write_session: WriteSession, expected_revision: int,
        expected: TargetBinding | None = None,
        deadline: float | None = None, cancel: ReadCancellation | None = None,
    ) -> TargetBinding:
        """Authorize only a saved UPDATE receipt. Does not grant a data operation."""
        budget = ReadBudget.start(deadline, cancel)
        if self.product != "schemii" or not is_working_id(connection_id):
            raise ConnectionNotFoundError("Working copy was not found")
        target = self._connections._repository.resolve_file(connection_id)
        if type(target) is not ResolvedWorkingCopy or target.id != connection_id:
            raise TargetChangedError()
        operation = TargetOperation.UPDATE_ROW
        self._file_permissions(actor_id, connection_id, operation, write_session)
        if type(expected_revision) is not int or target.revision != expected_revision:
            raise TargetChangedError()
        profile = target.public_profile()
        backends = self._connections.backends
        require_operation(self.product, operation, backends.saved_operations(profile), managed=True)
        binding = TargetBinding(actor_id, self.product, backends.saved_identity(profile))
        if expected is not None:
            expected.require_current(binding)
        budget.check()
        return binding

    def use_operation(
        self, actor_id: str, connection_id: str, operation: TargetOperation,
        *, expected: TargetBinding | None = None,
        write_session: WriteSession | None = None, expected_revision: int | None = None,
        expected_permissions: TargetPermissions | None = None,
        deadline: float | None = None, cancel: ReadCancellation | None = None,
        check_access: Callable[[], None] | None = None,
    ) -> AbstractContextManager[AuthorizedTarget]:
        """Bind the initiating actor, operation, approvals, profile and session."""
        def decide(required: TargetOperation = operation) -> Decision:
            return self._decide(
                actor_id, connection_id, required, expected=expected,
                expected_revision=expected_revision, expected_permissions=expected_permissions,
                write_session=write_session, check_access=check_access,
            )

        if is_file_id(connection_id):
            budget = ReadBudget.start(deadline, cancel)
            deadline, cancel = budget.deadline, budget.cancel
        else:
            check_admission(deadline, cancel)
        return open_operation(
            self._connections, operation, decide, write_session=write_session,
            check_operation=lambda required: decide(required).binding, deadline=deadline, cancel=cancel,
        )

    def list(self, actor_id: str) -> list[ConnectionProfile]:
        auth = self._authority(actor_id)
        return self._listed_profiles(actor_id, auth, self._connections._repository)

    def list_from_snapshot(
        self, actor_id: str, authority: Any, metadata: ConnectionMetadataSnapshot,
    ) -> builtins.list[ConnectionProfile]:
        """Use the same product visibility policy with fresh detached metadata."""
        return self._listed_profiles(actor_id, self._authority(actor_id, authority), metadata)

    def _listed_profiles(
        self, actor_id: str, auth: Any, metadata: ConnectionRepository | ConnectionMetadataSnapshot,
    ) -> builtins.list[ConnectionProfile]:
        managed_ids = auth.authorized_connection_ids(actor_id, self.product) if auth is not None else set()
        rows = metadata.list_for_picker(actor_id, managed_ids) if managed_ids else metadata.list(actor_id)
        profiles: dict[str, ConnectionProfile] = {}
        for profile in rows:
            if not self._connections.backends.enabled(type(profile), backend=profile.backend):
                continue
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
