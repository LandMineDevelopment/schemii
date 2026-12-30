"""Render the SQL body for a creation script without target access."""

from __future__ import annotations

from schemii.common.backends.design import DesignValidationError

from ..ddl.expressions import uses_sequence
from ..dependencies import Dependencies
from ..gateway import ddl_search_path, quote_identifier
from ..rendering import (
    create_index,
    create_table,
    create_view,
    declaration,
    qualified,
    relationship_sql,
    table_maps,
)
from ..statements import Statement, checked_script


class StandaloneDefaultError(DesignValidationError):
    """Keep the handoff reason separate from the public SQL export diagnostic."""

    def __init__(self, path: str, reason: str, message: str) -> None:
        self.reason = reason
        super().__init__(message, details={"object": path, "operation": "sql_export"})


def _require_standalone_default(path: str, default: str | None) -> None:
    if default is None:
        return
    try:
        sequence = uses_sequence(default)
    except ValueError as error:
        raise StandaloneDefaultError(
            path, "unverified_default",
            f"Cannot export standalone SQL for {path}. The default could not be "
            "parsed to verify its sequence prerequisites.",
        ) from error
    if sequence:
        raise StandaloneDefaultError(
            path, "external_sequence",
            f"Cannot export standalone SQL for {path}. The nextval default needs "
            "an external sequence whose definition and ownership are not in the design. "
            "Export JSON to keep the original default.",
        )


def _check_routine_order(dependencies: Dependencies) -> None:
    """Standalone creation has no preinstalled local routines to rely on."""
    content = dependencies.content
    positions = {f.id: i for i, f in enumerate(content.functions)}
    # Views and triggers follow all routines. Domains, inline expressions
    # and indexes precede them. Routine declarations keep authored order.
    after = {v.id for v in content.views} | {t.id for t in content.triggers}
    for owner, uses in dependencies.objects.items():
        if not uses.routines or owner in after:
            continue
        for callee in sorted(uses.routines):
            if positions[callee] >= positions.get(owner, -1):
                name = content.functions[positions[callee]].name
                raise DesignValidationError(
                    f"Cannot create {uses.path}. It calls {name} before that "
                    "function is available. Export JSON to preserve the design.",
                    details={"object": uses.path, "code": "unsupported_dependency"},
                )


def creation_sql(
    dependencies: Dependencies, include_drops: bool, *, order: list[str] | None = None
) -> str:
    content = dependencies.content
    namespace = dependencies.namespace
    dependencies.prepare_sql()
    _check_routine_order(dependencies)
    tables, columns = table_maps(content)
    statements: list[Statement] = []

    def create(owner: str, statement: Statement) -> None:
        statements.append(statement)
        if order is not None:
            order.append(owner)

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
                    f"DROP TRIGGER IF EXISTS {quote_identifier(trigger.name)} ON {qualified(namespace, trigger.relation_name)};",
                    "drop",
                )
            )
        for view in reversed(views):
            kind = "MATERIALIZED VIEW" if view.kind == "materialized_view" else "VIEW"
            statements.append(
                Statement(
                    view.kind,
                    f"views.{view.name}",
                    f"DROP {kind} IF EXISTS {qualified(namespace, view.name)};",
                    "drop",
                )
            )
        for routine in reversed(content.functions):
            kind = "PROCEDURE" if routine.kind == "procedure" else "FUNCTION"
            statements.append(
                Statement(
                    routine.kind,
                    f"functions.{routine.name}",
                    dependencies.names.bind(
                        f"DROP {kind} IF EXISTS {qualified(namespace, routine.name)}({routine.identity_arguments.strip()});",
                        f"functions.{routine.name}",
                    ),
                    "drop",
                )
            )
        # Detach designed foreign keys explicitly. CASCADE could also delete
        # dependent objects outside the design, including in another schema.
        for relationship in content.relationships:
            source = tables[relationship.source_table_id]
            statements.append(
                Statement(
                    "relationship",
                    f"relationships.{relationship.name}",
                    f"ALTER TABLE IF EXISTS {qualified(namespace, source.name)} "
                    f"DROP CONSTRAINT IF EXISTS {quote_identifier(relationship.name)};",
                    "drop",
                )
            )
        for table in reversed(ordered_tables):
            statements.append(
                Statement(
                    "table",
                    f"tables.{table.name}",
                    f"DROP TABLE IF EXISTS {qualified(namespace, table.name)};",
                    "drop",
                )
            )
        for design_type in reversed(types):
            kind = "DOMAIN" if design_type.kind == "domain" else "TYPE"
            statements.append(
                Statement(
                    "type",
                    f"types.{design_type.name}",
                    f"DROP {kind} IF EXISTS {qualified(namespace, design_type.name)};",
                    "drop",
                )
            )

    for design_type in types:
        _require_standalone_default(design_type.name, design_type.default_expression)
        create(
            design_type.id,
            Statement(
                "type",
                f"types.{design_type.name}",
                dependencies.sql(design_type.id, declaration(namespace, design_type)),
            )
        )

    for table in ordered_tables:
        for column in table.columns:
            _require_standalone_default(
                f"{table.name}.{column.name}", column.default_expression
            )
        create(
            table.id,
            Statement(
                "table",
                f"tables.{table.name}",
                dependencies.sql(
                    table.id, create_table(namespace, table, columns, indent="    ")
                ),
            )
        )

    for relationship in content.relationships:
        create(
            relationship.id,
            Statement(
                "relationship",
                f"relationships.{relationship.name}",
                relationship_sql(namespace, relationship, tables, columns),
            )
        )

    for table in ordered_tables:
        for index in table.indexes:
            create(
                index.id,
                Statement(
                    "index",
                    f"tables.{table.name}.indexes.{index.name}",
                    dependencies.sql(
                        index.id, create_index(namespace, table, index, columns)
                    ),
                )
            )

    for routine in content.functions:
        create(
            routine.id,
            Statement(
                routine.kind,
                f"functions.{routine.name}",
                dependencies.sql(routine.id, declaration(namespace, routine)),
            )
        )
    for view in views:
        create(
            view.id,
            Statement(
                view.kind,
                f"views.{view.name}",
                dependencies.sql(view.id, create_view(namespace, view)),
            )
        )
    for trigger in content.triggers:
        create(
            trigger.id,
            Statement(
                "trigger",
                f"triggers.{trigger.relation_name}.{trigger.name}",
                dependencies.sql(
                    trigger.id,
                    declaration(
                        namespace,
                        trigger,
                        local_call=trigger.id in dependencies.local_trigger_calls,
                    ),
                ),
            )
        )
    if namespace is not None and statements:
        statements = [
            Statement("transaction", "namespace", "BEGIN;", "begin"),
            Statement(
                "search_path",
                "namespace",
                f"SET LOCAL search_path TO {ddl_search_path(namespace)};",
                "set",
            ),
            *statements,
            Statement("transaction", "namespace", "COMMIT;", "commit"),
        ]
    return checked_script(statements, operation="export")
