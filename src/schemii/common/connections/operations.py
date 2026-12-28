"""Evidence and authority for one saved target operation."""

from __future__ import annotations

from collections.abc import Callable
from contextlib import AbstractContextManager, nullcontext
from dataclasses import KW_ONLY, dataclass, field, replace
from threading import Event
from typing import TYPE_CHECKING

from schemii.common.backends import TargetIdentity, TargetOperation
from schemii.common.backends.placement import PlacementRequirement, SessionTrait

from .models import SCHEMII_CONNECTION_OWNER_ID, is_working_id
from .policy import ConnectionTargetForbiddenError
from .store import ConnectionNotFoundError

if TYPE_CHECKING:
    from schemii.common.metadata.custody import CustodyPin
    from schemii.common.metadata.permits import PermitLedger
    from schemii.common.backends.adapter import DatabaseAdapter
    from schemii.common.backends.budgets import ReadCancellation
    from schemii.common.backends.registry import Registration
    from schemii.common.backends.working import WorkingWrite


@dataclass(frozen=True)
class TargetBinding:
    """Evidence to compare after waiting, for retained work or before delivery."""

    actor_id: str
    product: str
    identity: TargetIdentity

    @property
    def reference(self) -> TargetBinding:
        """Stable profile identity for saved documents, DDL and recovery receipts."""
        return self

    def require_current(self, current: TargetBinding) -> None:
        if type(current) not in (TargetBinding, _RetainedBinding) or self.reference != current.reference:
            raise TargetChangedError()
        if isinstance(self, _RetainedBinding) and self != current:
            raise TargetChangedError()

    def matches_read(self, source: TargetBinding, permissions: TargetPermissions | None) -> bool:
        """A model read stores the grant separately from its profile reference."""
        if self.reference != source or permissions is None or permissions.revoked:
            return False
        return not isinstance(self, _RetainedBinding) or self.grant_revision == permissions.grant_revision

    def for_operation(
        self, operation: TargetOperation, revision: int, expected: TargetBinding | None,
    ) -> TargetBinding:
        # Keep live authority on detached assistant evidence and process-bound
        # sessions. A normal operation already retains its TargetPermissions.
        retained = operation in (TargetOperation.AI_READ, TargetOperation.RAW_SESSION)
        current: TargetBinding = self
        if retained or isinstance(expected, _RetainedBinding):
            current = _RetainedBinding(self.actor_id, self.product, self.identity, revision)
        if expected is not None:
            expected.require_current(current)
        return current if retained else self


@dataclass(frozen=True)
class _RetainedBinding(TargetBinding):
    grant_revision: int

    @property
    def reference(self) -> TargetBinding:
        return TargetBinding(self.actor_id, self.product, self.identity)


class TargetChangedError(ConnectionNotFoundError):
    """A still-visible target no longer matches the caller's evidence."""

    code = "target_changed"

    def __init__(self) -> None:
        super().__init__("The database target changed. Reload the connection.")


@dataclass(frozen=True, slots=True)
class GrantLifetime:
    """Retain the observed source and the end signal for one exact grant."""

    source: object
    ended: Event


