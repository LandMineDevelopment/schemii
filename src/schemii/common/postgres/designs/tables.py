"""Recreate table, column, constraint and index intent from native evidence."""

from __future__ import annotations

import hashlib

from schemii.common.backends.design import (
    DesignCheckConstraint,
    DesignColumn,
    DesignIndex,
    DesignKeyConstraint,
    DesignTable,
    DesignValidationError,
    ImportIssue,
)

from ..models import PostgresCatalog, PostgresTable
from ..schema_source import (
    SchemaSourceError,
    UnsupportedModifier,
    check_expression,
    expression_column_names,
    index_source,
    validate_key_source,
)


def _semantic_id(catalog: PostgresCatalog, prefix: str, *parts: str) -> str:
    source = "\0".join((catalog.fingerprint, prefix, *parts)).encode("utf-8")
    return f"{prefix}_{hashlib.sha256(source).hexdigest()[:32]}"


def _issue(
    issues: list[ImportIssue],
    category: str,
    object_name: str,
    reason: str,
) -> None:
    issues.append(ImportIssue(category, object_name, reason))


def _ordered_expression_column_names(
    expression: str,
    table: PostgresTable,
    *,
    index_keys: bool = False,
) -> tuple[str, ...]:
    """Return expression dependencies in stable physical-column order.

    Dependency arrays are metadata sets, unlike key and index column arrays where
    order changes PostgreSQL semantics.  The browser also stores expression
    dependencies in table order, so imported catalogs must use the same canonical
    order to keep migration verification stable.
    """

    referenced = expression_column_names(
        expression,
        table.name,
        {column.name for column in table.columns},
        index_keys=index_keys,
    )
    return tuple(
        column.name
        for column in sorted(table.columns, key=lambda item: item.ordinal)
        if column.name in referenced
    )


