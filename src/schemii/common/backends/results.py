"""Bounded statement and row values, independent of a native connection."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .console import ConsoleResultColumn
    from .schema import SchemaModel


@dataclass(frozen=True, slots=True, repr=False)
class Statement:
    """SQL stays untouched. The dialect owns placeholders and native validation."""

    sql: str
    parameters: tuple[object, ...] = ()

    def __post_init__(self) -> None:
        object.__setattr__(self, "parameters", tuple(self.parameters))


Row = tuple[object, ...]


@dataclass(frozen=True, slots=True, repr=False)
class QueryResult:
    """Column labels can repeat. Match cells by position, never by name."""

    statement_index: int
    command: str
    columns: tuple[ConsoleResultColumn, ...]
    rows: tuple[Row, ...]
    truncated: bool
    row_count: int | None = None
    replayable: bool = False

    def __post_init__(self) -> None:
        object.__setattr__(self, "columns", tuple(self.columns))
        object.__setattr__(self, "rows", tuple(tuple(row) for row in self.rows))


@dataclass(frozen=True, slots=True, repr=False)
class BrowseRequest:
    table: str
    offset: int = 0
    limit: int = 50
    schema: SchemaModel | None = None


@dataclass(frozen=True, slots=True, repr=False)
class TableAccess:
    name: str
    stable_key: bool
    key: str | None = None
    reason: str | None = None


@dataclass(frozen=True, slots=True, repr=False)
class RowPage:
    table: TableAccess
    result: QueryResult
    has_more: bool
    row_reasons: tuple[str | None, ...] = ()
    truncated: tuple[tuple[int | None, ...], ...] = ()

    def __post_init__(self) -> None:
        object.__setattr__(self, "row_reasons", tuple(self.row_reasons))
        object.__setattr__(
            self, "truncated", tuple(tuple(row) for row in self.truncated)
        )


@dataclass(frozen=True, slots=True, repr=False)
class EditableField:
    name: str
    kind: str | None
    nullable: bool | None


@dataclass(frozen=True, slots=True, repr=False)
class EditableRow:
    result: QueryResult
    fields: tuple[EditableField, ...]
    schema_fingerprint: str
    row_digest: str

    def __post_init__(self) -> None:
        object.__setattr__(self, "fields", tuple(self.fields))


@dataclass(frozen=True, slots=True, repr=False)
class RowPatch:
    table: str
    key: str
    schema_fingerprint: str
    row_digest: str
    changes: Mapping[str, tuple[str, str | None]] = field(hash=False)

    def __post_init__(self) -> None:
        frozen = {name: (kind, value) for name, (kind, value) in self.changes.items()}
        object.__setattr__(self, "changes", MappingProxyType(frozen))


@dataclass(frozen=True, slots=True, repr=False)
class UpdateOutcome:
    """The row read back from a confirmed update. Durability belongs to the owner."""

    row: EditableRow
