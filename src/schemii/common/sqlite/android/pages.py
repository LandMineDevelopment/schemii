"""Paired v1 browse and editable-row documents for the SQLite owner."""

from __future__ import annotations

from schemii.common.backends.console import ConsoleResultColumn
from schemii.common.backends.files import (
    MAX_BYTES,
    MAX_COLUMNS,
    MAX_ROWS,
    MAX_VALUE,
    size,
)
from schemii.common.backends.results import (
    EditableField,
    EditableRow,
    QueryResult,
    RowPage,
    TableAccess,
)

from ..catalog import _fold
from ..working_rows import _NO_FIELDS, _TOO_LARGE, _digest
from .fields import digest, fields, integer, require
from .frames import pack_value, unpack_value
from .operations import _columns, _text


def _budget(columns: list, count: int | None, length: int, truncated: bool) -> int:
    remaining = MAX_BYTES - _columns(columns)
    require(remaining >= 0 and length <= MAX_ROWS)
    # SELECT * from a single table has no aliases to disambiguate.
    require(len(set(map(_fold, columns))) == len(columns))
    require(count is None or integer(count, length, length))
    require(type(truncated) is bool and (not truncated or length > 0))
    return remaining


def _charge(remaining: int, row: tuple) -> int:
    # Tagged booleans are valid parameters, never SQLite storage classes.
    require(all(type(value) is not bool for value in row))
    remaining -= sum(map(size, row))
    require(remaining >= 0)
    return remaining


def _encode_result(result: QueryResult) -> dict:
    # Only SQLite's single, non-replayable SELECT can produce these records.
    require(type(result) is QueryResult and integer(result.statement_index, 0, 0))
    require(result.command == "SELECT" and result.replayable is False)
    require(1 <= len(result.columns) <= MAX_COLUMNS)
    require(
        all(
            type(column) is ConsoleResultColumn and column.data_type == "dynamic"
            for column in result.columns
        )
    )
    columns = [column.name for column in result.columns]
    count = result.row_count
    remaining = _budget(columns, count, len(result.rows), result.truncated)
    rows = []
    for row in result.rows:
        require(len(row) == len(columns))
        rows.append(list(map(pack_value, row)))
        remaining = _charge(remaining, row)
    return dict(columns=columns, rows=rows, rowCount=count, truncated=result.truncated)


def _decode_result(doc: dict) -> QueryResult:
    fields(doc, "columns", "rows", "rowCount", "truncated")
    columns, rows = doc["columns"], doc["rows"]
    count, truncated = doc["rowCount"], doc["truncated"]
    require(type(rows) is list)
    remaining = _budget(columns, count, len(rows), truncated)
    values = []
    for row in rows:
        require(type(row) is list and len(row) == len(columns))
        cells = tuple(map(unpack_value, row))
        remaining = _charge(remaining, cells)
        values.append(cells)
    labels = tuple(ConsoleResultColumn(name=n, data_type="dynamic") for n in columns)
    return QueryResult(0, "SELECT", labels, tuple(values), truncated, count)


def _original_size(value: object, length: int | None) -> int:
    if type(value) is bytes:
        require(len(value) <= 32 and (length is None or len(value) == 32))
    elif type(value) is str:
        require(len(value) <= 1024 and (length is None or value))
    else:
        require(length is None)
    if length is None:
        return size(value)
    # PREVIEW permits a larger source than an editable cell.
    require(integer(length, size(value) + 1, 64 * 1024 * 1024))
    return length