@dataclass(frozen=True, slots=True)
class TargetPermissions:
    """One operation's role evidence. Keep it out of persisted target hashes."""

    allow_row_updates: bool = False
    allow_analytics: bool = False
    allow_ai: bool = False
    allow_ai_write: bool = False
    allow_schema_changes: bool = False
    allow_schema_apply: bool = False
    allow_import: bool = False
    role_id: str | None = None
    grant_revision: int = 0
    lifetime: GrantLifetime | TargetPermissions | None = field(default=None, repr=False)

    def role_rights(self) -> TargetPermissions:
        """Compare local role snapshots only. Delivery checks the full evidence."""
        if self.grant_revision or self.lifetime is not None:
            return replace(self, grant_revision=0, lifetime=None)
        return self

    @property
    def revoked(self) -> bool:
        if isinstance(self.lifetime, TargetPermissions):
            return self.lifetime.revoked
        return self.lifetime is not None and self.lifetime.ended.is_set()

    def __post_init__(self) -> None:
        if any(type(getattr(self, name)) is not bool for name in _GRANT_FIELDS):
            raise TargetChangedError()
        if type(self.grant_revision) is not int or self.grant_revision < 0:
            raise TargetChangedError()
        if self.role_id is not None and (type(self.role_id) is not str or not self.role_id):
            raise TargetChangedError()

    @classmethod
    def from_grant(
        cls, key: str, grant: dict | None, *, report_only: bool = False,
    ) -> TargetPermissions:
        if (
            not grant or grant.get("owner_id") != SCHEMII_CONNECTION_OWNER_ID
            or grant.get("connection_id") != key or not grant.get("role_id")
            or (not report_only and grant.get("allow_authoring") is not True)
        ):
            raise ConnectionNotFoundError("Connection was not found")
        return cls(role_id=grant["role_id"], grant_revision=grant.get("grant_revision", 0), **{
            name: grant.get(name, False) for name in _GRANT_FIELDS
        })

    def allows(self, required: tuple[str, ...]) -> bool:
        return all(getattr(self, name) is True for name in required)


_FILE_RIGHTS = {
    TargetOperation.UPDATE_ROW: "allow_row_updates",
    TargetOperation.AI_READ: "allow_ai",
    TargetOperation.AI_WRITE: "allow_ai_write",
    TargetOperation.MIGRATION_REVIEW: "allow_schema_changes",
    TargetOperation.MIGRATION_APPLY: "allow_schema_apply",
    TargetOperation.BULK_IMPORT: "allow_import",
}
_GRANT_FIELDS = frozenset(_FILE_RIGHTS.values()) | {"allow_analytics"}
FILE_WRITES = frozenset({
    TargetOperation.UPDATE_ROW, TargetOperation.MIGRATION_APPLY, TargetOperation.BULK_IMPORT,
})
_PLAN_ORIGINS = {
    "schemii": TargetOperation.CONSOLE_READ,
    "schemoo": TargetOperation.MODEL_READ,
}


def required_grants(
    product: str, operations: tuple[TargetOperation, ...], *, require_schema: bool = False,
) -> tuple[str, ...]:
    """All of these fields must be true on a single file grant."""
    required = {_FILE_RIGHTS[op] for op in operations if op in _FILE_RIGHTS}
    if product in {"schemoo", "schemer"}:
        required.add("allow_analytics")
    if require_schema or TargetOperation.MIGRATION_APPLY in operations:
        required.add("allow_schema_changes")
    if TargetOperation.AI_WRITE in operations:
        required.add("allow_ai")
    return tuple(sorted(required))


def file_permitted(
    product: str, key: str, operations: tuple[TargetOperation, ...],
    permissions: TargetPermissions, *, require_schema: bool = False,
) -> bool:
    if product == "admin":
        return not require_schema
    if TargetOperation.RAW_SESSION in operations:
        return False
    if require_schema or FILE_WRITES.intersection(operations) or TargetOperation.AI_WRITE in operations:
        if product != "schemii" or not is_working_id(key):
            return False
        if TargetOperation.AI_WRITE in operations and FILE_WRITES.intersection(operations) != {
            TargetOperation.MIGRATION_APPLY
        }:
            return False
    return permissions.role_id is not None and permissions.allows(
        required_grants(product, operations, require_schema=require_schema)
    )


@dataclass(frozen=True, slots=True)
class AuthorizedTarget:
    """One live use. Keep only binding and permission evidence for rechecks."""

    binding: TargetBinding
    operation: TargetOperation
    adapter: DatabaseAdapter = field(repr=False)
    permissions: TargetPermissions = TargetPermissions()


