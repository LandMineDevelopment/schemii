"""Render the SQL body for a creation script without target access."""

from __future__ import annotations

from schemii.common.backends.design import SchemiiDesignContent

from ..gateway import quote_identifier
from .validation import design_types_in_dependency_order


def _statement(value: str) -> str:
    return value.strip().rstrip(";")


def creation_sql(content: SchemiiDesignContent, include_drops: bool) -> str:
    lines: list[str] = []
    if include_drops:
        for trigger in reversed(content.triggers):
            lines.append(
                f"DROP TRIGGER IF EXISTS {quote_identifier(trigger.name)} ON {quote_identifier(trigger.relation_name)} CASCADE;"
            )
        for view in reversed(content.views):
            kind = "MATERIALIZED VIEW" if view.kind == "materialized_view" else "VIEW"
            lines.append(
                f"DROP {kind} IF EXISTS {quote_identifier(view.name)} CASCADE;"
            )
        for routine in reversed(content.functions):
            kind = "PROCEDURE" if routine.kind == "procedure" else "FUNCTION"
            lines.append(
                f"DROP {kind} IF EXISTS {quote_identifier(routine.name)}({routine.identity_arguments.strip()}) CASCADE;"
            )
        for table in reversed(content.tables):
            lines.append(
                f"DROP TABLE IF EXISTS {quote_identifier(table.name)} CASCADE;"
            )
        for design_type in reversed(design_types_in_dependency_order(content)):
            kind = "DOMAIN" if design_type.kind == "domain" else "TYPE"
            lines.append(
                f"DROP {kind} IF EXISTS {quote_identifier(design_type.name)} CASCADE;"
            )
        if (
            content.types
            or content.tables
            or content.views
            or content.functions
            or content.triggers
        ):
            lines.append("")

    for design_type in design_types_in_dependency_order(content):
        lines.extend([_statement(design_type.definition) + ";", ""])

    table_by_id = {table.id: table for table in content.tables}
    column_by_id = {
        column.id: column for table in content.tables for column in table.columns
    }
    for table in content.tables:
        definitions: list[str] = []
        for column in table.columns:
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
            definitions.append("    " + " ".join(parts))
        for key in table.keys:
            columns = ", ".join(
                quote_identifier(column_by_id[column_id].name)
                for column_id in key.column_ids
            )
            kind = "PRIMARY KEY" if key.kind == "primary" else "UNIQUE"
            definitions.append(
                f"    CONSTRAINT {quote_identifier(key.name)} {kind} ({columns})"
            )
        for check in table.checks:
            definitions.append(
                f"    CONSTRAINT {quote_identifier(check.name)} CHECK ({check.expression.strip()})"
            )
        body = ",\n".join(definitions)
        lines.extend([f"CREATE TABLE {quote_identifier(table.name)} (", body, ");", ""])

    for relationship in content.relationships:
        source = table_by_id[relationship.source_table_id]
        target = table_by_id[relationship.target_table_id]
        source_columns = ", ".join(
            quote_identifier(column_by_id[column_id].name)
            for column_id in relationship.source_column_ids
        )
        target_columns = ", ".join(
            quote_identifier(column_by_id[column_id].name)
            for column_id in relationship.target_column_ids
        )
        statement = (
            f"ALTER TABLE {quote_identifier(source.name)} ADD CONSTRAINT {quote_identifier(relationship.name)} "
            f"FOREIGN KEY ({source_columns}) REFERENCES {quote_identifier(target.name)} ({target_columns}) "
            f"ON UPDATE {relationship.on_update} ON DELETE {relationship.on_delete}"
        )
        if relationship.deferrable:
            statement += " DEFERRABLE"
            if relationship.initially_deferred:
                statement += " INITIALLY DEFERRED"
        lines.extend([statement + ";", ""])

    for table in content.tables:
        for index in table.indexes:
            entries = [
                quote_identifier(column_by_id[column_id].name)
                for column_id in index.column_ids
            ]
            if index.expression:
                entries.append(index.expression.strip())
            unique = "UNIQUE " if index.unique else ""
            statement = (
                f"CREATE {unique}INDEX {quote_identifier(index.name)} ON {quote_identifier(table.name)} "
                f"USING {quote_identifier(index.method)} ({', '.join(entries)})"
            )
            if index.include_column_ids:
                included = ", ".join(
                    quote_identifier(column_by_id[column_id].name)
                    for column_id in index.include_column_ids
                )
                statement += f" INCLUDE ({included})"
            if index.predicate:
                statement += f" WHERE {index.predicate.strip()}"
            lines.extend([statement + ";", ""])

    for routine in content.functions:
        lines.extend([_statement(routine.definition) + ";", ""])
    for view in content.views:
        kind = "MATERIALIZED VIEW" if view.kind == "materialized_view" else "VIEW"
        statement = _statement(view.definition)
        if view.kind == "materialized_view":
            population = "WITH DATA" if view.populate_on_create else "WITH NO DATA"
            statement = f"{statement}\n{population}"
        lines.extend(
            [f"CREATE {kind} {quote_identifier(view.name)} AS", statement + ";", ""]
        )
    for trigger in content.triggers:
        lines.extend([_statement(trigger.definition) + ";", ""])
    return "\n".join(lines).rstrip() + "\n"
