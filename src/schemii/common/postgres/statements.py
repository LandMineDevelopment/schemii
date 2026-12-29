"""Check the PostgreSQL grammar and boundaries of a rendered DDL script."""

from __future__ import annotations

import json
from bisect import bisect_left
from dataclasses import dataclass
from typing import Any, Sequence

from pglast import scan
from pglast.parser import ParseError, parse_sql_json

from schemii.common.backends.ddl import MigrationStep
from schemii.common.backends.design import DesignValidationError


@dataclass(frozen=True, slots=True)
class Statement:
    object_kind: str
    object_path: str
    sql: str
    operation: str = "create"


_CREATE = {
    "table": ("CreateStmt",),
    "index": ("IndexStmt",),
    "view": ("ViewStmt",),
    "trigger": ("CreateTrigStmt",),
    "type": ("CreateEnumStmt", "CreateDomainStmt"),
}
_COLUMN = {
    "add": ("AT_AddColumn",),
    "restore_in_physical_order": ("AT_AddColumn",),
    "drop": ("AT_DropColumn",),
    "remove_for_physical_reorder": ("AT_DropColumn",),
    "alter_type": ("AT_AlterColumnType",),
    "alter_default": ("AT_ColumnDefault",),
    "drop_default_for_conversion": ("AT_ColumnDefault",),
    "alter_nullability": ("AT_SetNotNull", "AT_DropNotNull"),
}
_HELPERS = {
    "lock_for_conversion": "LockStmt",
    "validate_conversion": "DoStmt",
    "lock_for_physical_reorder": "LockStmt",
    "clear_staged_rows_for_physical_reorder": "TruncateStmt",
    "restore_rows_after_physical_reorder": "InsertStmt",
    "synchronize_identity_after_physical_reorder": "SelectStmt",
}


def _matches(node: dict[str, Any], kind: str, operation: str) -> bool:
    if kind == "transaction":
        return node.get("TransactionStmt", {}).get("kind") == f"TRANS_STMT_{operation.upper()}"
    if kind == "search_path":
        setting = node.get("VariableSetStmt", {})
        return (
            setting.get("kind") == "VAR_SET_VALUE"
            and setting.get("name") == "search_path"
            and setting.get("is_local") is True
        )
    if operation in _HELPERS:
        return _HELPERS[operation] in node
    if operation == "stage_rows_for_physical_reorder":
        return node.get("CreateTableAsStmt", {}).get("objtype") == "OBJECT_TABLE"
    if operation == "rename":
        return node.get("RenameStmt", {}).get("renameType") == f"OBJECT_{kind.upper()}"
    drop = operation in {"drop", "drop_for_physical_reorder"}
    if kind in {"column", "relationship", "constraint"}:
        commands = node.get("AlterTableStmt", {}).get("cmds", ())
        if len(commands) != 1:
            return False
        action = commands[0]["AlterTableCmd"]["subtype"]
        if kind == "column":
            return action in _COLUMN.get(operation, ())
        return action == ("AT_DropConstraint" if drop else "AT_AddConstraint")
    if drop:
        stmt = node.get("DropStmt", {})
        if len(stmt.get("objects", ())) != 1:
            return False
        if kind == "type":
            return stmt["removeType"] in {"OBJECT_TYPE", "OBJECT_DOMAIN"}
        expected = "MATVIEW" if kind == "materialized_view" else kind.upper()
        return stmt["removeType"] == f"OBJECT_{expected}"
    if kind in {"function", "procedure"}:
        routine = node.get("CreateFunctionStmt")
        return (
            routine is not None
            and routine.get("is_procedure", False) == (kind == "procedure")
            and (operation != "replace" or bool(routine.get("replace")))
        )
    if kind == "materialized_view":
        return node.get("CreateTableAsStmt", {}).get("objtype") == "OBJECT_MATVIEW"
    return any(tag in node for tag in _CREATE.get(kind, ()))


def _unbound_parameter(statement: dict[str, Any]) -> bool:
    """Only a routine's SQL body has positional arguments in generated DDL."""
    pending: list[Any] = [statement]
    while pending:
        node = pending.pop()
        if isinstance(node, dict):
            if "ParamRef" in node:
                return True
            pending.extend(value for key, value in node.items() if key != "sql_body")
        elif isinstance(node, list):
            pending.extend(node)
    return False


def checked_script(
    statements: Sequence[Statement | MigrationStep], *, operation: str
) -> str:
    """Check exact byte spans in the joined script, including every terminator.

    pglast's native JSON tree exposes PostgreSQL's original UTF-8 offsets and
    avoids constructing a Python AST object for every nested column and value.
    """

    def invalid(item: Statement | MigrationStep, reason: str) -> DesignValidationError:
        return DesignValidationError(
            f"Cannot generate {operation} SQL for {item.object_path}. {reason}",
            details={"operation": operation, "object": item.object_path},
        )

    parts: list[str] = []
    ends: list[int] = []
    offset = 0
    for item in statements:
        if "\x00" in item.sql:
            raise invalid(item, "SQL cannot contain a null byte.")
        # Attribute a swallowed terminator to its owner before the parser
        # reports a syntax error at the next statement.
        if "--" in item.sql:
            try:
                if scan(item.sql)[-1].name == "SQL_COMMENT":
                    raise invalid(
                        item, "A line comment hides the statement terminator."
                    )
            except ParseError as error:
                raise invalid(item, "Invalid PostgreSQL statement.") from error
        if parts:
            separator = "\n" if item.operation == "drop" else "\n\n"
            parts.append(separator)
            offset += len(separator)
        parts.append(item.sql)
        offset += len(item.sql.encode())
        ends.append(offset - 1)
    script = "".join(parts) + "\n"
    if not statements:
        return script
    try:
        parsed = json.loads(parse_sql_json(script))["stmts"]
    except (ParseError, RecursionError) as error:
        position = error.args[1] if isinstance(error, ParseError) else None
        byte = len(script[:position].encode())
        index = min(bisect_left(ends, byte), len(ends) - 1)
        raise invalid(statements[index], "Invalid PostgreSQL statement.") from error
    start = 0
    for index, item in enumerate(statements):
        if (
            index >= len(parsed)
            or parsed[index].get("stmt_location", 0) != start
            or parsed[index].get("stmt_len") != ends[index] - start
            or not _matches(parsed[index]["stmt"], item.object_kind, item.operation)
        ):
            raise invalid(
                item,
                f"Expected one terminated PostgreSQL {item.object_kind} statement for {item.operation}.",
            )
        if "$" in item.sql and _unbound_parameter(parsed[index]["stmt"]):
            raise invalid(item, "This statement contains an unbound query parameter.")
        start = ends[index] + 1
    if len(parsed) != len(statements):
        raise invalid(statements[-1], "Unexpected additional statement.")
    return script
