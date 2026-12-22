"""Operation-scoped access to one authorized, immutable SQLite snapshot."""

from __future__ import annotations

from collections.abc import Callable
from contextlib import AbstractContextManager, nullcontext
from dataclasses import dataclass
from typing import TYPE_CHECKING, ClassVar

from pydantic import ValidationError

from schemii.common.backends import (
    BackendUnavailableError,
    TargetIdentity,
    TargetOperation,
    TargetResource,
)
from schemii.common.connections.models import (
    ManagedSnapshotProfile,
    ResolvedManagedSnapshot,
)
from schemii.common.connections.operations import TargetBinding, TargetChangedError
from schemii.common.connections.policy import ConnectionTargetForbiddenError

if TYPE_CHECKING:
    from .catalog import SQLiteCatalog
    from .reader import ReadBudget, ReadResult, SnapshotReader

_CheckScope = Callable[[], AbstractContextManager[object]]


@dataclass(frozen=True)
class SnapshotRuntime:
    reader: SnapshotReader
    operation: TargetOperation
    check: Callable[[], TargetBinding]
    budget: ReadBudget


@dataclass(frozen=True)
class SnapshotTestResult:
    database: str
    server_version: str
    ok: bool = True


@dataclass(frozen=True)
class SnapshotNamespace:
    name: str = "main"
    system: bool = False


class SQLiteAdapter:
    """The reader owns admission, the pinned transaction and its cleanup."""

    profile_type: ClassVar[type] = ManagedSnapshotProfile
    resolved_type: ClassVar[type] = ResolvedManagedSnapshot
    profile_version: ClassVar[int] = 1
    operations: ClassVar[frozenset[TargetOperation]] = frozenset(
        {
            TargetOperation.ASSIGN_ROLE,
            TargetOperation.TEST_CONNECTION,
            TargetOperation.LIST_NAMESPACES,
            TargetOperation.INSPECT_CATALOG,
            TargetOperation.BROWSE_ROWS,
            TargetOperation.CONSOLE_READ,
            TargetOperation.CSV_EXPORT,
        }
    )

    def __init__(
        self, target: ResolvedManagedSnapshot, runtime: SnapshotRuntime
    ) -> None:
        if type(runtime) is not SnapshotRuntime:
            raise BackendUnavailableError()
        self._target = target
        self._runtime = runtime

    @staticmethod
    def identity_for(
        profile: ManagedSnapshotProfile | ResolvedManagedSnapshot,
    ) -> TargetIdentity:
        if type(profile) not in (ManagedSnapshotProfile, ResolvedManagedSnapshot):
            raise BackendUnavailableError()
        try:
            # Even frozen models can be copied with unchecked field updates.
            profile = type(profile).model_validate(profile)
        except ValidationError:
            raise BackendUnavailableError() from None
        return TargetIdentity(
            resource=TargetResource(
                "sqlite", (profile.snapshot_id,), profile.generation
            ),
            owner_id=profile.owner_id,
            profile_id=profile.id,
            revision=profile.revision,
            role=profile.mode,
        )

    @property
    def identity(self) -> TargetIdentity:
        return self.identity_for(self._target)

    def _require_operation(self, operation: TargetOperation) -> None:
        if operation is not self._runtime.operation or operation not in self.operations:
            raise ConnectionTargetForbiddenError(
                "The requested operation is not authorized.",
                code="target_operation_forbidden",
            )

    def _probe(self, operation: TargetOperation) -> str:
        self._require_operation(operation)
        return self._runtime.reader.probe(
            self._runtime.check,
            expected_sha256=self._target.sha256,
            deadline=self._runtime.budget.deadline,
            cancel=self._runtime.budget.cancel,
        )

    def test_connection(self) -> SnapshotTestResult:
        version = self._probe(TargetOperation.TEST_CONNECTION)
        return SnapshotTestResult(self._target.name, version)

    def validate_grant(self) -> None:
        # A readable file may still be locked or unavailable to SQLite.
        self._probe(TargetOperation.ASSIGN_ROLE)

    def list_namespaces(self) -> tuple[SnapshotNamespace, ...]:
        self._probe(TargetOperation.LIST_NAMESPACES)
        return (SnapshotNamespace(),)

    def inspect_catalog(self, namespace: str) -> SQLiteCatalog:
        self._require_operation(TargetOperation.INSPECT_CATALOG)
        if namespace != "main":
            raise ConnectionTargetForbiddenError(
                "Snapshots expose only the main namespace.",
                code="target_operation_unsupported",
            )
        return self._runtime.reader.inspect_catalog(
            self._runtime.check,
            expected_sha256=self._target.sha256,
            deadline=self._runtime.budget.deadline,
            cancel=self._runtime.budget.cancel,
        )

    def _read_check(
        self, guard: Callable[[], None], check_scope: _CheckScope
    ) -> Callable[[], TargetBinding]:
        def check() -> TargetBinding:
            # Let the owner observe loss at every native checkpoint, before
            # the reader strips diagnostics and before a later regrant.
            with check_scope():
                binding = self._runtime.check()
                if binding.product != "schemii" or binding.identity != self.identity:
                    raise TargetChangedError()
                guard()
                return binding

        return check

    def browse(
        self,
        catalog: SQLiteCatalog,
        table: str,
        *,
        guard: Callable[[], None],
        check_scope: _CheckScope = nullcontext,
    ) -> tuple[ReadResult, bool, bool]:
        from .browse import compile_browse
        from .reader import SnapshotReadError

        self._require_operation(TargetOperation.BROWSE_ROWS)
        if catalog.identity != self.identity:
            raise SnapshotReadError("snapshot_stale")
        plan = compile_browse(catalog, table)
        result = self._runtime.reader.read(
            self._read_check(guard, check_scope),
            plan.sql,
            plan.parameters,
            expected_sha256=self._target.sha256,
            deadline=self._runtime.budget.deadline,
            cancel=self._runtime.budget.cancel,
        )
        return result, plan.possibly_incomplete(result), plan.stable_key

    def query(
        self,
        sql: str,
        *,
        guard: Callable[[], None],
        check_scope: _CheckScope = nullcontext,
    ) -> ReadResult:
        self._require_operation(TargetOperation.CONSOLE_READ)
        return self._runtime.reader.read(
            self._read_check(guard, check_scope),
            sql,
            (),
            expected_sha256=self._target.sha256,
            deadline=self._runtime.budget.deadline,
            cancel=self._runtime.budget.cancel,
        )
