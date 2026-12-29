"""Render structured PostgreSQL objects for standalone or namespace-bound SQL."""

from __future__ import annotations

from pglast import parse_sql, scan
from pglast.parser import ParseError
from pglast.visitors import Visitor

from schemii.common.backends.design import (
    DesignCheckConstraint,
    DesignColumn,
    DesignFunction,
    DesignIndex,
    DesignKeyConstraint,
    DesignRelationship,
    DesignTable,
    DesignTrigger,
    DesignType,
    DesignValidationError,
    DesignView,
    SchemiiDesignContent,
)

from .gateway import quote_identifier


def qualified(namespace: str | None, name: str) -> str:
    if namespace is None:
        return quote_identifier(name)
    return f"{quote_identifier(namespace)}.{quote_identifier(name)}"


class LocalNames(Visitor):
    """Bind parsed references without rewriting literals, comments or quoted bodies."""

    def __init__(self, namespace: str | None, content: SchemiiDesignContent):
        self.prefix = quote_identifier(namespace) + "." if namespace else ""
        declared = {t.name for t in content.types}
        self.calls = declared | {f.name for f in content.functions}
        self.types = declared | {t.name for t in content.tables} | {v.name for v in content.views}
        self.positions: set[int] = set()

    def visit_TypeName(self, ancestors, node):
        if node.names and len(node.names) == 1 and node.names[0].sval in self.types:
            self.positions.add(node.location)

    def visit_FuncCall(self, ancestors, node):
        if len(node.funcname) == 1 and node.funcname[0].sval in self.calls:
            self.positions.add(node.location)

    def bind(self, statement: str, path: str) -> str:
        if not self.prefix or not (self.calls or self.types):
            return statement
        self.positions.clear()
        try:
            self(parse_sql(statement))
            if any(p is None or p < 0 for p in self.positions):
                raise ValueError
        except (ParseError, RecursionError, ValueError) as error:
            raise DesignValidationError(
                f"Cannot bind PostgreSQL names for {path}.", details={"object": path}
            ) from error
        parts: list[str] = []
        previous = 0
        for pos in sorted(self.positions):
            parts.extend((statement[previous:pos], self.prefix))
            previous = pos
        parts.append(statement[previous:])
        return "".join(parts)


def declaration(
    namespace: str | None,
    item: DesignType | DesignFunction | DesignTrigger,
    *,
    replace: bool = False,
    local_call: bool = False,
) -> str:
    """Qualify only parsed declaration targets. Preserve bodies, comments and reads."""
    source = item.definition.strip().rstrip(";") + ";"
    if namespace is None:
        return source
    tokens = [t for t in scan(source) if t.name not in {"SQL_COMMENT", "C_COMMENT"}]
    prefix = quote_identifier(namespace) + "."
    if isinstance(item, DesignTrigger):
        # ON is reserved. EXECUTE FUNCTION/PROCEDURE introduces the call.
        if local_call:
            call = max(
                i
                for i, t in enumerate(tokens)
                if t.name == "EXECUTE"
                and tokens[i + 1].name in {"FUNCTION", "PROCEDURE"}
            )
            start = tokens[call + 2].start
            source = source[:start] + prefix + source[start:]
        keyword = next(i for i, t in enumerate(tokens) if t.name == "ON")
    else:
        # CREATE [OR REPLACE] FUNCTION/PROCEDURE, CREATE TYPE/DOMAIN.
        keyword = 3 if tokens[1].name == "OR" else 1
    start = tokens[keyword + 1].start
    source = source[:start] + prefix + source[start:]
    if replace and keyword == 1:
        start = tokens[keyword].start
        source = source[:start] + "OR REPLACE " + source[start:]
    return source


def column_definition(column: DesignColumn) -> str:
    parts = [quote_identifier(column.name), column.data_type.strip()]
    if column.generated_expression is not None:
        parts.append(
            f"GENERATED ALWAYS AS ({column.generated_expression.strip()}) STORED"
        )
    elif column.identity is not None:
        identity = "ALWAYS" if column.identity == "always" else "BY DEFAULT"
        parts.append(f"GENERATED {identity} AS IDENTITY")
    elif column.default_expression is not None:
        parts.append(f"DEFAULT {column.default_expression.strip()}")
    if not column.nullable:
        if column.not_null_constraint_name is not None:
            parts.append(
                f"CONSTRAINT {quote_identifier(column.not_null_constraint_name)}"
            )
        parts.append("NOT NULL")
    return " ".join(parts)


