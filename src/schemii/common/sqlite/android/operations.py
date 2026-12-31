"""Closed v1 SQLite owner data operations. No storage, grants or compiler flags.

The composition root supplies the exact document validators for this build.
The executor still resolves authority, compiles reports, applies the SQLite read
policy and enforces the aggregate budgets on the original handle.
"""

from __future__ import annotations

from collections.abc import Callable
import re

from .fields import digest, fields, integer, require, resource
from .frames import MAX_VALUE, ProtocolError, unpack_value

DocumentCheck = Callable[[str, dict], None]
_MAX_ROWS = 1000
_MAX_COLUMNS = 64
_MAX_BYTES = 1024 * 1024
_MAX_STATEMENTS = 20
_PROBES = ("test_connection", "validate_grant", "namespaces", "catalog", "readable")
_QUERIES = ("query", "explain", "retained")
_REPORTS = ("report", "export")
_METHODS = (*_PROBES, "browse", "row", *_QUERIES, *_REPORTS)
_OUTCOMES = (
    "committed",
    "uncertain",
    "busy",
    "validation",
    "stale",
    "revoked",
    "rolled_back",
)


def _document(check: Callable[[str, dict], object], kind: str, obj: dict) -> None:
    require(type(obj) is dict)
    try:
        # A predicate returning False must never count as successful validation.
        require(check(kind, obj) is None)
    except (ValueError, TypeError, KeyError):
        raise ProtocolError("Invalid owner document") from None


def _text(value: str, limit: int = MAX_VALUE) -> int:
    require(type(value) is str and len(value) <= limit and "\x00" not in value)
    try:
        length = len(value.encode("utf-8"))
    except UnicodeError:
        raise ProtocolError("Invalid owner text") from None
    require(length <= limit)
    return length


def _width(row: list, *, batch: bool = False) -> int:
    total = 0
    for cell in row:
        value = unpack_value(cell)
        if batch:
            require(type(value) is not bool)
            require(type(value) is not str or "\x00" not in value)
        if type(value) is str:
            total += len(value.encode("utf-8"))
        elif type(value) is bytes:
            total += len(value)
        else:
            total += 8
    return total


def _batch(batch: dict) -> None:
    """Mirror ImportBatch's smaller limits, reserving eight bytes for the row id."""
    fields(batch, "table", "columns", "rows")
    columns, rows = batch["columns"], batch["rows"]
    require(type(columns) is list and 1 <= len(columns) < _MAX_COLUMNS)
    require(all(_text(name, 200) for name in (batch["table"], *columns)))
    require(len(set(columns)) == len(columns))
    require(type(rows) is list and 1 <= len(rows) <= 100)
    remaining = _MAX_BYTES // 4
    for row in rows:
        require(type(row) is list and len(row) == len(columns))
        size = _width(row, batch=True)
        remaining -= size
        require(size <= MAX_VALUE - 8 and remaining >= 0)


def _call(args: dict, documents: DocumentCheck) -> None:
    require("method" in args)
    method = args["method"]
    require(method in _METHODS)
    if method in _PROBES:
        fields(args, "method")
    elif method == "browse":
        fields(args, "method", "table", "offset", "limit")
        require(_text(args["table"], 8192) and integer(args["offset"], 0, 2**31 - 1))
        require(integer(args["limit"], 1, _MAX_ROWS))
    elif method == "row":
        fields(args, "method", "table", "key")
        require(_text(args["table"], 8192) and type(unpack_value(args["key"])) is int)
    elif method in _QUERIES:
        fields(args, "method", "sql", "parameters")
        sql, parameters = args["sql"], args["parameters"]
        # The ordinary user entry rule. Only the owner's compiler may produce
        # generated statements. The native policy must check the whole SQL.
        require(_text(sql, 8192) and re.match(r"\s*select\b", sql, re.ASCII | re.I))
        require(type(parameters) is list and len(parameters) <= 64)
        require(_width(parameters) <= MAX_VALUE)
    else:
        fields(args, "method", "request")
        _document(documents, method + "_request", args["request"])


def _mutation(args: dict, documents: DocumentCheck) -> None:
    common = ("resource", "evidence", "operationId", "kind")
    kind = args.get("kind")
    if kind == "update_row":
        fields(args, *common, "payload")
    elif kind == "migration_apply":
        fields(args, *common, "review")
    else:
        require(kind == "bulk_import")
        fields(args, *common, "review", "batch")
    require(resource(args["resource"]) and args["resource"].startswith("writable_"))
    require(digest(args["evidence"]))
    # A reviewed operation uses the review UUID as its operation id.
    operation = args["operationId"]
    require(
        type(operation) is str
        and re.fullmatch(r"[0-9a-f]{12}4[0-9a-f]{3}[89ab][0-9a-f]{15}", operation)
    )
    if kind == "update_row":
        _document(documents, "row_save", args["payload"])
    else:
        review = args["review"]
        fields(review, "digest", "confirmed")
        require(digest(review["digest"]) and type(review["confirmed"]) is bool)
        if kind == "bulk_import":
            _batch(args["batch"])


