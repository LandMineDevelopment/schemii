"""Target contracts. Optional traits are exposed only by supporting sessions."""

from __future__ import annotations

from collections.abc import Callable, Iterable, Iterator, Sequence
from contextlib import AbstractContextManager
from dataclasses import dataclass
from datetime import datetime
from typing import TYPE_CHECKING, Literal, Protocol, runtime_checkable

if TYPE_CHECKING:
    from sqlglot import exp

    from . import TargetIdentity, TargetOperation
    from .analysis import (
        QueryAnalysis,
        RoutineDefinition,
        TriggerDefinition,
        TypeDefinition,
    )
    from .console import ConsoleResultColumn, ConsoleTransactionScript
    from .results import (
        BrowseRequest,
        EditableRow,
        QueryResult,
        Row,
        RowPage,
        RowPatch,
        Statement,
        UpdateOutcome,
    )
    from .schema import ReadableSchema, SchemaModel


@dataclass(frozen=True, slots=True)
class ConnectionTest:
    database: str
    server_version: str
    ok: bool = True


@dataclass(frozen=True, slots=True)
class Namespace:
    name: str
    system: bool = False


@runtime_checkable
class Dialect(Protocol):
    """Offline provider operations. No resolved target or live runtime required."""

    @property
    def engine(self) -> str: ...

    @property
    def version(self) -> int: ...

    @property
    def supports_analyze(self) -> bool: ...

    def load_schema(self, payload: str | bytes) -> SchemaModel: ...

    def dump_schema(self, schema: SchemaModel) -> str: ...

    def schema_document(self, schema: SchemaModel) -> dict[str, object]: ...

    def relation_document(
        self, schema: SchemaModel, name: str
    ) -> dict[str, object]: ...

    def quote_identifier(self, name: str) -> str: ...

    def paginate(self, query: str, limit: int, offset: int) -> str: ...

    def compile(
        self,
        request: exp.Select,
        parameters: tuple[object, ...] = (),
        *,
        catalog_fingerprint: str | None = None,
    ) -> Statement: ...

    def bucket_time(
        self,
        expr: exp.Expression,
        unit: str,
        zone: str,
        kind: str,
        *,
        week_start: str = "monday",
    ) -> exp.Expression: ...

    def validate_read_only(
        self, statements: list[str], *, statement_limit: int
    ) -> tuple[str, ...]: ...


@runtime_checkable
class AnalyticsDialect(Dialect, Protocol):
    @property
    def supports_list_aggregate(self) -> bool: ...

    def comparison_group(self, kind: str) -> str:
        """Types in the same nonempty group support equality without casts."""
        ...

    def display_sql(self, statement: Statement) -> str: ...

    def comparable_types(self, left: str, right: str) -> bool: ...

    def previous_period(
        self, expr: exp.Expression, unit: str, *, prior_year: bool, week_start: str
    ) -> exp.Expression: ...

    def exact_numeric(self, expr: exp.Expression) -> exp.Expression: ...

    def measure_ratio(
        self, numerator: exp.Expression, denominator: exp.Expression
    ) -> exp.Expression:
        """Divide completed aggregates, preserving fractions and NULL for a zero divisor."""
        ...

    def ordered_value(self, expr: exp.Expression, kind: str) -> exp.Expression: ...

    def contains_date(
        self, expr: exp.Expression, value: exp.Expression
    ) -> exp.Expression: ...

    def list_aggregate(
        self, expr: exp.Expression, delimiter: exp.Expression, *, distinct: bool
    ) -> exp.Expression: ...


def numeric_ratio(numerator: exp.Expression, denominator: exp.Expression) -> exp.Expression:
    """For dialects with fractional division and ordered numeric infinity/NaN."""
    from sqlglot import exp

    quotient = exp.Div(
        this=numerator.copy(),
        expression=exp.Nullif(this=denominator.copy(), expression=exp.Literal.number(0)),
        typed=True,
    )
    finite = exp.LT(this=exp.Abs(this=quotient.copy()), expression=exp.Literal.string("Infinity"))
    return exp.Case(ifs=[exp.If(this=finite, true=quotient)])


@runtime_checkable
class AnalysisDialect(Dialect, Protocol):
    def validate_identifier(self, value: str) -> str: ...

    def analyze_definition(
        self,
        kind: str,
        source: str,
        *,
        namespace: str = "desired",
        relations: Iterable[dict[str, object]] = (),
    ) -> QueryAnalysis | TypeDefinition | RoutineDefinition | TriggerDefinition: ...

    def referenced_relations(
        self, definition: str, *, current_namespace: str = "desired"
    ) -> list[tuple[str, str]]: ...


@runtime_checkable
class ConsoleDialect(Dialect, Protocol):
    def query_authorities(self, sql: str) -> tuple[str, ...]: ...

    def build_explain_sql(self, sql: str, analyze: bool = False) -> str: ...

    def validate_transaction(
        self, statements: list[str], *, statement_limit: int
    ) -> ConsoleTransactionScript: ...

    def split_script(self, text: str) -> tuple[tuple[str, ...], str | None]: ...

    def transaction_control(self, text: str) -> bool: ...

    def transaction_action(self, text: str) -> str | None: ...

    def transaction_actions(self, text: str) -> tuple[str, ...] | None: ...

    def transaction_sql(self, action: str) -> str: ...

    def plan_sample(
        self,
        columns: Sequence[ConsoleResultColumn],
        rows: Sequence[Sequence[object]],
        *,
        max_rows: int,
    ) -> list | None: ...

    def validate_bulk(self, text: str, *, statement_limit: int) -> tuple[str, ...]: ...

    def valid_copy(self, text: str, direction: str) -> bool: ...

    def copy_can_write(self, text: str) -> bool: ...

    def build_raw_explain_sql(self, text: str, analyze: bool = False) -> str: ...


