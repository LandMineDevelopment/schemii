"""Typed read bodies for paired SQLite v1 transcripts.

No native calls or authority live here. The owner still needs a redeemed scope
and a pinned transaction. Only unpack results from the matching successful
Transcript.reply, before the final access check.
"""

from __future__ import annotations

from schemii.common.backends import TargetIdentity
from schemii.common.backends.adapter import ConnectionTest, Namespace
from schemii.common.backends.design import DefinitionDesign
from schemii.common.backends.files import MAX_BYTES, MAX_ROWS
from schemii.common.backends.results import EditableRow, QueryResult, RowPage, Statement
from schemii.common.backends.schema import ReadableSchema, SchemaModel

from ..codec import database_key
from ..ddl.document import SQLiteDesignDocument
from ..ddl.export import export_sqlite_json
from ..policy import _MAX_BINDS, validate_read
from .catalogs import decode_catalog, decode_readable, encode_catalog, encode_readable
from .fields import fields, require
from .frames import ProtocolError, _decode, encode_frame, pack_value, unpack_value
from .operations import validate_args
from .pages import (
    decode_page,
    decode_result,
    decode_row,
    encode_page,
    encode_result,
    encode_row,
)
from .protocol import Request

_Doc = SchemaModel | ReadableSchema | RowPage | EditableRow
_Result = _Doc | QueryResult | ConnectionTest | tuple[Namespace, ...] | None


def design_args(design: DefinitionDesign) -> dict:
    """Only the canonical document travels. Editing policy is locally derived."""
    require(type(design) is DefinitionDesign and type(design.content) is str)
    require(len(design.content) <= MAX_BYTES)
    raw = design.content.encode()
    require(len(raw) <= MAX_BYTES)
    body = _decode(raw)
    require(encode_frame(body)[4:] == raw)
    return dict(dialectVersion=1, design=body)


def decode_design(body: dict) -> DefinitionDesign:
    try:
        raw = encode_frame(body)[4:]
        require(len(raw) <= MAX_BYTES)
        design = SQLiteDesignDocument.model_validate_json(raw)
        canonical = export_sqlite_json(design)
        require(canonical.encode() == raw)
        return DefinitionDesign(canonical, design.eligibility)
    except ValueError:
        raise ProtocolError("Invalid SQLite design") from None


def _decode_document(kind: str, body: dict) -> _Doc:
    if kind == "catalog_result":
        return decode_catalog(body)
    if kind == "readable_result":
        return decode_readable(body)
    if kind == "browse_result":
        return decode_page(body)
    if kind == "row_result":
        return decode_row(body)
    raise ProtocolError("Unsupported owner document")


def check_read_document(kind: str, body: dict) -> None:
    """Transcript document validation for reads and file-free validation."""
    if kind == "design":
        decode_design(body)
    else:
        _decode_document(kind, body)


def query_args(statement: Statement, *, explain: bool = False) -> dict:
    require(type(statement) is Statement and statement.purpose == "user")
    require(type(explain) is bool)
    require(len(statement.parameters) <= _MAX_BINDS)
    return dict(
        method="explain" if explain else "query",
        sql=statement.sql,
        parameters=list(map(pack_value, statement.parameters)),
    )


def user_statement(args: dict) -> Statement:
    """Never reconstruct compiler evidence, even for syntactically valid SQL."""
    validate_args("CALL", args, check_read_document)
    require(args["method"] in ("query", "explain"))
    sql = args["sql"]
    return Statement(
        sql, validate_read(sql, tuple(map(unpack_value, args["parameters"])))
    )


def _key(args: dict, identity: TargetIdentity) -> int:
    key = unpack_value(args["key"])
    if identity.role != "working" or type(key) is not int:
        raise ProtocolError("Invalid row request")
    return key


def _check_browse(args: dict, page: RowPage, identity: TargetIdentity) -> None:
    require(page.table.name == args["table"])
    require(len(page.result.rows) <= args["limit"])
    require(not page.has_more or len(page.result.rows) == args["limit"])
    # The snapshot cap leaves no room for a lookahead row.
    require(len(page.result.rows) < MAX_ROWS or page.has_more)
    working = page.table.key is not None or page.table.reason is not None
    require(working == (identity.role == "working"))
    require(not args["offset"] or (working and page.table.stable_key))
    require(not working or args["limit"] <= 100)


def encode_read(request: Request, value: _Result, *, identity: TargetIdentity) -> dict:
    """Build a CALL success body directly from the existing adapter's result."""
    require(request.op == "CALL" and identity.resource.backend == "sqlite")
    args = request.args
    method = args["method"]
    if method == "test_connection" and type(value) is ConnectionTest:
        require(value.ok is True and value.database == database_key(identity))
        return dict(version=value.server_version)
    if method == "validate_grant" and value is None:
        return {}
    if method == "namespaces" and value == (Namespace("main"),):
        return dict(namespaces=["main"])
    if method == "catalog" and type(value) is SchemaModel:
        require(value.identity == identity)
        return dict(document=encode_catalog(value))
    if method == "readable" and type(value) is ReadableSchema:
        require(value.schema.identity == identity)
        return dict(document=encode_readable(value))
    if method == "browse" and type(value) is RowPage:
        _check_browse(args, value, identity)
        return dict(document=encode_page(value))
    if method == "row" and type(value) is EditableRow:
        return dict(document=encode_row(value, expected_key=_key(args, identity)))
    if method in ("query", "explain") and type(value) is QueryResult:
        return encode_result(value, method=method)
    raise ProtocolError("Unexpected SQLite result")


def decode_read(request: Request, body: dict, *, identity: TargetIdentity) -> _Result:
    """Bind the checked body to the original request and current target."""
    require(request.op == "CALL" and identity.resource.backend == "sqlite")
    args = request.args
    method = args["method"]
    if method == "test_connection":
        return ConnectionTest(database_key(identity), body["version"])
    if method == "validate_grant":
        return None
    if method == "namespaces":
        return (Namespace("main"),)
    if method in ("query", "explain"):
        return decode_result(body, method=method)
    fields(body, "document")
    if method == "row":
        return decode_row(body["document"], expected_key=_key(args, identity))
    result = _decode_document(method + "_result", body["document"])
    if isinstance(result, (SchemaModel, ReadableSchema)):
        schema = result.schema if isinstance(result, ReadableSchema) else result
        require(schema.identity == identity)
    elif isinstance(result, RowPage):
        _check_browse(args, result, identity)
    return result
