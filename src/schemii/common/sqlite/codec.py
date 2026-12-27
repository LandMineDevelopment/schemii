"""Translate native facts without changing persisted v1 SQL or fingerprints."""

from __future__ import annotations

from schemii.common.backends import BackendUnavailableError, TargetIdentity
from schemii.common.backends.design import DefinitionError
from schemii.common.backends.files import MAX_BYTES, SnapshotReadError
from schemii.common.backends.schema import (
    ObjectIdentity,
    ReadableSchema,
    SchemaCheck,
    SchemaColumn,
    SchemaDependency,
    SchemaIndex,
    SchemaKey,
    SchemaModel,
    SchemaObject,
    SchemaRelationship,
    SchemaTrigger,
    TypeFamily,
)

from .browse import compile_browse, rowid_key
from .calendar import temporal_family
from .catalog import SQLiteCatalog, SQLiteObject, _fold
from .relationships import with_proven_keys
from .tokens import definition_spans, identifier

_FAMILIES: dict[str | None, TypeFamily] = {
    "INTEGER": "integer",
    "TEXT": "text",
    "REAL": "float",
    "NUMERIC": "numeric",
    "BLOB": "binary",
}


def _checks(item: SQLiteObject) -> tuple[tuple[SchemaCheck, ...], bool | None]:
    """Project only top-level CHECK clauses of a native CREATE TABLE.

    The tokenizer skips comments and treats quoted material as a single token.
    Slice the original SQL and leave referenced columns and validation unknown.
    An opaque definition is different from a verified absence of constraints.
    """
    if item.kind != "table":
        return (), None
    sql = item.sql
    if not sql or item.virtual:
        return (), False
    try:
        tokens = list(definition_spans(sql, 0))
    except DefinitionError:
        return (), False
    checks = []
    depth = 0
    start = None
    body = False
    name = None
    for i, token in enumerate(tokens):
        word = _fold(token[0])
        if word == "(":
            depth += 1
            body = True
        elif word == ")":
            depth -= 1
            if depth < 0:
                return (), False
            if depth == 1 and start is not None:
                checks.append(
                    SchemaCheck(name=name, definition=sql[start : token.end()])
                )
                start = None
        elif depth == 1 and word == "CHECK":
            if i + 1 == len(tokens) or tokens[i + 1][0] != "(":
                return (), False
            start = token.start()
            name = None
            if i >= 2 and _fold(tokens[i - 2][0]) == "CONSTRAINT":
                name = identifier(tokens[i - 1][0])
    if not body or depth or start is not None:
        return (), False
    return tuple(checks), True


def _object(
    catalog: SQLiteCatalog, item: SQLiteObject, by_index: dict, triggers: dict
) -> SchemaObject:
    key = None
    browsable = False
    checks, checks_complete = _checks(item)
    if item.kind == "table":
        if item.without_rowid is False and item.indexes is not None:
            key = rowid_key(catalog, item)
        try:
            compile_browse(catalog, item.name)
            browsable = True
        except SnapshotReadError:
            # Virtual, shadow and generated tables may still appear in diagrams.
            pass
    columns = tuple(
        SchemaColumn(
            name=column.name,
            ordinal=column.cid + 1,
            data_type=column.declared_type,
            family=(
                "unknown"
                if not column.declared_type or _fold(column.declared_type) == "ANY"
                or column.affinity is None
                else temporal_family(column.declared_type)
                or _FAMILIES.get(column.affinity, "unknown")
            ),
            nullable=None
            if item.kind == "view"
            else not (column.not_null or column.name == key),
            default_expression=column.default_sql,
            generated=column.generated,
        )
        for column in item.columns or ()
    )
    indexes, unique = [], []
    for name in item.indexes or ():
        source = by_index[name]
        index = source.index
        if index is None or source.table_name != item.name:
            raise ValueError("Invalid index owner")
        terms = tuple(term.name for term in index.terms if term.key)
        indexes.append(
            SchemaIndex(
                name=name, columns=terms, definition=source.sql, unique=index.unique
            )
        )
        if index.origin == "u" and None not in terms:
            unique.append(SchemaKey(columns=terms))
    primary = item.primary_key
    return SchemaObject(
        namespace=catalog.namespace,
        name=item.name,
        kind=item.kind,
        definition=item.sql,
        browsable=browsable,
        columns=columns,
        primary_key=SchemaKey(columns=primary) if primary else None,
        unique_constraints=tuple(unique),
        indexes=tuple(indexes),
        checks=checks,
        checks_complete=checks_complete,
        triggers=tuple(triggers.get(item.name, ()))
        if item.kind in ("table", "view")
        else (),
        warnings=item.warnings,
        fingerprint=item.fingerprint,
    )


