"""Project a validated catalog into shared facts without changing native evidence."""

from __future__ import annotations

from collections.abc import Iterator
import hashlib
import json

from pglast import ast, parse_sql
from pglast.parser import ParseError

from schemii.common.backends import TargetIdentity
from schemii.common.backends.schema import (
    SchemaCheck,
    SchemaColumn,
    SchemaDependency,
    SchemaIndex,
    SchemaKey,
    SchemaModel,
    SchemaObject,
    SchemaRelationship,
    SchemaTrigger,
)

from .models import (
    PostgresCatalog,
    PostgresIndex,
    PostgresMaterializedView,
    PostgresTable,
    PostgresView,
)
from .type_analysis import type_family


def _index(native: PostgresIndex) -> SchemaIndex:
    # Keep expression positions distinct from unavailable key metadata.
    columns = None
    try:
        parsed = parse_sql(native.definition)
    except ParseError:
        parsed = ()
    if len(parsed) == 1 and isinstance(parsed[0].stmt, ast.IndexStmt):
        columns = tuple(item.name for item in parsed[0].stmt.indexParams or ())
    return SchemaIndex(
        name=native.name,
        columns=columns,
        method=native.method,
        unique=native.unique,
        valid=native.valid,
        predicate=native.predicate,
        definition=native.definition,
    )


Relation = PostgresTable | PostgresView | PostgresMaterializedView


def _relations(catalog: PostgresCatalog) -> Iterator[Relation]:
    yield from catalog.tables
    yield from catalog.views
    yield from catalog.materialized_views


def _relation(value: Relation) -> SchemaObject:
    # Existing relation cursors and lineage hashes use the pre-alias catalog JSON.
    content = json.dumps(
        value.model_dump(mode="json"),
        sort_keys=True,
        separators=(",", ":"),
        default=str,
    )
    fingerprint = hashlib.sha256(content.encode()).hexdigest()
    columns = tuple(
        SchemaColumn(**column.model_dump(), family=type_family(column.data_type))
        for column in value.columns
    )
    if isinstance(value, PostgresTable):
        return SchemaObject(
            namespace=value.namespace,
            name=value.name,
            kind=value.kind,
            is_partition=value.is_partition,
            partition_key=value.partition_key,
            columns=columns,
            fingerprint=fingerprint,
            browsable=True,
            primary_key=SchemaKey.model_validate(value.primary_key)
            if value.primary_key
            else None,
            unique_constraints=tuple(
                SchemaKey.model_validate(item) for item in value.unique_constraints
            ),
            checks=tuple(SchemaCheck.model_validate(item) for item in value.checks),
            # Truncated pg_constraint reads reject the entire catalog.
            checks_complete=True,
            not_null_constraints=tuple(
                SchemaCheck.model_validate(item) for item in value.not_null_constraints
            ),
            exclusion_constraints=tuple(
                SchemaCheck.model_validate(item) for item in value.exclusion_constraints
            ),
            indexes=tuple(_index(item) for item in value.indexes),
            triggers=tuple(
                SchemaTrigger.model_validate(item) for item in value.triggers
            ),
        )
    populated = value.populated if isinstance(value, PostgresMaterializedView) else None
    return SchemaObject(
        namespace=value.namespace,
        name=value.name,
        kind="view" if populated is None else "materialized_view",
        populated=populated,
        browsable=populated is not False,
        columns=columns,
        fingerprint=fingerprint,
        query_definition=value.query_definition,
        triggers=tuple(SchemaTrigger.model_validate(item) for item in value.triggers)
        if isinstance(value, PostgresView)
        else (),
    )


def normalize(
    catalog: PostgresCatalog, *, identity: TargetIdentity | None = None
) -> SchemaModel:
    safety = catalog.safety
    return SchemaModel(
        engine="postgresql",
        identity=identity,
        database=catalog.database,
        namespace=catalog.namespace,
        captured_at=catalog.captured_at,
        fingerprint=catalog.fingerprint,
        objects=(
            *(_relation(item) for item in _relations(catalog)),
            *(SchemaObject.model_validate(item) for item in catalog.types),
            *(SchemaObject.model_validate(item) for item in catalog.functions),
        ),
        relationships=tuple(
            SchemaRelationship.model_validate(item) for item in catalog.relationships
        ),
        dependencies=tuple(
            SchemaDependency.model_validate(item) for item in safety.dependencies
        )
        if safety
        else (),
        warnings=safety.unknown_reasons if safety else (),
        evidence=catalog.model_dump_json().encode(),
    )


def restore(schema: SchemaModel) -> PostgresCatalog:
    """Check native fingerprints and reject inconsistent projections or edits."""
    if schema.engine != "postgresql" or schema.version != 1:
        raise ValueError("Unknown PostgreSQL schema format")
    catalog = PostgresCatalog.model_validate_json(schema.evidence)
    if normalize(catalog, identity=schema.identity) != schema:
        raise ValueError("The normalized catalog no longer matches its evidence")
    return catalog


def load_schema(payload: str | bytes) -> SchemaModel:
    return normalize(PostgresCatalog.model_validate_json(payload))


def dump_schema(schema: SchemaModel) -> str:
    return restore(schema).model_dump_json()


def schema_document(schema: SchemaModel) -> dict[str, object]:
    return restore(schema).model_dump(mode="json", by_alias=True)


def relation_document(schema: SchemaModel, name: str) -> dict[str, object]:
    catalog = restore(schema)
    for relation in _relations(catalog):
        if relation.name == name:
            return relation.model_dump(mode="json", by_alias=True)
    raise ValueError("Unknown catalog relation")
