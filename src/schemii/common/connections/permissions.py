"""Product-scoped connection discovery, authorization and delivery checks."""

from __future__ import annotations

import builtins
from collections.abc import Callable
from contextlib import AbstractContextManager, nullcontext
from typing import TYPE_CHECKING, Any

from schemii.common.auth.sessions import WriteSession
from schemii.common.backends import BackendUnavailableError, TargetOperation
from schemii.common.backends.adapter import AnalyticsDialect
from schemii.common.backends.budgets import ReadBudget, ReadCancellation
from schemii.common.backends.files import SnapshotError, SnapshotReadError, WorkingError
from schemii.common.backends.placement import SessionTrait
from schemii.common.backends.registry import dialect
from schemii.common.query_executions.cancellation import cancellable_query, check_query_stop

from .access import Decision, check_admission, open_operation
from .models import (
    SCHEMII_CONNECTION_OWNER_ID,
    ConnectionDescription,
    ConnectionProfile,
    ConnectionResponse,
    PostgresConnectionProfile,
    is_file_id,
    is_working_id,
)
from .operations import (
    FILE_WRITES,
    AuthorizedTarget,
    OperationPlacement,
    TargetBinding,
    TargetChangedError,
    TargetPermissions,
    file_permitted,
    product_permitted,
    require_operation,
    required_grants,
    supported_operation,
)
from .policy import ConnectionTargetForbiddenError
from .snapshots import timed_lock
from .store import ConnectionMutationGuardRegistrar, ConnectionNotFoundError, ConnectionRepository

if TYPE_CHECKING:
    from pydantic import SecretStr

    from schemii.common.backends.working import WorkingWrite
    from schemii.common.metadata.custody import Assignment

    from .service import ConnectionMetadataSnapshot, ConnectionService, LockedConnection


def _missing() -> ConnectionNotFoundError:
    return ConnectionNotFoundError("Connection was not found")


