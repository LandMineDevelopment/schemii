"""Validate PostgreSQL identifiers, source definitions and schema invariants."""

from __future__ import annotations

from collections import Counter

from schemii.common.backends.analysis import QueryDefinitionError
from schemii.common.backends.design import (
    DesignTable,
    DesignType,
    DesignValidationError,
    DesignView,
    SchemiiDesignContent,
)

from ..query_analysis import parse_query_definition
from ..schema_source import SchemaSourceError, expression_column_names, identity_type
from ..type_analysis import analyze_type_definition


def _valid_identifier(value: str, *, category: str) -> None:
    if "\x00" in value or len(value.encode("utf-8")) > 63:
        raise DesignValidationError(
            f"{category} must be a valid PostgreSQL identifier",
            details={"category": category, "name": value},
        )


def _unique(values: list[str], *, category: str) -> None:
    duplicates = sorted(value for value, count in Counter(values).items() if count > 1)
    if duplicates:
        raise DesignValidationError(
            f"{category} must be unique",
            details={"category": category, "values": duplicates},
        )


def _safe_fragment(value: str, *, category: str) -> None:
    if (
        "\x00" in value
        or ";" in value
        or "--" in value
        or "/*" in value
        or "*/" in value
    ):
        raise DesignValidationError(
            f"{category} contains unsupported SQL statement boundaries",
            details={"category": category},
        )


def validate_table_sources(table: DesignTable) -> None:
    """Verify authored SQL independently of the editor's dependency hints."""
    available = {column.name for column in table.columns}

    def check(value: str | None, label: str, *, index_keys: bool = False) -> None:
        if value is None:
            return
        _safe_fragment(value, category=label)
        try:
            expression_column_names(value, table.name, available, index_keys=index_keys)
        except SchemaSourceError as error:
            raise DesignValidationError(
                f"{error} in {label}",
                details={"table": table.name, "category": label},
            ) from error

    for column in table.columns:
        if column.identity and not identity_type(column.data_type):
            raise DesignValidationError(
                f"Identity for {table.name}.{column.name} requires smallint, integer or bigint",
                details={"table": table.name, "column": column.name},
            )
        check(
            column.generated_expression,
            f"generated expression for {table.name}.{column.name}",
        )
    for constraint in table.checks:
        check(constraint.expression, f"check constraint {constraint.name}")
    for index in table.indexes:
        check(index.expression, f"index expression {index.name}", index_keys=True)
        check(index.predicate, f"index predicate {index.name}")


def design_types_in_dependency_order(content: SchemiiDesignContent) -> list[DesignType]:
    """Order domains after designed base types while retaining authored order."""

    type_by_name = {design_type.name: design_type for design_type in content.types}
    dependency_by_name: dict[str, str | None] = {}
    for design_type in content.types:
        contract = analyze_type_definition(design_type.definition)
        dependency = contract.base_type_name
        dependency_by_name[design_type.name] = (
            dependency if dependency in type_by_name else None
        )

    ordered: list[DesignType] = []
    visiting: set[str] = set()
    visited: set[str] = set()

    def visit(name: str) -> None:
        if name in visited:
            return
        if name in visiting:
            raise DesignValidationError(
                "Designed domains cannot contain circular base-type dependencies",
                details={"type": name},
            )
        visiting.add(name)
        dependency = dependency_by_name[name]
        if dependency is not None:
            visit(dependency)
        visiting.remove(name)
        visited.add(name)
        ordered.append(type_by_name[name])

    for design_type in content.types:
        visit(design_type.name)
    return ordered