def _check_page(page: RowPage) -> None:
    table, result = page.table, page.result
    require(type(table) is TableAccess and _text(table.name, 8192))
    require(not table.name.lower().startswith(("pragma_", "sqlite_")))
    require(type(table.stable_key) is bool and page.has_more is result.truncated)
    if table.key is None and table.reason is None:
        # Snapshot pages have neither editing metadata nor clipped cells.
        require(not page.row_reasons and not page.truncated)
        return
    if table.key is not None:
        names = [column.name for column in result.columns]
        require(type(table.key) is str and table.key in names)
        index = names.index(table.key)
        require(all(type(row[index]) is int for row in result.rows))
    require(table.reason is None or _text(table.reason))
    require(len(page.row_reasons) == len(page.truncated) == len(result.rows) <= 100)
    for row, reason, lengths in zip(
        result.rows, page.row_reasons, page.truncated, strict=True
    ):
        require(len(lengths) == len(row))
        total = sum(map(_original_size, row, lengths))
        if total > MAX_VALUE:
            require(reason == _TOO_LARGE)
        elif table.reason is not None:
            require(reason == table.reason)
        else:
            require(reason in (None, _NO_FIELDS))


def encode_page(page: RowPage) -> dict:
    require(type(page) is RowPage)
    result = _encode_result(page.result)
    _check_page(page)
    table = page.table
    return dict(
        table=dict(
            name=table.name,
            stableKey=table.stable_key,
            key=table.key,
            reason=table.reason,
        ),
        result=result,
        rowReasons=list(page.row_reasons),
        truncated=list(map(list, page.truncated)),
    )


def decode_page(doc: dict) -> RowPage:
    fields(doc, "table", "result", "rowReasons", "truncated")
    table = doc["table"]
    fields(table, "name", "stableKey", "key", "reason")
    access = TableAccess(
        table["name"], table["stableKey"], table["key"], table["reason"]
    )
    result = _decode_result(doc["result"])
    reasons, lengths = doc["rowReasons"], doc["truncated"]
    require(type(reasons) is list and type(lengths) is list)
    require(len(reasons) == len(lengths) <= 100)
    require(
        all(type(row) is list and len(row) == len(result.columns) for row in lengths)
    )
    page = RowPage(
        access, result, result.truncated, tuple(reasons), tuple(map(tuple, lengths))
    )
    _check_page(page)
    return page


def _check_row(row: EditableRow, *, expected_key: int | None = None) -> None:
    result = row.result
    require(not result.truncated and len(result.rows) == 1)
    require(digest(row.schema_fingerprint) and digest(row.row_digest))
    cells = result.rows[0]
    require(sum(map(size, cells)) <= MAX_VALUE and _digest(cells) == row.row_digest)
    require(len(row.fields) == len(cells))
    keys = 0
    for field, column, value in zip(row.fields, result.columns, cells, strict=True):
        require(type(field) is EditableField and type(field.name) is str)
        require(field.name == column.name)
        require(type(field.nullable) is bool and (value is not None or field.nullable))
        if field.kind == "text":
            require(value is None or type(value) is str)
        elif field.kind == "integer":
            require(value is None or type(value) is int)
        else:
            require(field.kind is None and type(value) is not str)
            if type(value) is int:
                # Only the INTEGER PRIMARY KEY is a read-only integer.
                require(not field.nullable)
                require(expected_key is None or value == expected_key)
                keys += 1
    require(keys == 1)


def encode_row(row: EditableRow) -> dict:
    require(type(row) is EditableRow)
    result = _encode_result(row.result)
    _check_row(row)
    return dict(
        result=result,
        fields=[
            dict(name=field.name, kind=field.kind, nullable=field.nullable)
            for field in row.fields
        ],
        schemaFingerprint=row.schema_fingerprint,
        rowDigest=row.row_digest,
    )


def decode_row(doc: dict, *, expected_key: int | None = None) -> EditableRow:
    fields(doc, "result", "fields", "schemaFingerprint", "rowDigest")
    result = _decode_result(doc["result"])
    items = doc["fields"]
    require(type(items) is list and len(items) == len(result.columns))
    metadata = []
    for item in items:
        fields(item, "name", "kind", "nullable")
        metadata.append(EditableField(item["name"], item["kind"], item["nullable"]))
    row = EditableRow(
        result, tuple(metadata), doc["schemaFingerprint"], doc["rowDigest"]
    )
    _check_row(row, expected_key=expected_key)
    return row
