"""Render the SQL body for a creation script without target access."""

from __future__ import annotations

from schemii.common.backends.design import DesignValidationError

from ..ddl.expressions import uses_sequence
from ..dependencies import Dependencies
from ..gateway import quote_identifier
from ..rendering import (
    create_index,
    create_table,
    create_view,
    relationship_sql,
    statement,
    table_maps,
)
from ..statements import Statement, checked_script


def _require_standalone_default(path: str, default: str | None) -> None:
    if default is None:
        return
    try:
        sequence = uses_sequence(default)
    except ValueError as error:
        raise DesignValidationError(
            f"Cannot export standalone SQL for {path}. The default could not be "
            "parsed to verify its sequence prerequisites.",
            details={"object": path, "operation": "sql_export"},
        ) from error
    if sequence:
        raise DesignValidationError(
            f"Cannot export standalone SQL for {path}. The nextval default needs "
            "an external sequence whose definition and ownership are not in the design. "
            "Export JSON to keep the original default.",
            details={"object": path, "operation": "sql_export"},
        )


def creation_sql(dependencies: Dependencies, include_drops: bool) -> str:
    content = dependencies.content
    dependencies.prepare_sql()
    statements: list[Statement] = []
    types = sorted(content.types, key=lambda item: dependencies.type_order[item.name])
    ordered_tables = sorted(
        content.tables, key=lambda item: dependencies.table_order[item.name]
    )
    views = sorted(content.views, key=lambda item: dependencies.view_order[item.name])
    if include_drops:
        for trigger in reversed(content.triggers):
            statements.append(
                Statement(
                    "trigger",
                    f"triggers.{trigger.relation_name}.{trigger.name}",
                    f"DROP TRIGGER IF EXISTS {quote_identifier(trigger.name)} ON {quote_identifier(trigger.relation_name)} CASCADE;",
                    "drop",
                )
            )
        for view in reversed(views):
            kind = "MATERIALIZED VIEW" if view.kind == "materialized_view" else "VIEW"
            statements.append(
                Statement(
                    view.kind,
                    f"views.{view.name}",
                    f"DROP {kind} IF EXISTS {quote_identifier(view.name)} CASCADE;",
                    "drop",
                )
            )
        for routine in reversed(content.functions):
            kind = "PROCEDURE" if routine.kind == "procedure" else "FUNCTION"
            statements.append(
                Statement(
                    routine.kind,
                    f"functions.{routine.name}",
                    f"DROP {kind} IF EXISTS {quote_identifier(routine.name)}({routine.identity_arguments.strip()}) CASCADE;",
                    "drop",
                )
            )
        for table in reversed(ordered_tables):
            statements.append(
                Statement(
                    "table",
                    f"tables.{table.name}",
                    f"DROP TABLE IF EXISTS {quote_identifier(table.name)} CASCADE;",
                    "drop",
                )
            )
        for design_type in reversed(types):
            kind = "DOMAIN" if design_type.kind == "domain" else "TYPE"
            statements.append(
                Statement(
                    "type",
                    f"types.{design_type.name}",
                    f"DROP {kind} IF EXISTS {quote_identifier(design_type.name)} CASCADE;",
                    "drop",
                )
            )

    for design_type in types:
        _require_standalone_default(design_type.name, design_type.default_expression)
        statements.append(
            Statement(
                "type",
                f"types.{design_type.name}",
                dependencies.sql(design_type.id, statement(design_type.definition)),
            )
        )

    tables, columns = table_maps(content)
    for table in ordered_tables:
        for column in table.columns:
            _require_standalone_default(
                f"{table.name}.{column.name}", column.default_expression
            )
        statements.append(
            Statement(
                "table",
                f"tables.{table.name}",
                dependencies.sql(
                    table.id, create_table(None, table, columns, indent="    ")
                ),
            )
        )

    for relationship in content.relationships:
        statements.append(
            Statement(
                "relationship",
                f"relationships.{relationship.name}",
                relationship_sql(None, relationship, tables, columns),
            )
        )

    for table in ordered_tables:
        for index in table.indexes:
            statements.append(
                Statement(
                    "index",
                    f"tables.{table.name}.indexes.{index.name}",
                    dependencies.sql(
                        index.id, create_index(None, table, index, columns)
                    ),
                )
            )

    for routine in content.functions:
        statements.append(
            Statement(
                routine.kind,
                f"functions.{routine.name}",
                dependencies.sql(routine.id, statement(routine.definition)),
            )
        )
    for view in views:
        statements.append(
            Statement(
                view.kind,
                f"views.{view.name}",
                dependencies.sql(view.id, create_view(None, view)),
            )
        )
    for trigger in content.triggers:
        statements.append(
            Statement(
                "trigger",
                f"triggers.{trigger.relation_name}.{trigger.name}",
                dependencies.sql(trigger.id, statement(trigger.definition)),
            )
        )
    return checked_script(statements, operation="export")
