"""Bound positional results before releasing a DuckDB connection."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, time
from decimal import Decimal
import json
from math import isfinite
from sys import getsizeof
from typing import TYPE_CHECKING, cast
from uuid import UUID

from schemii.common.backends.budgets import ReadBudget
from schemii.common.backends.console import ConsoleResultColumn
from schemii.common.backends.files import (
    MAX_BYTES,
    MAX_COLUMNS,
    MAX_ROWS,
    MAX_VALUE,
    Scalar,
    SnapshotReadError,
    csv_field,
    csv_header,
    result_bytes,
    size,
)
from schemii.common.backends.results import QueryResult, Row

from .schema import family

if TYPE_CHECKING:
    from duckdb import DuckDBPyConnection


def scalar(value: object) -> Scalar:
    """The managed file API admits only signed 64-bit integers, floats and text/blob."""
    if type(value) is bool:
        return "true" if value else "false"
    if type(value) is int and not -(2**63) <= value < 2**63:
        return str(value)
    if type(value) in (Decimal, UUID):
        return str(value)
    if isinstance(value, (datetime, date, time)):
        return value.isoformat()
    if value is None or type(value) in (int, float, str, bytes):
        return cast(Scalar, value)
    raise SnapshotReadError("snapshot_denied")


def _cell(value: Scalar, export: bool) -> Scalar:
    if type(value) is int and abs(value) < 2**53:
        return value
    if type(value) is float and isfinite(value):
        return value
    if not export and (value is None or type(value) is str):
        return value
    return csv_field(value)


def project(row: Row, *, export: bool) -> Row:
    return tuple(_cell(cast(Scalar, value), export) for value in row)


def _encoded(row: Row) -> int:
    # JSON quoting also bounds doubled quotes in a CSV record, including CRLF.
    return len(json.dumps(row, ensure_ascii=False, allow_nan=False).encode()) + 2


def _width(value: Scalar) -> int:
    width = size(value)
    if width > MAX_VALUE:
        raise SnapshotReadError("snapshot_limit")
    return width


@dataclass
class Allowance:
    """One batch shares row, payload, heap and delivery limits across statements."""

    memory: int = 4 * MAX_BYTES
    encoded: int | None = None
    rows: int = MAX_ROWS
    payload: int = MAX_BYTES
    preview: bool = False

    def header(self, index: int, columns: tuple[ConsoleResultColumn, ...]) -> None:
        labels = tuple(col.name for col in columns)
        empty = QueryResult(index, "SELECT", columns, (), False)
        self.memory -= result_bytes(empty) + getsizeof(empty) + 32
        self.payload -= sum(map(_width, labels))
        if self.memory < 0 or self.payload < 0:
            raise SnapshotReadError("snapshot_limit")
        if self.encoded is not None:
            self.encoded -= max(
                _encoded(labels), _encoded(tuple(map(csv_header, labels)))
            )
            if self.encoded < 0:
                raise SnapshotReadError("snapshot_limit")

    def take(self, row: tuple[Scalar, ...]) -> bool:
        width = sum(map(_width, row))
        charge = getsizeof(row) + sum(map(getsizeof, row)) + 8
        if not self.rows or width > self.payload or charge > self.memory:
            if self.preview:
                return False
            raise SnapshotReadError("snapshot_limit")
        if self.encoded is not None:
            encoded = max(_encoded(project(row, export=mode)) for mode in (False, True))
            if encoded > self.encoded:
                if self.preview:
                    return False
                raise SnapshotReadError("snapshot_limit")
            self.encoded -= encoded
        self.rows -= 1
        self.payload -= width
        self.memory -= charge
        return True


def fetch(
    connection: DuckDBPyConnection,
    budget: ReadBudget,
    *,
    limit: int = MAX_ROWS,
    index: int = 0,
    allowance: Allowance | None = None,
) -> QueryResult:
    """Fetch the current result with one lookahead, preserving duplicate aliases."""
    budget.check()
    description = connection.description
    if not description or len(description) > MAX_COLUMNS:
        raise SnapshotReadError("snapshot_limit")
    metadata = []
    for name, kind, *_ in description:
        # Check before fetching: the driver can lose precision or require
        # optional dependencies for unsupported types (e.g. TIMESTAMPTZ).
        if family(str(kind)) == "unknown":
            raise SnapshotReadError("snapshot_denied")
        _width(name)
        metadata.append(ConsoleResultColumn(name=name, data_type=str(kind)))
    columns = tuple(metadata)
    remaining = allowance if allowance is not None else Allowance()
    remaining.header(index, columns)
    rows: list[Row] = []
    while True:
        budget.check()
        raw = connection.fetchone()
        if raw is None:
            break
        if len(rows) == limit:
            break
        row = tuple(map(scalar, raw))
        if not remaining.take(row):
            break
        rows.append(row)
    budget.check()
    return QueryResult(
        index, "SELECT", columns, tuple(rows), raw is not None, len(rows)
    )