@dataclass(frozen=True, slots=True)
class OperationScope:
    """Connections supply the fresh authority check, providers choose checkpoints.

    The same check covers the grant, product approvals, revision and role.
    Providers enforce their native deadline and cancellation around waits.
    A retained read must detach its lease before this scope ends.
    """

    binding: TargetBinding
    operation: TargetOperation
    check: Callable[[], TargetBinding] = field(repr=False)
    _: KW_ONLY
    check_operation: Callable[[TargetOperation], TargetBinding] | None = field(
        default=None, repr=False
    )
    deadline: float | None = None
    cancel: ReadCancellation | None = field(default=None, repr=False)
    permits: PermitLedger | None = field(default=None, repr=False)
    custody: CustodyPin | None = field(default=None, repr=False)
    write: WorkingWrite | None = field(default=None, repr=False)
    commit_guard: Callable[[], AbstractContextManager[Callable[[], None] | None]] = (
        field(default=nullcontext, repr=False)
    )
    permissions: TargetPermissions = TargetPermissions()
    _closed: Event = field(default_factory=Event, repr=False, init=False)

    def recheck(self) -> TargetBinding:
        if self._closed.is_set():
            raise TargetChangedError()
        if self.permits is not None:
            self.permits.require_live()
        if self.custody is not None:
            self.custody.require_live()
        current = self.check()
        self.binding.require_current(current)
        if self.permits is not None:
            self.permits.require_live()
        if self._closed.is_set():
            raise TargetChangedError()
        return current

    def require(self, *allowed: TargetOperation) -> TargetBinding:
        """Check before acquiring any native resource for a session method."""
        if type(self.operation) is not TargetOperation or self.operation not in allowed:
            raise ConnectionTargetForbiddenError(
                "The requested operation is not authorized.",
                code="target_operation_forbidden",
            )
        return self.recheck()

    def require_also(self, operation: TargetOperation) -> TargetBinding:
        """Intersect the active operation with a fresh additional grant."""
        if self.check_operation is None or type(operation) is not TargetOperation:
            raise ConnectionTargetForbiddenError(
                "An additional operation grant is required.",
                code="target_operation_forbidden",
            )
        self.recheck()
        self.binding.require_current(self.check_operation(operation))
        return self.recheck()

    def require_explain(self) -> TargetOperation:
        """A direct plan and a plan inside a script need the same two grants."""
        origin = _PLAN_ORIGINS.get(self.binding.product)
        if origin is None or (self.operation is not origin and self.operation is not TargetOperation.EXPLAIN):
            raise ConnectionTargetForbiddenError(
                "The requested operation is not authorized.",
                code="target_operation_forbidden",
            )
        self.require_also(origin if self.operation is TargetOperation.EXPLAIN else TargetOperation.EXPLAIN)
        return origin

    def close(self) -> None:
        self._closed.set()


# These are upper bounds on product workflows. For example, a report grant
# cannot be used for authoring, and AI and export permissions remain separate.
_DISCOVERY = frozenset(
    {
        TargetOperation.TEST_CONNECTION,
        TargetOperation.LIST_NAMESPACES,
        TargetOperation.INSPECT_CATALOG,
        TargetOperation.INSPECT_READABLE,
    }
)
_PRODUCT_OPERATIONS = {
    "admin": {TargetOperation.TEST_CONNECTION, TargetOperation.ASSIGN_ROLE},
    "schemii": _DISCOVERY
    | {
        TargetOperation.BROWSE_ROWS,
        TargetOperation.UPDATE_ROW,
        TargetOperation.CONSOLE_READ,
        TargetOperation.EXPLAIN,
        TargetOperation.RAW_SESSION,
        TargetOperation.MIGRATION_REVIEW,
        TargetOperation.MIGRATION_APPLY,
        TargetOperation.BULK_IMPORT,
        TargetOperation.CSV_EXPORT,
        TargetOperation.AI_READ,
        TargetOperation.AI_WRITE,
    },
    "schemoo": _DISCOVERY
    | {
        TargetOperation.MODEL_READ,
        TargetOperation.EXPLAIN,
        TargetOperation.CSV_EXPORT,
        TargetOperation.AI_READ,
    },
    "schemer": _DISCOVERY
    | {
        TargetOperation.REPORT_READ,
        TargetOperation.REPORT_EXPORT,
        TargetOperation.AI_READ,
    },
}


