"""Translate a validated PostgreSQL catalog into editable source objects."""

from __future__ import annotations

from typing import Literal

from schemii.common.backends.analysis import QueryDefinitionError
from schemii.common.backends.design import (
    DesignFunction,
    DesignImport,
    DesignRelationship,
    DesignTrigger,
    DesignType,
    DesignView,
    ImportIssue,
    SchemiiDesignContent,
)
from schemii.common.backends.schema import SchemaModel

from ..codec import restore
from ..models import PostgresMaterializedView, PostgresTable, PostgresView
from ..query_analysis import parse_query_definition
from ..schema_source import (
    SchemaSourceError,
    target_independent_routine,
    target_independent_trigger,
)
from .tables import _issue, _semantic_id, import_tables, refuse_lossy_import
from .validation import validate_content


def import_design(schema: SchemaModel, saved: str | None = None) -> DesignImport:
    """Derive every representable object from verified, immutable evidence."""
    if saved is not None:
        raise ValueError("Structured designs use authored content")
    catalog = restore(schema)
    issues: list[ImportIssue] = []
    types: list[DesignType] = []
    for source_type in catalog.types:
        try:
            types.append(
                DesignType.model_validate(
                    {
                        "id": _semantic_id(
                            catalog, "type", source_type.kind, source_type.name
                        ),
                        "definition": source_type.definition,
                    }
                )
            )
        except ValueError as error:
            _issue(issues, "type", source_type.name, str(error))

    tables, column_ids = import_tables(catalog, issues)
    relationships: list[DesignRelationship] = []
    table_by_name = {table.name: table for table in tables}
    for source_relationship in catalog.relationships:
        object_name = (
            f"{source_relationship.source_namespace}."
            f"{source_relationship.source_table}.{source_relationship.name}"
        )
        source = table_by_name.get(source_relationship.source_table)
        target = (
            table_by_name.get(source_relationship.target_table)
            if source_relationship.target_namespace == catalog.namespace
            else None
        )
        if source is None or target is None:
            _issue(
                issues,
                "relationship",
                object_name,
                "Foreign keys outside the imported namespace are not represented",
            )
            continue
        try:
            source_ids = [
                column_ids[(source.name, name)]
                for name in source_relationship.source_columns
            ]
            target_ids = [
                column_ids[(target.name, name)]
                for name in source_relationship.target_columns
            ]
        except KeyError:
            _issue(
                issues,
                "relationship",
                object_name,
                "The foreign key references a column omitted from the imported design",
            )
            continue
        relationships.append(
            DesignRelationship(
                id=_semantic_id(
                    catalog,
                    "relationship",
                    source_relationship.source_table,
                    source_relationship.name,
                ),
                name=source_relationship.name,
                source_table_id=source.id,
                source_column_ids=source_ids,
                target_table_id=target.id,
                target_column_ids=target_ids,
                on_update=source_relationship.on_update,
                on_delete=source_relationship.on_delete,
                deferrable=source_relationship.deferrable,
                initially_deferred=source_relationship.initially_deferred,
            )
        )
        if source_relationship.match_type != "SIMPLE":
            _issue(
                issues,
                "relationship",
                object_name,
                f"MATCH {source_relationship.match_type} is not represented by the desired-design model",
            )
        if not source_relationship.validated:
            _issue(
                issues,
                "relationship",
                object_name,
                "NOT VALID foreign-key state is not represented by the desired-design model",
            )

    functions: list[DesignFunction] = []
    for source_function in catalog.functions:
        identity = f"{source_function.name}({source_function.identity_arguments})"
        try:
            definition = target_independent_routine(
                source_function.definition,
                catalog.namespace,
            )
            functions.append(
                DesignFunction.model_validate(
                    {
                        "id": _semantic_id(catalog, "function", identity),
                        "definition": definition,
                    }
                )
            )
        except (SchemaSourceError, ValueError) as error:
            _issue(issues, "routine", identity, str(error))

    views: list[DesignView] = []
    source_views: tuple[PostgresView | PostgresMaterializedView, ...] = (
        *catalog.views,
        *catalog.materialized_views,
    )
    for source_view in source_views:
        materialized = isinstance(source_view, PostgresMaterializedView)
        kind: Literal["view", "materialized_view"] = (
            "materialized_view" if materialized else "view"
        )
        try:
            parse_query_definition(source_view.query_definition)
            views.append(
                DesignView(
                    id=_semantic_id(catalog, "view", kind, source_view.name),
                    name=source_view.name,
                    kind=kind,
                    definition=source_view.query_definition,
                    populate_on_create=source_view.populated
                    if isinstance(source_view, PostgresMaterializedView)
                    else None,
                )
            )
        except (QueryDefinitionError, ValueError) as error:
            _issue(issues, "view", source_view.name, str(error))

    triggers: list[DesignTrigger] = []
    targets = table_by_name.keys() | {view.name for view in views}
    relations: tuple[PostgresTable | PostgresView, ...] = (*catalog.tables, *catalog.views)
    for relation in relations:
        for source_trigger in relation.triggers:
            object_name = f"{relation.name}.{source_trigger.name}"
            if relation.name not in targets:
                _issue(
                    issues,
                    "trigger",
                    object_name,
                    "The trigger target was omitted from the imported design",
                )
                continue
            try:
                definition = target_independent_trigger(
                    source_trigger.definition,
                    catalog.namespace,
                )
                triggers.append(
                    DesignTrigger.model_validate(
                        {
                            "id": _semantic_id(
                                catalog,
                                "trigger",
                                relation.name,
                                source_trigger.name,
                            ),
                            "definition": definition,
                        }
                    )
                )
            except (SchemaSourceError, ValueError) as error:
                _issue(issues, "trigger", object_name, str(error))
                continue
            if source_trigger.enabled != "origin":
                _issue(
                    issues,
                    "trigger",
                    object_name,
                    f"Trigger enabled mode {source_trigger.enabled!r} is not represented by the desired-design model",
                )

    content = SchemiiDesignContent(
        types=types,
        tables=tables,
        relationships=relationships,
        functions=functions,
        views=views,
        triggers=triggers,
    )
    dependencies = validate_content(content)
    refuse_lossy_import(
        catalog,
        [
            ImportIssue("binding", path, f"Cannot distinguish {name} from pg_catalog.{name} after deparsing")
            for path, name in dependencies.ambiguous_imports(catalog.catalog_overlaps)
        ],
    )
    return DesignImport(content, tuple(issues))