def validate_content(content: SchemiiDesignContent) -> None:
    """Validate cross-object invariants Pydantic cannot express locally."""

    all_ids: list[str] = []
    _unique([design_type.name for design_type in content.types], category="type names")
    relation_names = [table.name for table in content.tables] + [
        view.name for view in content.views
    ]
    _unique(
        [*[design_type.name for design_type in content.types], *relation_names],
        category="type, table, and view names",
    )
    for design_type in content.types:
        _valid_identifier(design_type.name, category="type name")
        for domain_check in design_type.checks:
            if domain_check.name is not None:
                _valid_identifier(domain_check.name, category="domain constraint name")
        all_ids.append(design_type.id)
    design_types_in_dependency_order(content)

    table_by_id = {table.id: table for table in content.tables}
    for table in content.tables:
        _valid_identifier(table.name, category="table name")
        all_ids.append(table.id)
        _unique(
            [column.name for column in table.columns],
            category=f"columns in {table.name}",
        )
        column_ids = {column.id for column in table.columns}
        generated_column_ids = {
            column.id
            for column in table.columns
            if column.generated_expression is not None
        }
        for column in table.columns:
            _valid_identifier(column.name, category="column name")
            if column.not_null_constraint_name is not None:
                _valid_identifier(
                    column.not_null_constraint_name, category="not null constraint name"
                )
            _safe_fragment(
                column.data_type, category=f"data type for {table.name}.{column.name}"
            )
            value_generators = sum(
                value is not None
                for value in (
                    column.default_expression,
                    column.identity,
                    column.generated_expression,
                )
            )
            if value_generators > 1:
                raise DesignValidationError(
                    "Columns may have only one default, identity, or generated value behavior",
                    details={"table": table.name, "column": column.name},
                )
            if column.identity is not None and column.nullable:
                raise DesignValidationError(
                    "Identity columns must be non-nullable",
                    details={"table": table.name, "column": column.name},
                )
            if column.default_expression is not None:
                if not column.default_expression.strip():
                    raise DesignValidationError(
                        "Default expressions cannot be empty",
                        details={"table": table.name, "column": column.name},
                    )
                _safe_fragment(
                    column.default_expression,
                    category=f"default for {table.name}.{column.name}",
                )
            if column.generated_expression is not None:
                if not column.generated_expression.strip():
                    raise DesignValidationError(
                        "Generated expressions cannot be empty",
                        details={"table": table.name, "column": column.name},
                    )
                if (
                    len(column.generated_source_column_ids)
                    != len(set(column.generated_source_column_ids))
                    or not set(column.generated_source_column_ids) <= column_ids
                    or column.id in column.generated_source_column_ids
                ):
                    raise DesignValidationError(
                        "Generated columns may reference unique sibling columns only",
                        details={"table": table.name, "column": column.name},
                    )
                if set(column.generated_source_column_ids) & generated_column_ids:
                    raise DesignValidationError(
                        "Generated columns cannot reference other generated columns",
                        details={"table": table.name, "column": column.name},
                    )
            elif column.generated_source_column_ids:
                raise DesignValidationError(
                    "Generated column dependencies require a generated expression",
                    details={"table": table.name, "column": column.name},
                )
            all_ids.append(column.id)
        _unique(
            [key.name for key in table.keys]
            + [check.name for check in table.checks]
            + [
                column.not_null_constraint_name
                for column in table.columns
                if column.not_null_constraint_name is not None
            ],
            category=f"constraints in {table.name}",
        )
        if sum(key.kind == "primary" for key in table.keys) > 1:
            raise DesignValidationError(
                "A table may have only one primary key",
                details={"table": table.name},
            )
        for key in table.keys:
            _valid_identifier(key.name, category="key constraint name")
            if (
                len(key.column_ids) != len(set(key.column_ids))
                or not set(key.column_ids) <= column_ids
            ):
                raise DesignValidationError(
                    "Key constraints must reference unique columns on their own table",
                    details={"table": table.name, "constraint": key.name},
                )
            all_ids.append(key.id)
        for check in table.checks:
            _valid_identifier(check.name, category="check constraint name")
            if not check.expression.strip():
                raise DesignValidationError(
                    "Check constraint expressions cannot be empty",
                    details={"table": table.name, "constraint": check.name},
                )
            if (
                len(check.column_ids) != len(set(check.column_ids))
                or not set(check.column_ids) <= column_ids
            ):
                raise DesignValidationError(
                    "Check constraints may reference unique columns on their own table only",
                    details={"table": table.name, "constraint": check.name},
                )
            all_ids.append(check.id)
        _unique(
            [index.name for index in table.indexes], category=f"indexes in {table.name}"
        )
        for index in table.indexes:
            _valid_identifier(index.name, category="index name")
            _valid_identifier(index.method, category="index method")
            if not index.column_ids and not index.expression:
                raise DesignValidationError(
                    "An index requires columns or an expression",
                    details={"table": table.name, "index": index.name},
                )
            if (
                len(index.column_ids) != len(set(index.column_ids))
                or not set(index.column_ids) <= column_ids
            ):
                raise DesignValidationError(
                    "Indexes may reference unique columns on their own table only",
                    details={"table": table.name, "index": index.name},
                )
            if (
                len(index.include_column_ids) != len(set(index.include_column_ids))
                or not set(index.include_column_ids) <= column_ids
                or set(index.include_column_ids) & set(index.column_ids)
            ):
                raise DesignValidationError(
                    "Included index columns must be unique local columns and cannot be key columns",
                    details={"table": table.name, "index": index.name},
                )
            if index.expression is not None:
                if not index.expression.strip():
                    raise DesignValidationError(
                        "Index expressions cannot be empty",
                        details={"table": table.name, "index": index.name},
                    )
                if (
                    len(index.expression_source_column_ids)
                    != len(set(index.expression_source_column_ids))
                    or not set(index.expression_source_column_ids) <= column_ids
                ):
                    raise DesignValidationError(
                        "Index expressions may reference unique columns on their own table only",
                        details={"table": table.name, "index": index.name},
                    )
            elif index.expression_source_column_ids:
                raise DesignValidationError(
                    "Index expression dependencies require an index expression",
                    details={"table": table.name, "index": index.name},
                )
            if index.predicate is not None:
                if not index.predicate.strip():
                    raise DesignValidationError(
                        "Index predicates cannot be empty",
                        details={"table": table.name, "index": index.name},
                    )
                if (
                    len(index.predicate_column_ids)
                    != len(set(index.predicate_column_ids))
                    or not set(index.predicate_column_ids) <= column_ids
                ):
                    raise DesignValidationError(
                        "Index predicates may reference unique columns on their own table only",
                        details={"table": table.name, "index": index.name},
                    )
            elif index.predicate_column_ids:
                raise DesignValidationError(
                    "Index predicate dependencies require an index predicate",
                    details={"table": table.name, "index": index.name},
                )
            all_ids.append(index.id)
        validate_table_sources(table)

    relationship_names: set[tuple[str, str]] = set()
    for relationship in content.relationships:
        source = table_by_id.get(relationship.source_table_id)
        target = table_by_id.get(relationship.target_table_id)
        if source is None or target is None:
            raise DesignValidationError(
                "Relationships must reference tables in this design",
                details={"relationship": relationship.name},
            )
        relationship_identity = (source.id, relationship.name)
        if any(
            column.not_null_constraint_name == relationship.name
            for column in source.columns
        ):
            raise DesignValidationError(
                "A constraint with this name already exists on the source table",
                details={"table": source.name, "name": relationship.name},
            )
        if relationship_identity in relationship_names:
            raise DesignValidationError(
                "Relationship names must be unique on their source table",
                details={
                    "category": "relationship names",
                    "table": source.name,
                    "name": relationship.name,
                },
            )
        relationship_names.add(relationship_identity)
        source_ids = {column.id for column in source.columns}
        target_ids = {column.id for column in target.columns}
        if (
            len(relationship.source_column_ids) != len(relationship.target_column_ids)
            or len(relationship.source_column_ids)
            != len(set(relationship.source_column_ids))
            or len(relationship.target_column_ids)
            != len(set(relationship.target_column_ids))
            or not set(relationship.source_column_ids) <= source_ids
            or not set(relationship.target_column_ids) <= target_ids
        ):
            raise DesignValidationError(
                "Relationship columns must be unique, paired, and owned by their referenced tables",
                details={"relationship": relationship.name},
            )
        target_keys = {
            tuple(key.column_ids)
            for key in target.keys
            if key.kind in {"primary", "unique"}
        }
        if tuple(relationship.target_column_ids) not in target_keys:
            raise DesignValidationError(
                "Relationship targets must match a primary or unique key",
                details={"relationship": relationship.name, "targetTable": target.name},
            )
        if relationship.initially_deferred and not relationship.deferrable:
            raise DesignValidationError(
                "An initially deferred relationship must be deferrable",
                details={"relationship": relationship.name},
            )
        _valid_identifier(relationship.name, category="relationship name")
        all_ids.append(relationship.id)

    _unique(
        [
            f"{routine.name}({routine.identity_arguments})"
            for routine in content.functions
        ],
        category="routine signatures",
    )
    for routine in content.functions:
        _valid_identifier(routine.name, category="routine name")
        _valid_identifier(routine.language, category="routine language")
        all_ids.append(routine.id)
    for view in content.views:
        _valid_identifier(view.name, category="view name")
        try:
            parse_query_definition(view.definition)
        except QueryDefinitionError as error:
            raise DesignValidationError(
                str(error),
                details={"view": view.name, "reason": error.code},
            ) from error
        all_ids.append(view.id)
    relation_by_name: dict[str, DesignTable | DesignView] = {
        **{table.name: table for table in content.tables},
        **{view.name: view for view in content.views},
    }
    _unique(
        [f"{trigger.relation_name}.{trigger.name}" for trigger in content.triggers],
        category="trigger names per relation",
    )
    routine_by_signature = {
        (routine.name, routine.identity_arguments): routine
        for routine in content.functions
    }
    for trigger in content.triggers:
        _valid_identifier(trigger.name, category="trigger name")
        relation = relation_by_name.get(trigger.relation_name)
        if relation is None:
            raise DesignValidationError(
                "Triggers must target a table or view in this design",
                details={"trigger": trigger.name, "relation": trigger.relation_name},
            )
        if trigger.timing == "instead_of" and not isinstance(relation, DesignView):
            raise DesignValidationError(
                "INSTEAD OF triggers must target a designed view",
                details={"trigger": trigger.name, "relation": trigger.relation_name},
            )
        if (
            isinstance(relation, DesignView)
            and trigger.timing != "instead_of"
            and trigger.orientation == "row"
        ):
            raise DesignValidationError(
                "Row-level triggers on designed views must use INSTEAD OF",
                details={"trigger": trigger.name, "relation": trigger.relation_name},
            )
        if trigger.timing == "instead_of" and trigger.orientation != "row":
            raise DesignValidationError(
                "INSTEAD OF triggers must run for each row",
                details={"trigger": trigger.name},
            )
        if "truncate" in trigger.events and trigger.orientation == "row":
            raise DesignValidationError(
                "TRUNCATE triggers must run for each statement",
                details={"trigger": trigger.name},
            )
        if isinstance(relation, DesignTable):
            column_names = {column.name for column in relation.columns}
            unknown_columns = sorted(set(trigger.referenced_columns) - column_names)
            if unknown_columns:
                raise DesignValidationError(
                    "Trigger column references must exist on the target table",
                    details={
                        "trigger": trigger.name,
                        "relation": trigger.relation_name,
                        "columns": unknown_columns,
                    },
                )
        function_parts = trigger.function_name.split(".")
        if len(function_parts) == 1:
            function = routine_by_signature.get((function_parts[0], ""))
            if function is not None and (
                function.kind != "function"
                or (function.return_type or "").lower() != "trigger"
            ):
                raise DesignValidationError(
                    "A designed trigger function must be a no-argument function returning trigger",
                    details={
                        "trigger": trigger.name,
                        "function": trigger.function_name,
                    },
                )
        all_ids.append(trigger.id)
    _unique(all_ids, category="design object IDs")