def product_permitted(product: str, operation: TargetOperation, *, managed: bool) -> bool:
    return operation in _PRODUCT_OPERATIONS.get(product, ()) and not (
        managed and product in {"schemoo", "schemer"}
        and operation is TargetOperation.INSPECT_CATALOG
    )


def _dependencies(
    product: str, operation: TargetOperation, managed: bool,
) -> frozenset[TargetOperation]:
    """The executing provider must offer the product's own read path too."""
    needed = {operation}
    if operation is TargetOperation.EXPLAIN and product in _PLAN_ORIGINS:
        needed.add(_PLAN_ORIGINS[product])
    if (
        product in {"schemoo", "schemer"} and operation not in _DISCOVERY
        and operation in _PRODUCT_OPERATIONS[product]
    ):
        needed.add(TargetOperation.MODEL_READ if product == "schemoo" else TargetOperation.REPORT_READ)
        if managed:
            needed.add(TargetOperation.INSPECT_READABLE)
    return frozenset(needed)


def supported_operation(
    product: str, operation: TargetOperation, supported: frozenset[TargetOperation], *, managed: bool,
) -> bool:
    return (
        type(operation) is TargetOperation
        and _dependencies(product, operation, managed) <= supported
    )


def _unsupported() -> ConnectionTargetForbiddenError:
    return ConnectionTargetForbiddenError(
        "The requested operation is not supported by this database.",
        code="target_operation_unsupported",
    )


def require_operation(
    product: str,
    operation: TargetOperation,
    supported: frozenset[TargetOperation],
    *,
    managed: bool,
) -> None:
    if not supported_operation(product, operation, supported, managed=managed):
        raise _unsupported()
    if not product_permitted(product, operation, managed=managed):
        raise ConnectionTargetForbiddenError(
            "The requested operation is not allowed for this database.",
            code="target_operation_forbidden",
        )


@dataclass(frozen=True, slots=True, repr=False)
class OperationPlacement:
    """Short-lived routing evidence. Reauthorize before use on the selected member."""

    binding: TargetBinding
    primary: TargetOperation
    role_id: str | None
    grant_revision: int
    require_schema: bool
    requirement: PlacementRequirement
    # Keep the local revocation signal alive during selection. Different members
    # compare the durable revision above, never their process-specific Events.
    _observed: TargetPermissions = field(compare=False)

    @property
    def revoked(self) -> bool:
        return self._observed.revoked

    @classmethod
    def describe(
        cls, provider: Registration, binding: TargetBinding, permissions: TargetPermissions,
        operations: tuple[TargetOperation, ...], traits: frozenset[SessionTrait],
        require_schema: bool,
    ) -> OperationPlacement:
        managed = binding.identity.owner_id == SCHEMII_CONNECTION_OWNER_ID
        needed = frozenset(
            item for op in operations for item in _dependencies(binding.product, op, managed)
        )
        required = provider.placement.required(needed, traits)
        if required is None:
            raise _unsupported()
        return cls(
            binding, operations[0], permissions.role_id, permissions.grant_revision, require_schema,
            PlacementRequirement(
                binding.identity.resource, provider.profile_version, provider.placement.locality,
                needed, required,
            ),
            permissions,
        )

    def admit(self, current: OperationPlacement, provider: Registration) -> None:
        if self.revoked or current.revoked or current != self:
            raise TargetChangedError()
        self.requirement.require(provider.offer(current.binding.identity.resource))