def _identity(item: SQLiteObject) -> ObjectIdentity:
    return ObjectIdentity(namespace="main", name=item.name, kind=item.kind)


def database_key(identity: TargetIdentity) -> str:
    parts = identity.resource.parts
    if len(parts) != 1 or type(parts[0]) is not str:
        raise BackendUnavailableError()
    return parts[0]


def normalize(catalog: SQLiteCatalog) -> SchemaModel:
    evidence = catalog.model_dump_json().encode()
    if len(evidence) > MAX_BYTES:
        raise SnapshotReadError("snapshot_limit")
    indexes = {item.name: item for item in catalog.objects if item.kind == "index"}
    relations = {
        _fold(item.name): item
        for item in catalog.objects
        if item.kind in ("table", "view")
    }
    triggers: dict[str, list[SchemaTrigger]] = {}
    dependencies, relationships = [], []
    for item in catalog.objects:
        owner = relations.get(_fold(item.table_name))
        if item.kind in ("index", "trigger") and owner is not None:
            dependencies.append(
                SchemaDependency(
                    source=_identity(item), target=_identity(owner), kind=item.kind
                )
            )
            if item.kind == "trigger" and item.sql is not None:
                triggers.setdefault(owner.name, []).append(
                    SchemaTrigger(name=item.name, definition=item.sql)
                )
        for key in item.foreign_keys or ():
            target = relations.get(_fold(key.target_table))
            if target is not None and target.kind == "table":
                dependencies.append(
                    SchemaDependency(
                        source=_identity(item),
                        target=_identity(target),
                        kind="foreign_key",
                    )
                )
            relationships.append(
                SchemaRelationship(
                    source_namespace=catalog.namespace,
                    source_table=item.name,
                    source_columns=key.source_columns,
                    target_namespace=catalog.namespace,
                    target_table=target.name
                    if target is not None
                    else key.target_table,
                    target_columns=catalog.referenced_columns(key),
                    on_update=key.on_update,
                    on_delete=key.on_delete,
                    match_type=key.match,
                )
            )
    return SchemaModel(
        engine="sqlite",
        version=catalog.version,
        identity=catalog.identity,
        database=database_key(catalog.identity),
        namespace=catalog.namespace,
        fingerprint=catalog.fingerprint,
        objects=tuple(
            _object(catalog, item, indexes, triggers) for item in catalog.objects
        ),
        relationships=tuple(relationships),
        dependencies=tuple(dependencies),
        warnings=catalog.warnings,
        evidence=evidence,
    )


def readable(catalog: SQLiteCatalog) -> ReadableSchema:
    """Use browse's ordinary-table proof and keep native evidence private."""
    schema = normalize(catalog)
    allowed = frozenset(
        (table.name, column.name)
        for table in schema.tables
        # SQLite reports the empty column name for table-only reads (COUNT).
        if table.browsable and all(field.name for field in table.columns)
        for column in table.columns
    )
    # Build on the public mask. Only add comparison and key facts proved
    # against those exact visible columns, never the raw definitions.
    visible = ReadableSchema(schema, allowed).visible()
    # Approval compares this identity internally. visible() still returns a
    # fresh column-only schema without the binding or native evidence.
    proven = with_proven_keys(catalog, visible)
    return ReadableSchema(proven.model_copy(update={"identity": schema.identity}), allowed)


def native_catalog(schema: SchemaModel) -> SQLiteCatalog:
    """Reject a forged projection, changed identity or stale native evidence."""
    catalog = SQLiteCatalog.model_validate_json(schema.evidence)
    if normalize(catalog) != schema:
        raise ValueError("Inconsistent SQLite catalog evidence")
    return catalog
