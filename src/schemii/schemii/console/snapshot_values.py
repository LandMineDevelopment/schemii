"""Format private SQLite results without a database handle.

Names are labels only. Both pages and CSV preserve column positions, including
duplicate aliases. The caller checks ownership and expiry before delivery.
"""

from __future__ import annotations

from collections.abc import Callable, Iterator
import csv
import math
import re
from typing import Literal

from pydantic import Field

from schemii.common.api.models import ApiModel
from schemii.common.backends.files import (
    MAX_COLUMNS, MAX_ROWS, MAX_VALUE, Scalar as SQLiteValue, SnapshotReadError, size,
)
from schemii.common.backends.results import QueryResult, Row

PAGE_LIMIT = 100
CSV_LIMIT = 4 * 1024 * 1024
_PREVIEW_BYTES = 32
_Check = Callable[[], None]
# Negative signs already receive formula protection. Match unsigned decimal
# and exponent forms without parsing, rounding or normalizing the original text.
_NUMERIC_TEXT = re.compile(
    r"(?:0|[1-9][0-9]*)(?:\.[0-9]+)?(?:[eE][+-]?[0-9]+)?|Infinity|NaN"
)


class Scalar(ApiModel):
    storage_class: Literal["integer", "real", "text", "null"]
    value: str | None = Field(repr=False)


class Blob(ApiModel):
    storage_class: Literal["blob"]
    preview_hex: str = Field(repr=False)
    byte_length: int
    truncated: bool


class _Payload(dict[str, object]):
    def __repr__(self) -> str:
        return "<private snapshot data>"


class _CSV(bytes):
    def __repr__(self) -> str:
        return "<private snapshot CSV>"

    __str__ = __repr__


def _validate(value: SQLiteValue) -> None:
    try:
        if size(value) > MAX_VALUE:
            raise SnapshotReadError("snapshot_limit")
    except UnicodeError:
        raise SnapshotReadError("snapshot_invalid") from None
    if type(value) is int and not -(2**63) <= value < 2**63:
        raise SnapshotReadError("snapshot_invalid")


def _columns(result: QueryResult, check: _Check) -> tuple[str, ...]:
    check()
    if (
        type(result) is not QueryResult
        or type(result.rows) is not tuple
        or type(result.columns) is not tuple
        or not result.columns
    ):
        raise SnapshotReadError("snapshot_invalid")
    if len(result.rows) > MAX_ROWS or len(result.columns) > MAX_COLUMNS:
        raise SnapshotReadError("snapshot_limit")
    names = tuple(column.name for column in result.columns)
    for name in names:
        check()
        if type(name) is not str:
            raise SnapshotReadError("snapshot_invalid")
        _validate(name)
    return names


def _values(row: Row, width: int, check: _Check) -> Iterator[SQLiteValue]:
    if type(row) is not tuple or len(row) != width:
        raise SnapshotReadError("snapshot_invalid")
    for value in row:
        check()
        if value is not None and not isinstance(value, (str, bytes, int, float)):
            raise SnapshotReadError("snapshot_denied")
        _validate(value)
        yield value


def _real(value: float) -> str:
    if math.isnan(value):
        return "NaN"
    if math.isinf(value):
        return "Infinity" if value > 0 else "-Infinity"
    return repr(value)


def _cell(value: SQLiteValue) -> _Payload:
    if value is None:
        return _Payload(storage_class="null", value=None)
    if type(value) is bytes:
        return _Payload(
            storage_class="blob",
            preview_hex=value[:_PREVIEW_BYTES].hex(),
            byte_length=len(value),
            truncated=len(value) > _PREVIEW_BYTES,
        )
    if type(value) is int:
        return _Payload(storage_class="integer", value=str(value))
    if type(value) is float:
        return _Payload(storage_class="real", value=_real(value))
    return _Payload(storage_class="text", value=value)


def format_rows(
    result: QueryResult, *, check: _Check, offset: int = 0, limit: int = PAGE_LIMIT
) -> list[list[_Payload]]:
    """Serialize already-windowed rows or a slice of a retained snapshot."""
    columns = _columns(result, check)
    total = len(result.rows)
    if (
        type(offset) is not int
        or not 0 <= offset <= total
        or type(limit) is not int
        or not 1 <= limit <= PAGE_LIMIT
    ):
        raise SnapshotReadError("snapshot_invalid")
    rows = [
        [_cell(value) for value in _values(row, len(columns), check)]
        for row in result.rows[offset : offset + limit]
    ]
    check()
    return rows


def format_page(
    result: QueryResult, *, offset: int, limit: int, check: _Check
) -> dict[str, object]:
    """Return a positional JSON page. Counts and has_more cover retained rows only."""
    rows = format_rows(result, check=check, offset=offset, limit=limit)
    total = len(result.rows)
    return _Payload(
        columns=[column.name for column in result.columns],
        rows=rows,
        offset=offset,
        limit=limit,
        total_rows=total,
        has_more=offset + len(rows) < total,
    )


def _text(value: str) -> str:
    # Protect formulas even behind leading whitespace, BOMs and controls.
    start = value.lstrip()
    protect = value.startswith(("'", "\t", "\r", "\n")) or (
        start and (not start[0].isprintable() or start[0] in "=+-@＝＋－＠")
    )
    escaped = value.replace("\\", "\\\\").replace("\0", "\\0")
    return "'" + escaped if protect else escaped


def _field(value: SQLiteValue) -> str:
    if value is None:
        return "\\N"
    if type(value) is bytes:
        return "\\x" + value.hex()
    if type(value) is str:
        if _NUMERIC_TEXT.fullmatch(value):
            return "'" + value
        return _text(value)
    if type(value) is float:
        return _real(value)
    return str(value)


class _Buffer:
    """csv.writer sends one complete record to write at a time."""

    def __init__(self, limit: int):
        self.limit = limit
        self.data = bytearray()

    def write(self, record: str) -> None:
        encoded = record.encode("utf-8")
        if len(self.data) + len(encoded) > self.limit:
            raise SnapshotReadError("snapshot_limit")
        self.data.extend(encoded)


def format_csv(
    result: QueryResult, *, check: _Check, max_bytes: int = CSV_LIMIT
) -> bytes:
    r"""Encode all retained rows or raise. UTF-8, comma, CRLF, all fields quoted.

    Quotes double. NULL is \N and BLOB is \x followed by full lowercase hex.
    In text (including headers), backslashes double and NUL becomes \0.
    Prefix a single quote to formula-like text, leading tabs/newlines and
    literal leading single quotes. Also prefix text cells that look like
    emitted numbers (including Infinity and NaN). Remove exactly one leading
    quote to recover escaped text. Numeric fields never receive that prefix.
    """
    if type(max_bytes) is not int or not 1 <= max_bytes <= CSV_LIMIT:
        raise SnapshotReadError("snapshot_invalid")
    columns = _columns(result, check)
    output = _Buffer(max_bytes)
    writer = csv.writer(output, quoting=csv.QUOTE_ALL, lineterminator="\r\n")
    writer.writerow(_text(name) for name in columns)
    for row in result.rows:
        writer.writerow(_field(value) for value in _values(row, len(columns), check))
    check()
    return _CSV(output.data)