def import_tables(
    catalog: PostgresCatalog,
    issues: list[ImportIssue],
) -> tuple[list[DesignTable], dict[tuple[str, str], str]]:
    tables: list[DesignTable] = []
    column_ids: dict[tuple[str, str], str] = {}
    blockers: list[ImportIssue] = []

    for source_table in catalog.tables:
        object_name = f"{source_table.namespace}.{source_table.name}"
        table_id = _semantic_id(catalog, "table", source_table.name)
        columns: list[DesignColumn] = []
        for source_column in sorted(
            source_table.columns, key=lambda item: item.ordinal
        ):
            column_id = _semantic_id(
                catalog,
                "column",
                source_table.name,
                source_column.name,
            )
            column_ids[(source_table.name, source_column.name)] = column_id
            if source_column.generated == "virtual":
                _issue(
                    blockers,
                    "column",
                    f"{object_name}.{source_column.name}",
                    "The design would change this VIRTUAL generated column to STORED",
                )
                continue
            generated_expression = (
                source_column.default_expression
                if source_column.generated is not None
                else None
            )
            generated_source_ids: list[str] = []
            if generated_expression:
                try:
                    generated_source_ids = [
                        _semantic_id(catalog, "column", source_table.name, name)
                        for name in _ordered_expression_column_names(
                            generated_expression,
                            source_table,
                        )
                    ]
                except SchemaSourceError as error:
                    _issue(
                        issues,
                        "column",
                        f"{object_name}.{source_column.name}",
                        str(error),
                    )
                    generated_expression = None
            if source_column.collation_name not in {
                None,
                "default",
            } or source_column.collation_schema not in {None, "pg_catalog"}:
                _issue(
                    issues,
                    "column",
                    f"{object_name}.{source_column.name}",
                    "Non-default column collation is not represented by the desired-design model",
                )
            columns.append(
                DesignColumn(
                    id=column_id,
                    name=source_column.name,
                    data_type=source_column.data_type,
                    nullable=source_column.nullable,
                    default_expression=(
                        source_column.default_expression
                        if source_column.generated is None
                        and source_column.identity is None
                        else None
                    ),
                    identity=source_column.identity,
                    generated_expression=generated_expression,
                    generated_source_column_ids=generated_source_ids,
                )
            )

        keys: list[DesignKeyConstraint] = []
        source_keys = [
            *((source_table.primary_key,) if source_table.primary_key else ()),
            *source_table.unique_constraints,
        ]
        for source_key in source_keys:
            try:
                validate_key_source(source_key.definition)
            except SchemaSourceError as error:
                _issue(
                    blockers, "constraint", f"{object_name}.{source_key.name}", str(error)
                )
                continue
            ids = [column_ids[(source_table.name, name)] for name in source_key.columns]
            keys.append(
                DesignKeyConstraint(
                    id=_semantic_id(
                        catalog,
                        "key",
                        source_table.name,
                        source_key.name,
                    ),
                    name=source_key.name,
                    kind=(
                        "primary"
                        if source_table.primary_key is source_key
                        else "unique"
                    ),
                    column_ids=ids,
                )
            )
            if source_key.deferrable or source_key.initially_deferred:
                _issue(
                    issues,
                    "constraint",
                    f"{object_name}.{source_key.name}",
                    "Key deferrability is not represented by the desired-design model",
                )
            if not source_key.validated:
                _issue(
                    issues,
                    "constraint",
                    f"{object_name}.{source_key.name}",
                    "Unvalidated key state is not represented by the desired-design model",
                )

        checks: list[DesignCheckConstraint] = []
        for source_check in source_table.checks:
            try:
                expression = check_expression(source_check.definition)
                dependencies = [
                    column_ids[(source_table.name, name)]
                    for name in _ordered_expression_column_names(
                        expression,
                        source_table,
                    )
                ]
            except (SchemaSourceError, KeyError) as error:
                _issue(
                    blockers if isinstance(error, UnsupportedModifier) else issues,
                    "constraint",
                    f"{object_name}.{source_check.name}",
                    str(error) or "The check references an unavailable column",
                )
                continue
            checks.append(
                DesignCheckConstraint(
                    id=_semantic_id(
                        catalog,
                        "check",
                        source_table.name,
                        source_check.name,
                    ),
                    name=source_check.name,
                    expression=expression,
                    column_ids=dependencies,
                )
            )
            if not source_check.validated:
                _issue(
                    issues,
                    "constraint",
                    f"{object_name}.{source_check.name}",
                    "NOT VALID check state is not represented by the desired-design model",
                )

        indexes: list[DesignIndex] = []
        for source_index in source_table.indexes:
            try:
                parsed = index_source(source_index.definition)
                direct_ids = [
                    column_ids[(source_table.name, name)] for name in parsed.columns
                ]
                include_ids = [
                    column_ids[(source_table.name, name)]
                    for name in parsed.included_columns
                ]
                expression_ids = (
                    [
                        column_ids[(source_table.name, name)]
                        for name in _ordered_expression_column_names(
                            parsed.expression,
                            source_table,
                            index_keys=True,
                        )
                    ]
                    if parsed.expression
                    else []
                )
                predicate_ids = (
                    [
                        column_ids[(source_table.name, name)]
                        for name in _ordered_expression_column_names(
                            parsed.predicate,
                            source_table,
                        )
                    ]
                    if parsed.predicate
                    else []
                )
            except (SchemaSourceError, KeyError) as error:
                _issue(
                    blockers if isinstance(error, UnsupportedModifier) else issues,
                    "index",
                    f"{object_name}.{source_index.name}",
                    str(error) or "The index references an unavailable column",
                )
                continue
            indexes.append(
                DesignIndex(
                    id=_semantic_id(
                        catalog,
                        "index",
                        source_table.name,
                        source_index.name,
                    ),
                    name=parsed.name,
                    method=parsed.method,
                    column_ids=direct_ids,
                    include_column_ids=include_ids,
                    expression=parsed.expression,
                    expression_source_column_ids=expression_ids,
                    predicate=parsed.predicate,
                    predicate_column_ids=predicate_ids,
                    unique=parsed.unique,
                )
            )
            if not source_index.valid:
                _issue(
                    issues,
                    "index",
                    f"{object_name}.{source_index.name}",
                    "Invalid PostgreSQL index state is not represented by the desired-design model",
                )

        # Even zero-column tables can own checks and expression indexes.
        if blockers:
            continue
        if not source_table.columns:
            _issue(
                issues,
                "table",
                object_name,
                "Tables without columns are not represented by the desired-design model",
            )
            continue
        if source_table.kind == "partitioned_table" or source_table.is_partition:
            _issue(
                issues,
                "table",
                object_name,
                "Partitioning is not represented by the desired-design model",
            )
        for constraint in source_table.not_null_constraints:
            _issue(
                issues,
                "constraint",
                f"{object_name}.{constraint.name}",
                "Named NOT NULL constraint identity is represented only as column nullability",
            )
        for exclusion in source_table.exclusion_constraints:
            _issue(
                issues,
                "constraint",
                f"{object_name}.{exclusion.name}",
                "Exclusion constraints are not represented by the desired-design model",
            )
        tables.append(
            DesignTable(
                id=table_id,
                name=source_table.name,
                columns=columns,
                keys=keys,
                checks=checks,
                indexes=indexes,
            )
        )

    # Export receives the document alone. A warning cannot keep a changed
    # key, check or generation mode out of an otherwise valid SQL script.
    refuse_lossy_import(catalog, blockers)
    return tables, column_ids


def refuse_lossy_import(catalog: PostgresCatalog, blockers: list[ImportIssue]) -> None:
    if blockers:
        first = blockers[0]
        raise DesignValidationError(
            f"Cannot import {first.object_name}. {first.reason}.",
            details={
                "operation": "import_design",
                "catalogFingerprint": catalog.fingerprint,
                "issues": [
                    {
                        "category": item.category,
                        "objectName": item.object_name,
                        "reason": item.reason,
                    }
                    for item in blockers
                ],
            },
        )