class ProductConnectionAccess:
    """Keep the actor's product rights separate from the target's storage owner."""

    def __init__(self, connections: ConnectionService, product: str) -> None:
        self._connections = connections
        self.product = product
        access = f"{product}:access"
        self._capabilities = (access, "schemer:author") if product == "schemer" else (access,)

    @property
    def requires_account(self) -> bool:
        auth = self._connections._auth
        return auth is not None and auth.enabled

    def _authorize(
        self, actor: str, profile: ConnectionProfile, *, required: tuple[str, ...] = (),
        role_id: str | None = None, locked: LockedConnection | None = None,
        session: WriteSession | None = None,
    ) -> TargetPermissions:
        """Read a fresh grant after profile lookup, on the caller's cursor when locked."""
        cursor = locked.cursor if locked is not None else None
        auth = self._connections._auth
        key = profile.id
        if self.product == "admin":
            self._connections._require_admin(actor, cursor=cursor)
            if profile.owner_id != SCHEMII_CONNECTION_OWNER_ID:
                raise _missing()
            return TargetPermissions()
        if profile.ownership == "user":
            if profile.owner_id != actor:
                raise _missing()
            revision = (auth.capability_revision(actor, self._capabilities, cursor=cursor)
                        if auth is not None and auth.enabled else 0)
            if revision is None:
                raise _missing()
            return TargetPermissions(grant_revision=revision)
        if (
            auth is None or not auth.enabled or profile.owner_id != SCHEMII_CONNECTION_OWNER_ID
            or actor == profile.owner_id
        ):
            raise _missing()
        if session is not None:
            grant = session.connection_access(
                auth, actor, key, self.product, required=required, role_id=role_id, cursor=cursor,
            )
        elif cursor is not None:
            grant = auth.lock_authoring_grant(
                cursor, actor, key, self.product, required=required, role_id=role_id,
            )
        else:
            grant = auth.connection_access(actor, key, self.product, required=required, role_id=role_id)
        if not grant or grant["owner_id"] != profile.owner_id or grant["connection_id"] != key:
            raise _missing()
        return TargetPermissions.from_grant(key, grant)

    def _lookup(self, actor_id: str, connection_id: str) -> ConnectionProfile:
        if self.product == "admin":
            self._connections._require_admin(actor_id)
        elif not is_file_id(connection_id):
            try:
                profile = self._connections.get(actor_id, connection_id)
            except ConnectionNotFoundError:
                if not self.requires_account:
                    raise
            else:
                if profile.ownership != "user":
                    raise _missing()
                return profile.model_copy(update={"owner_id": actor_id})
        return self._connections.get(SCHEMII_CONNECTION_OWNER_ID, connection_id)

    def get(self, actor_id: str, connection_id: str) -> ConnectionProfile:
        profile = self._lookup(actor_id, connection_id)
        # Saved model definitions can include a schema baseline even offline.
        # Require the product's file rights before releasing that metadata.
        required = required_grants(self.product, ()) if is_file_id(connection_id) else ()
        self._authorize(actor_id, profile, required=required)
        return profile

    def saved_binding(self, actor_id: str, profile: ConnectionProfile) -> TargetBinding:
        """Comparison evidence only, including after retirement or disabling a mount."""
        return TargetBinding(actor_id, self.product, self._connections.backends.saved_identity(profile))

    def guard_file_reference(
        self, binding: TargetBinding, budget: ReadBudget,
    ) -> AbstractContextManager[None]:
        """Serialize publication with deletion, after inspection and before the workspace lock."""
        owner, key = binding.identity.owner_id, binding.identity.profile_id
        if binding.product != self.product or owner != SCHEMII_CONNECTION_OWNER_ID or not is_file_id(key):
            raise TargetChangedError()
        # Durable writers pin the profile in their own transaction. Immutable
        # file operations already hold this gate for their entire lifetime.
        if not is_working_id(key) or isinstance(self._connections._repository, ConnectionMutationGuardRegistrar):
            return nullcontext()
        return timed_lock(self._connections._lock_for(owner, key).lock, budget, wait=0)

    def workspace_profile(
        self, actor_id: str, connection_id: str, *, expected: TargetBinding | None = None,
        expected_permissions: TargetPermissions | None = None,
    ) -> tuple[TargetBinding, str, str]:
        if self.product != "schemii" or not is_file_id(connection_id):
            raise _missing()
        profile = self._lookup(actor_id, connection_id)
        current = self._authorize(actor_id, profile, role_id=expected_permissions.role_id if expected_permissions else None)
        if expected_permissions is not None and (
            current.grant_revision != expected_permissions.grant_revision or expected_permissions.revoked
        ):
            raise _missing()
        provider = self._connections.backends.saved_registration(profile)
        if provider.namespace is None:
            raise _missing()
        binding = TargetBinding(actor_id, self.product, provider.identity_for(profile))
        if expected is not None:
            expected.require_current(binding)
        return binding, profile.name, provider.namespace

    def _decide(
        self, actor: str, key: str, operations: tuple[TargetOperation, ...], *,
        expected: TargetBinding | None, expected_revision: int | None,
        expected_permissions: TargetPermissions | None, write_session: WriteSession | None,
        check_access: Callable[[], None] | None = None, locked: LockedConnection | None = None,
        require_schema: bool = False, outcome: bool = False,
        traits: frozenset[SessionTrait] | None = None, placement: OperationPlacement | None = None,
    ) -> Decision:
        auth = self._connections._auth
        observe = (auth.store.observe_grants(actor, self.product, key)
                   if auth is not None and auth.enabled and self.product != "admin" else None)
        if check_access is not None:
            check_access()
        if require_schema and (
            self.product != "schemii" or not is_working_id(key)
            or operations[0] is not TargetOperation.INSPECT_CATALOG
        ):
            raise _missing()
        files = is_file_id(key)
        target = None
        if locked is not None:
            profile = locked.profile
            if not isinstance(profile, ConnectionProfile) or profile.id != key:
                raise _missing()
        elif files:
            # Release the metadata checkout before any storage admission or I/O.
            target = self._connections._repository.resolve_file(key)
            if target.id != key:
                raise TargetChangedError()
            profile = target.public_profile()
        else:
            profile = self._lookup(actor, key)

        registry = self._connections.backends
        provider = registry.saved_registration(profile)
        if placement is not None:
            traits = placement.requirement.traits
        supported = provider.placement.operations if traits is not None else provider.operations
        required: tuple[str, ...] = ()
        session = None
        if self.product == "schemii" and is_working_id(key):
            if type(write_session) is not WriteSession:
                raise _missing()
            session = write_session
        # Unsupported methods have no grant to select. Check basic visibility
        # first, then report the provider refusal without leaking other targets.
        if files and all(
            supported_operation(self.product, item, supported, managed=True)
            and product_permitted(self.product, item, managed=True) for item in operations
        ):
            required = required_grants(self.product, operations, require_schema=require_schema)
        evidence = placement or expected_permissions
        permissions = self._authorize(
            actor, profile, required=required, session=session, locked=locked,
            role_id=evidence.role_id if evidence else None,
        )
        if not outcome and (traits is None or placement is not None):
            if target is not None:
                registry.for_target(target)
            else:
                registry.for_profile(profile)
        for operation in operations:
            require_operation(
                self.product, operation, supported, managed=profile.ownership == "schemii",
            )
        if files and not file_permitted(
            self.product, key, operations, permissions, require_schema=require_schema,
        ):
            raise _missing()
        if isinstance(profile, PostgresConnectionProfile):
            self._connections._target_policy.validate(profile)
        if expected_revision is not None and (
            type(expected_revision) is not int or profile.revision != expected_revision
        ):
            raise TargetChangedError()
        binding = TargetBinding(actor, self.product, provider.identity_for(profile))
        binding = binding.for_operation(operations[0], permissions.grant_revision, expected)
        if observe is not None:
            permissions = observe(permissions)
        if expected_permissions is not None and expected_permissions != permissions:
            raise _missing()
        planned = None
        if traits is not None:
            planned = OperationPlacement.describe(provider, binding, permissions, operations, traits, require_schema)
            if placement is not None:
                placement.admit(planned, provider)
        return Decision(binding, permissions, target, required, planned)

    def plan_operation(
        self, actor_id: str, connection_id: str, operation: TargetOperation, *,
        also: tuple[TargetOperation, ...] = (), traits: frozenset[SessionTrait] = frozenset(),
        expected: TargetBinding | None = None, expected_permissions: TargetPermissions | None = None,
        expected_revision: int | None = None, write_session: WriteSession | None = None,
        locked: LockedConnection | None = None, require_schema: bool = False,
        check_access: Callable[[], None] | None = None,
    ) -> OperationPlacement:
        """Check saved evidence and grants without resolving credentials or opening storage."""
        return self._decide(
            actor_id, connection_id, (operation, *also), expected=expected, locked=locked,
            expected_revision=expected_revision, expected_permissions=expected_permissions,
            write_session=write_session, check_access=check_access, require_schema=require_schema, traits=traits,
        ).require_placement()

    def check_operation(
        self, actor_id: str, connection_id: str, operation: TargetOperation, **options: Any,
    ) -> TargetBinding:
        return self.check_permissions(actor_id, connection_id, operation, **options)[0]

    def check_permissions(
        self, actor_id: str, connection_id: str, operation: TargetOperation,
        *, expected: TargetBinding | None = None, locked: LockedConnection | None = None,
        write_session: WriteSession | None = None, expected_revision: int | None = None,
        expected_permissions: TargetPermissions | None = None,
        deadline: float | None = None, cancel: ReadCancellation | None = None,
        check_access: Callable[[], None] | None = None, also: tuple[TargetOperation, ...] = (),
        require_schema: bool = False,
    ) -> tuple[TargetBinding, TargetPermissions]:
        """Keep the exact role selected for the live check as delivery evidence."""
        def decide(permissions: TargetPermissions | None = expected_permissions) -> Decision:
            return self._decide(
                actor_id, connection_id, (operation, *also), expected=expected, locked=locked,
                expected_revision=expected_revision, expected_permissions=permissions,
                write_session=write_session, check_access=check_access, require_schema=require_schema,
            )

        cancel = cancel if cancel is not None else ReadCancellation()
        authority: AbstractContextManager[Callable[[], None]]
        # Locked checks use only the writer's cursor and its approval checks.
        if locked is not None:
            check_query_stop()
            authority = nullcontext(check_query_stop)
        else:
            authority = cancellable_query(cancel.cancel, validation=True)
        with authority as check_turn:
            if not is_file_id(connection_id):
                check_admission(deadline, cancel)
                selected = decide()
                check_turn()
                check_admission(deadline, cancel)
            else:
                budget = ReadBudget.start(deadline, cancel)
                selected = decide()
                if selected.file is not None:
                    check_turn()
                    budget.check()
                    selected.validate_file(self._connections, budget)
                    selected.require_current(decide(selected.permissions))
                check_turn()
                budget.check()
            return selected.binding, selected.permissions

    def check_outcome(
        self, actor_id: str, connection_id: str, *,
        write_session: WriteSession, expected_revision: int,
        expected: TargetBinding | None = None,
        deadline: float | None = None, cancel: ReadCancellation | None = None,
    ) -> TargetBinding:
        """Authorize a saved UPDATE receipt even if the working mount is offline."""
        budget = ReadBudget.start(deadline, cancel)
        if self.product != "schemii" or not is_working_id(connection_id):
            raise _missing()
        selected = self._decide(
            actor_id, connection_id, (TargetOperation.UPDATE_ROW,), expected=expected,
            expected_revision=expected_revision, expected_permissions=None,
            write_session=write_session, outcome=True,
        )
        budget.check()
        return selected.binding

    def use_operation(
        self, actor_id: str, connection_id: str, operation: TargetOperation,
        *, expected: TargetBinding | None = None,
        expected_password: SecretStr | None = None,
        write: WorkingWrite | None = None, placement: OperationPlacement | None = None,
        write_session: WriteSession | None = None, expected_revision: int | None = None,
        expected_permissions: TargetPermissions | None = None,
        deadline: float | None = None, cancel: ReadCancellation | None = None,
        check_access: Callable[[], None] | None = None, also: tuple[TargetOperation, ...] = (),
        require_schema: bool = False, custody: Assignment | None = None,
    ) -> AbstractContextManager[AuthorizedTarget]:
        """Bind the initiating actor, operation, approvals, profile and session."""
        if expected_password is not None and (expected is None or also or is_file_id(connection_id)):
            raise TargetChangedError()

        def decide(
            permissions: TargetPermissions | None, additional: tuple[TargetOperation, ...] = (),
        ) -> Decision:
            return self._decide(
                actor_id, connection_id, (operation, *also, *additional), expected=expected,
                expected_revision=expected_revision, expected_permissions=permissions or expected_permissions,
                write_session=write_session, check_access=check_access, require_schema=require_schema,
                placement=placement,
            )

        if is_file_id(connection_id):
            budget = ReadBudget.start(deadline, cancel)
            deadline, cancel = budget.deadline, budget.cancel
        else:
            check_admission(deadline, cancel)
        return open_operation(
            self._connections, operation, decide, write_session=write_session, write=write, expected_custody=custody,
            expected_password=expected_password,
            check_operation=lambda required, rights: decide(rights, (required,)).binding,
            deadline=deadline, cancel=cancel,
        )

    def _inventory(
        self, actor: str, auth: Any, metadata: ConnectionRepository | ConnectionMetadataSnapshot,
        *, include_disabled: bool,
    ) -> dict[str, tuple[ConnectionProfile, list[TargetPermissions]]]:
        grants: dict[str, list[TargetPermissions]] = {}
        if self.product == "admin":
            self._connections._require_admin(actor)
            rows = self._connections._repository.list_for_owners((SCHEMII_CONNECTION_OWNER_ID,))
            self._connections._require_admin(actor)
        else:
            active = auth is not None and auth.enabled
            ids = auth.authorized_connection_ids(actor, self.product) if active else set()
            rows = metadata.list_for_picker(actor, ids)
            if active:
                # A revoked grant must not survive waiting for profile metadata.
                if not auth.has_capabilities(actor, self._capabilities):
                    raise _missing()
                for _, grant in auth.authoring_grants(actor, self.product):
                    key = grant["connection_id"]
                    grants.setdefault(key, []).append(TargetPermissions.from_grant(key, grant))
        profiles: dict[str, tuple[ConnectionProfile, list[TargetPermissions]]] = {}
        registry = self._connections.backends
        for profile in rows:
            if not include_disabled and not registry.enabled(type(profile), backend=profile.backend):
                continue
            registry.saved_registration(profile)
            key = profile.id
            if profile.ownership == "user" and profile.owner_id in (None, actor) and self.product != "admin":
                profiles[key] = profile.model_copy(update={"owner_id": actor}), [TargetPermissions()]
            elif profile.ownership == "schemii" and profile.owner_id == SCHEMII_CONNECTION_OWNER_ID:
                if self.product == "admin":
                    profiles[key] = profile, [TargetPermissions()]
                elif key in grants:
                    profiles.setdefault(key, (profile, grants[key]))
        return dict(sorted(profiles.items(), key=lambda item: (item[1][0].name.casefold(), item[0])))

    def list(self, actor_id: str, *, include_disabled: bool = False) -> list[ConnectionProfile]:
        """Granted metadata only. Discovery separately verifies live availability."""
        inventory = self._inventory(
            actor_id, self._connections._auth, self._connections._repository,
            include_disabled=include_disabled,
        )
        return [profile for profile, _ in inventory.values()]

    def list_from_snapshot(
        self, actor_id: str, authority: Any, metadata: ConnectionMetadataSnapshot,
    ) -> builtins.list[ConnectionProfile]:
        inventory = self._inventory(actor_id, authority, metadata, include_disabled=False)
        return [profile for profile, _ in inventory.values()]

    def _available(self, actor: str, profile: ConnectionProfile, budget: ReadBudget) -> bool:
        budget.check()
        try:
            provider = self._connections.backends.for_profile(profile)
            if isinstance(profile, PostgresConnectionProfile):
                self._connections._target_policy.validate(profile)
            else:
                target = self._connections._repository.resolve_file(profile.id)
                if target.public_profile() != profile or provider.files is None:
                    return False
                self._connections.backends.for_target(target)
                provider.files.validate(target, actor, budget)
            return True
        except (
            BackendUnavailableError, ConnectionTargetForbiddenError, ConnectionNotFoundError,
            SnapshotError, SnapshotReadError, WorkingError,
        ):
            budget.check()
            return False

    def describe(
        self, actor_id: str, *, deadline: float | None = None, cancel: ReadCancellation | None = None,
    ) -> builtins.list[ConnectionDescription]:
        """Probe only visible files, then fence delivery against fresh grants and metadata."""
        budget = ReadBudget.start(deadline, cancel)
        auth = self._connections._auth
        durable = auth is not None and auth.store.factory is not None
        profiles = self.list(actor_id, include_disabled=True)
        available = {profile.id: profile for profile in profiles if self._available(actor_id, profile, budget)}
        current = self._inventory(
            actor_id, auth, self._connections._repository, include_disabled=True,
        )
        descriptions = []
        for profile, grants in current.values():
            if not isinstance(profile, ConnectionResponse):
                raise BackendUnavailableError()
            provider = self._connections.backends.saved_registration(profile)
            key = profile.id
            live = available.get(key) == profile
            working = self.product == "schemii" and is_working_id(key)
            supported = provider.operations
            if working and not durable:
                # A saved review and every file write need a durable receipt.
                supported = supported - FILE_WRITES - {TargetOperation.MIGRATION_REVIEW}
            codec = None
            if live and (TargetOperation.EXPLAIN in supported
                         or self.product == "schemoo" and TargetOperation.MODEL_READ in supported):
                codec = dialect(provider.backend, provider.profile_version)
            if self.product == "schemoo" and not isinstance(codec, AnalyticsDialect):
                # Direct bounded reads do not imply a complete model compiler.
                supported = supported - {TargetOperation.MODEL_READ}
            actions = tuple(
                op for op in TargetOperation if live
                and supported_operation(self.product, op, supported, managed=profile.ownership == "schemii")
                and product_permitted(self.product, op, managed=profile.ownership == "schemii")
                and (not is_file_id(key) or any(
                    file_permitted(self.product, key, (op,), grant) for grant in grants
                ))
            )
            descriptions.append(ConnectionDescription(
                profile=profile, namespace=provider.namespace,
                mode=provider.mode, available=live, actions=actions,
                can_analyze=TargetOperation.EXPLAIN in actions and codec is not None and codec.supports_analyze,
                can_review=working and TargetOperation.INSPECT_CATALOG in actions
                and any(file_permitted(self.product, key, (TargetOperation.INSPECT_CATALOG,), grant,
                                       require_schema=True) for grant in grants),
                can_check_outcome=working and durable and TargetOperation.UPDATE_ROW in provider.operations
                and any(file_permitted(self.product, key, (TargetOperation.UPDATE_ROW,), grant) for grant in grants),
            ))
        budget.check()
        return descriptions
