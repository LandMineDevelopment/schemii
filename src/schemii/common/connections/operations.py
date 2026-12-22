"""Operation checks shared by saved targets. Product and native grants still apply."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from schemii.common.backends import TargetIdentity, TargetOperation

from .models import ResolvedPostgresConnection
from .policy import ConnectionTargetForbiddenError
from .store import ConnectionNotFoundError

if TYPE_CHECKING:
    from schemii.common.postgres.adapter import PostgresAdapter
    from schemii.common.sqlite.adapter import SQLiteAdapter
    from schemii.common.sqlite.working import WorkingAdapter


@dataclass(frozen=True)
class TargetBinding:
    """Evidence to compare after waiting, for retained work or before delivery."""

    actor_id: str
    product: str
    identity: TargetIdentity

    def require_current(self, current: TargetBinding) -> None:
        if current != self:
            raise TargetChangedError()


class TargetChangedError(ConnectionNotFoundError):
    """A still-visible target no longer matches the caller's evidence."""

    code = "target_changed"

    def __init__(self) -> None:
        super().__init__("The database target changed. Reload the connection.")


@dataclass(frozen=True)
class AuthorizedTarget:
    """One live use only. Keep just the binding for subsequent rechecks."""

    binding: TargetBinding
    operation: TargetOperation
    connection: ResolvedPostgresConnection = field(repr=False)
    backend: PostgresAdapter = field(repr=False)


@dataclass(frozen=True)
class AuthorizedSnapshot:
    """Discovery only. Neither a driver connection nor a resolved record escapes."""

    binding: TargetBinding
    operation: TargetOperation
    backend: SQLiteAdapter = field(repr=False)


@dataclass(frozen=True)
class AuthorizedWorking:
    binding: TargetBinding
    operation: TargetOperation
    backend: WorkingAdapter = field(repr=False)
    allow_row_updates: bool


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
