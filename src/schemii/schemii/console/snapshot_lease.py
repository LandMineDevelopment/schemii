"""One immutable snapshot result and the requests still using it."""

from __future__ import annotations

from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
import re
from typing import ParamSpec, TypeVar

from schemii.common.backends import TargetOperation
from schemii.common.backends.budgets import ReadBudget, ReadCancellation
from schemii.common.backends.files import SnapshotError, SnapshotReadError
from schemii.common.backends.results import QueryResult
from schemii.common.connections.admission import Claims
from schemii.common.connections.operations import (
    TargetBinding,
    TargetChangedError,
    TargetPermissions,
)
from schemii.schemii.workspaces.snapshot_models import valid_snapshot_binding


@dataclass(frozen=True, slots=True, repr=False)
class ReadScope:
    workspace_id: str
    binding: TargetBinding
    fingerprint: str
    permissions: TargetPermissions


@dataclass(frozen=True, slots=True, repr=False)
class ReadReceipt:
    read_id: str
    expires_in_seconds: int


@dataclass(frozen=True, slots=True, repr=False)
class RetainedRead:
    result: QueryResult
    truncated: bool = False
    stable_key: bool = False


Grants = Callable[[set[str]], dict[str, Iterator[tuple[str, dict]]]]
Check = Callable[[TargetOperation, bool, ReadBudget], ReadScope]
Run = Callable[[ReadScope, ReadBudget], RetainedRead]


@dataclass(slots=True, repr=False)
class Handle:
    read_id: str
    actor: str
    workspace: str
    operation: TargetOperation
    expires: float
    scope: ReadScope | None = None
    pending_binding: TargetBinding | None = None
    retained: RetainedRead | None = None
    claim: Claims | None = None
    size: int = 0
    active: list[ReadCancellation] = field(default_factory=list)
    retired: bool = False
    revoked: bool = False

    @property
    def binding(self) -> TargetBinding | None:
        return self.scope.binding if self.scope else self.pending_binding

    def authorize(
        self, check: Check, budget: ReadBudget, *, export: bool = False
    ) -> ReadScope:
        """Each callback must freshly check session, saved catalog, grant and file."""
        budget.check()
        current = invoke(check, self.operation, export, budget)
        budget.check()
        if (
            type(current) is not ReadScope
            or type(current.workspace_id) is not str
            or current.workspace_id != self.workspace
            or type(current.binding) is not TargetBinding
            or not valid_snapshot_binding(self.actor, current.binding)
            or type(current.permissions) is not TargetPermissions
            or current.permissions.role_id is None
            or type(current.fingerprint) is not str
            or not re.fullmatch("[0-9a-f]{64}", current.fingerprint)
            or (self.scope is not None and current != self.scope)
        ):
            raise SnapshotReadError("snapshot_stale")
        return current


@dataclass(slots=True, repr=False)
class ReadPublication:
    """Transfer the admitted lease from a worker to its HTTP response."""

    lease: tuple[Handle, ReadBudget] | None = None
    export: bool = False

    def authorize(self, check: Check) -> None:
        assert self.lease is not None
        handle, active = self.lease
        handle.authorize(check, active, export=self.export)


_Args = ParamSpec("_Args")
_Return = TypeVar("_Return")


def invoke(
    callback: Callable[_Args, _Return], *args: _Args.args, **kwargs: _Args.kwargs
) -> _Return:
    """Neither callback diagnostics nor chained driver errors may escape."""
    try:
        return callback(*args, **kwargs)
    except (SnapshotReadError, SnapshotError) as error:
        code = error.code
    except TargetChangedError:
        code = "snapshot_stale"
    except MemoryError:
        code = "snapshot_limit"
    except Exception:
        code = "snapshot_denied"
    # Raise outside the handler to avoid retaining the private exception.
    raise SnapshotReadError(code) from None


def interrupt(signals: list[ReadCancellation]) -> None:
    # A broken driver interrupt must not prevent signalling the other leases.
    failed = False
    for signal in signals:
        try:
            signal.cancel()
        except Exception:
            failed = True
    if failed:
        raise SnapshotReadError("sqlite_unavailable") from None