def validate_args(op: str, args: dict, documents: DocumentCheck) -> None:
    require(type(args) is dict)
    if op == "OPEN_READ":
        fields(args, "resource", "evidence", "purpose")
        require(resource(args["resource"]) and digest(args["evidence"]))
        purpose = args["purpose"]
        require(purpose in (*_METHODS, "plan"))
        if purpose in ("row", "plan"):
            require(args["resource"].startswith("writable_"))
    elif op == "CALL":
        _call(args, documents)
    elif op == "NEXT":
        fields(args, "statement", "projection", "offset", "limit")
        require(integer(args["statement"], 0, _MAX_STATEMENTS - 1))
        require(args["projection"] in ("ui", "export"))
        require(integer(args["offset"], 0) and integer(args["limit"], 1, _MAX_ROWS))
        # Only the live export cursor can outgrow the materialized row cap.
        require(args["projection"] == "export" or args["offset"] <= _MAX_ROWS)
    elif op == "VALIDATE_DESIGN":
        fields(args, "dialectVersion", "design")
        require(integer(args["dialectVersion"], 1, 1))
        _document(documents, "design", args["design"])
    elif op == "PLAN":
        if args.get("kind") == "migration_apply":
            fields(args, "kind", "sourceFingerprint", "design")
            require(digest(args["sourceFingerprint"]))
            _document(documents, "design", args["design"])
        else:
            fields(args, "kind", "batch")
            require(args["kind"] == "bulk_import")
            _batch(args["batch"])
    else:
        require(op == "MUTATE")
        _mutation(args, documents)


def _columns(columns: list) -> int:
    require(type(columns) is list and 1 <= len(columns) <= _MAX_COLUMNS)
    # Labels may repeat and may be empty. Match by position.
    return sum(_text(label) for label in columns)


def _rows(rows: list, limit: int, width: int | None = None, used: int = 0) -> None:
    require(type(rows) is list and len(rows) <= limit)
    for row in rows:
        require(type(row) is list and 1 <= len(row) <= _MAX_COLUMNS)
        if width is None:
            width = len(row)
        require(len(row) == width)
        used += _width(row)
        require(used <= _MAX_BYTES)


def _retained(method: str, result: dict) -> None:
    fields(result, "handle", "statements")
    statements = result["statements"]
    limit = _MAX_STATEMENTS if method == "report" else 1
    require(
        digest(result["handle"])
        and type(statements) is list
        and 1 <= len(statements) <= limit
    )
    remaining, rows = _MAX_BYTES, _MAX_ROWS
    for statement in statements:
        fields(statement, "columns", "rowCount", "truncated")
        remaining -= _columns(statement["columns"])
        require(remaining >= 0 and type(statement["truncated"]) is bool)
        count = statement["rowCount"]
        if method == "export":
            require(count is None and not statement["truncated"])
        else:
            require(integer(count, 0, rows))
            rows -= count


def _call_result(method: str, result: dict, documents: DocumentCheck) -> None:
    if method == "test_connection":
        fields(result, "version")
        version = result["version"]
        require(
            type(version) is str
            and re.fullmatch(r"[0-9]{1,4}(?:\.[0-9]{1,4}){2,3}", version)
        )
    elif method == "validate_grant":
        fields(result)
    elif method == "namespaces":
        fields(result, "namespaces")
        require(result["namespaces"] == ["main"])
    elif method in ("catalog", "readable", "browse", "row"):
        fields(result, "document")
        _document(documents, method + "_result", result["document"])
    elif method in ("query", "explain"):
        fields(result, "columns", "rows", "truncated")
        used = _columns(result["columns"])
        require(used <= _MAX_BYTES and type(result["truncated"]) is bool)
        _rows(result["rows"], _MAX_ROWS, len(result["columns"]), used)
    else:
        require(method in ("retained", *_REPORTS))
        _retained(method, result)


def validate_result(
    op: str, args: dict, result: dict, documents: DocumentCheck
) -> None:
    """Match the success body against the immutable, already checked request."""
    require(type(result) is dict and type(args) is dict)
    if op == "OPEN_READ":
        fields(result, "handle")
        require(digest(result["handle"]))
    elif op == "CALL":
        _call_result(args["method"], result, documents)
    elif op == "NEXT":
        fields(result, "rows", "end")
        _rows(result["rows"], args["limit"])
        require(type(result["end"]) is bool and (result["end"] or result["rows"]))
        if args["projection"] == "ui":
            position = args["offset"] + len(result["rows"])
            require(position <= _MAX_ROWS and (position < _MAX_ROWS or result["end"]))
    elif op == "VALIDATE_DESIGN":
        fields(result)
    elif op == "PLAN":
        fields(result, "plan", "evidence")
        require(digest(result["evidence"]))
        kind = "rebuild_plan" if args["kind"] == "migration_apply" else "import_plan"
        _document(documents, kind, result["plan"])
    else:
        require(op == "MUTATE")
        fields(result, "operationId", "outcome")
        require(
            result["operationId"] == args["operationId"]
            and result["outcome"] in _OUTCOMES
        )
