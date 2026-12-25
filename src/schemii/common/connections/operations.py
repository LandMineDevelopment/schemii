"""Evidence and authority for one saved target operation."""

from __future__ import annotations

from collections.abc import Callable
from contextlib import AbstractContextManager, nullcontext
from dataclasses import KW_ONLY, dataclass, field
from threading import Event
from typing import TYPE_CHECKING

from schemii.common.backends import TargetIdentity, TargetOperation

from .policy import ConnectionTargetForbiddenError
from .store import ConnectionNotFoundError

if TYPE_CHECKING:
    from schemii.common.backends.adapter import DatabaseAdapter
    from schemii.common.backends.budgets import ReadCancellation


@dataclass(frozen=True)
class TargetBinding:
    """Evidence to compare after waiting, for retained work or before delivery."""

    actor_id: str
    product: str
    identity: TargetIdentity

    def require_current(self, current: TargetBinding) -> None:
        if type(current) is not TargetBinding or current != self:
            raise TargetChangedError()


class TargetChangedError(ConnectionNotFoundError):
    """A still-visible target no longer matches the caller's evidence."""

    code = "target_changed"

    def __init__(self) -> None:
        super().__init__("The database target changed. Reload the connection.")


@dataclass(frozen=True, slots=True)
class TargetPermissions:
    """Additional grant evidence. Never infer a grant from adapter capabilities."""

    allow_row_updates: bool = False

    def __post_init__(self) -> None:
        if type(self.allow_row_updates) is not bool:
            raise TargetChangedError()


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
    commit_guard: Callable[[], AbstractContextManager[Callable[[], None] | None]] = (
        field(default=nullcontext, repr=False)
    )
    permissions: TargetPermissions = TargetPermissions()
    _closed: Event = field(default_factory=Event, repr=False, init=False)

    def recheck(self) -> TargetBinding:
        if self._closed.is_set():
            raise TargetChangedError()
        current = self.check()
        self.binding.require_current(current)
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


def require_operation(
    product: str,
    operation: TargetOperation,
    supported: frozenset[TargetOperation],
    *,
    managed: bool,
) -> None:
    if not isinstance(operation, TargetOperation) or operation not in supported:
        raise ConnectionTargetForbiddenError(
            "The requested operation is not supported by this database.",
            code="target_operation_unsupported",
        )
    if operation not in _PRODUCT_OPERATIONS.get(product, ()) or (
        managed
        and product in {"schemoo", "schemer"}
        and operation is TargetOperation.INSPECT_CATALOG
    ):
        raise ConnectionTargetForbiddenError(
            "The requested operation is not allowed for this database.",
            code="target_operation_forbidden",
        )