class DatabaseAdapter(Protocol):
    """Bound to one authorized operation. No native handles or credentials."""

    @property
    def identity(self) -> TargetIdentity: ...

    @property
    def database(self) -> str: ...

    @property
    def operations(self) -> frozenset[TargetOperation]: ...

    @property
    def dialect(self) -> Dialect: ...

    def test_connection(self) -> ConnectionTest: ...

    def validate_grant(self) -> None: ...

    def list_namespaces(self) -> tuple[Namespace, ...]: ...

    def session(
        self, namespace: str, *, limits: object | None = None
    ) -> AbstractContextManager[DatabaseSession]: ...


class DatabaseSession(Protocol):
    """The engine checks the bound operation before native acquisition."""

    def inspect_catalog(self) -> SchemaModel: ...

    def inspect_readable(self) -> ReadableSchema: ...

    def execute(self, statements: tuple[Statement, ...]) -> tuple[QueryResult, ...]: ...

    def browse(self, request: BrowseRequest) -> RowPage: ...

    def row(self, table: str, key: str) -> EditableRow: ...

    def update_row(self, patch: RowPatch) -> UpdateOutcome: ...

    def explain(
        self, statement: Statement, *, analyze: bool = False
    ) -> QueryResult: ...

    def cancel(self) -> None: ...


class _Lease(Protocol):
    """Every action requires a newly authorized session except owner cleanup."""

    def activity(
        self, *, session: DatabaseSession, started_before: datetime
    ) -> dict: ...

    def cancel(self) -> None: ...

    def close(self) -> None: ...


class RetainedRead(_Lease, Protocol):
    @property
    def results(self) -> tuple[QueryResult, ...]: ...

    def page(
        self,
        statement_index: int,
        offset: int,
        page_size: int,
        *,
        session: DatabaseSession,
    ) -> tuple[Row, ...]: ...

    def export_page(
        self,
        statement_index: int,
        offset: int,
        page_size: int,
        *,
        session: DatabaseSession,
    ) -> tuple[Row, ...]: ...

    def has_buffered_rows(
        self, statement_index: int, *, session: DatabaseSession
    ) -> bool: ...

    def observation_snapshot(self) -> dict: ...


@runtime_checkable
class RetainedSession(Protocol):
    def open_read(
        self,
        statements: tuple[Statement, ...],
        *,
        page_memory_bytes: int,
        on_started: Callable[[RetainedRead], bool] | None = None,
        explain_analyze: bool | None = None,
    ) -> RetainedRead: ...


class ManagedTransaction(_Lease, Protocol):
    def execute(
        self, statements: tuple[Statement, ...], *, session: DatabaseSession
    ) -> tuple[QueryResult, ...]: ...

    def commit(self, *, session: DatabaseSession) -> None: ...

    def rollback(self) -> None: ...


class RawSession(_Lease, Protocol):
    @property
    def transaction_status(self) -> str: ...

    def begin_operation(self) -> None: ...

    def begin(self, *, session: DatabaseSession) -> dict: ...

    def execute(
        self,
        statement: str,
        publish: Callable[[dict], None],
        *,
        session: DatabaseSession,
        notices: list[dict] | None = None,
    ) -> dict: ...

    def commit(self, *, session: DatabaseSession) -> dict: ...

    def rollback(self) -> None: ...


@runtime_checkable
class CopyAccess(Protocol):
    """Each dispatch must also check the direction-specific transfer grant."""

    def copy_upload(
        self, statement: str, chunks: Iterable[bytes], *, session: DatabaseSession
    ) -> dict: ...

    def copy_download(
        self, statement: str, *, session: DatabaseSession
    ) -> Iterator[bytes]: ...


@runtime_checkable
class RawAccess(Protocol):
    def open_transaction(self) -> ManagedTransaction: ...

    def raw(
        self, autocommit: bool, *, row_limit: int, byte_limit: int
    ) -> RawSession: ...


@dataclass(frozen=True, slots=True)
class BulkEvidence:
    """Opaque private provider proof for one transaction on one physical target."""

    identity: str
    transaction_id: str


@dataclass(frozen=True, slots=True)
class BulkOutcome:
    evidence: BulkEvidence
    status: Literal["committed", "aborted", "in progress"]


class BulkTransaction(Protocol):
    """One batch. No general session, raw SQL transaction control or COPY."""

    @property
    def evidence(self) -> BulkEvidence: ...

    @property
    def commit_dispatched(self) -> bool: ...

    def execute(self, statements: tuple[Statement, ...]) -> tuple[QueryResult, ...]: ...

    def commit(self) -> None: ...

    def rollback(self) -> None: ...

    def close(self) -> None: ...


@runtime_checkable
class BulkSession(Protocol):
    def bulk_identity(self) -> str: ...

    def bulk_transaction(self, expected_identity: str) -> BulkTransaction: ...

    def bulk_outcome(self, transaction_id: str) -> BulkOutcome: ...