def table_maps(
    content: SchemiiDesignContent,
) -> tuple[dict[str, DesignTable], dict[str, DesignColumn]]:
    tables = {table.id: table for table in content.tables}
    columns = {
        column.id: column for table in content.tables for column in table.columns
    }
    return tables, columns


def constraint_definition(
    item: DesignKeyConstraint | DesignCheckConstraint, columns: dict[str, DesignColumn]
) -> str:
    if isinstance(item, DesignKeyConstraint):
        names = ", ".join(quote_identifier(columns[i].name) for i in item.column_ids)
        kind = "PRIMARY KEY" if item.kind == "primary" else "UNIQUE"
        definition = f"{kind} ({names})"
    else:
        definition = f"CHECK ({item.expression.strip()})"
    return f"CONSTRAINT {quote_identifier(item.name)} {definition}"


def create_table(
    namespace: str | None,
    table: DesignTable,
    columns: dict[str, DesignColumn],
    *,
    indent: str = "  ",
) -> str:
    definitions = [column_definition(column) for column in table.columns]
    definitions.extend(constraint_definition(key, columns) for key in table.keys)
    definitions.extend(constraint_definition(check, columns) for check in table.checks)
    body = (",\n" + indent).join(definitions)
    return f"CREATE TABLE {qualified(namespace, table.name)} (\n{indent}{body}\n);"


def create_index(
    namespace: str | None,
    table: DesignTable,
    index: DesignIndex,
    columns: dict[str, DesignColumn],
) -> str:
    entries = [quote_identifier(columns[item].name) for item in index.column_ids]
    if index.expression:
        entries.append(index.expression.strip())
    unique = "UNIQUE " if index.unique else ""
    sql = (
        f"CREATE {unique}INDEX {quote_identifier(index.name)} ON {qualified(namespace, table.name)} "
        f"USING {quote_identifier(index.method)} ({', '.join(entries)})"
    )
    if index.include_column_ids:
        included = ", ".join(
            quote_identifier(columns[item].name) for item in index.include_column_ids
        )
        sql += f" INCLUDE ({included})"
    if index.predicate:
        sql += f" WHERE {index.predicate.strip()}"
    return sql + ";"


def relationship_sql(
    namespace: str | None,
    relationship: DesignRelationship,
    tables: dict[str, DesignTable],
    columns: dict[str, DesignColumn],
) -> str:
    source = tables[relationship.source_table_id]
    target = tables[relationship.target_table_id]
    source_columns = ", ".join(
        quote_identifier(columns[item].name) for item in relationship.source_column_ids
    )
    target_columns = ", ".join(
        quote_identifier(columns[item].name) for item in relationship.target_column_ids
    )
    sql = (
        f"ALTER TABLE {qualified(namespace, source.name)} ADD CONSTRAINT "
        f"{quote_identifier(relationship.name)} FOREIGN KEY ({source_columns}) REFERENCES "
        f"{qualified(namespace, target.name)} ({target_columns}) "
        f"ON UPDATE {relationship.on_update} ON DELETE {relationship.on_delete}"
    )
    if relationship.deferrable:
        sql += " DEFERRABLE"
        if relationship.initially_deferred:
            sql += " INITIALLY DEFERRED"
    return sql + ";"


def constraint_sql(
    namespace: str,
    table: DesignTable,
    item: DesignKeyConstraint | DesignCheckConstraint,
    columns: dict[str, DesignColumn],
) -> str:
    return (
        f"ALTER TABLE {qualified(namespace, table.name)} ADD "
        f"{constraint_definition(item, columns)};"
    )


def create_view(
    namespace: str | None, view: DesignView, *, replace: bool = False
) -> str:
    kind = "MATERIALIZED VIEW" if view.kind == "materialized_view" else "VIEW"
    prefix = "CREATE OR REPLACE" if replace else "CREATE"
    sql = f"{prefix} {kind} {qualified(namespace, view.name)} AS\n{view.definition.strip().rstrip(';')}"
    if view.kind == "materialized_view":
        sql += "\nWITH DATA" if view.populate_on_create else "\nWITH NO DATA"
    return sql + ";"
