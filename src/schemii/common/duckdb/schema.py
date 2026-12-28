"""Versioned DuckDB catalog evidence. No live handle or driver is needed to decode it."""

from __future__ import annotations

from hashlib import sha256
import re
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from schemii.common.backends import TargetIdentity
from schemii.common.backends.files import MAX_BYTES, MAX_COLUMNS, SnapshotReadError
from schemii.common.backends.schema import (
    ReadableSchema,
    SchemaCheck,
    SchemaColumn,
    SchemaKey,
    SchemaModel,
    SchemaObject,
    SchemaRelationship,
    TypeFamily,
)

_TYPES: dict[str, TypeFamily] = {
    "BOOLEAN": "boolean",
    "VARCHAR": "text",
    "BLOB": "binary",
    "UUID": "uuid",
    "FLOAT": "float",
    "DOUBLE": "float",
    "DATE": "date",
    "TIME": "time",
    "TIMESTAMP": "timestamp",
    "TIMESTAMP_S": "timestamp",
    "TIMESTAMP_MS": "timestamp",
}
for _kind in ("TINYINT", "SMALLINT", "INTEGER", "BIGINT", "HUGEINT"):
    _TYPES[_kind] = _TYPES["U" + _kind] = "integer"


def family(data_type: str) -> TypeFamily:
    kind = data_type.upper()
    if re.fullmatch(r"DECIMAL\([0-9]+,\s*[0-9]+\)", kind):
        return "numeric"
    return _TYPES.get(kind, "unknown")


class _Native(BaseModel):
    model_config = ConfigDict(
        strict=True, frozen=True, extra="forbid", hide_input_in_errors=True
    )

    def __repr_args__(self):
        return ()


class Column(_Native):
    name: str
    ordinal: int
    data_type: str
    nullable: bool
    default_expression: str | None


class Constraint(_Native):
    name: str
    kind: Literal["PRIMARY KEY", "UNIQUE", "FOREIGN KEY", "CHECK"]
    columns: tuple[str, ...]
    referenced_table: str | None
    referenced_columns: tuple[str, ...]
    definition: str


class Table(_Native):
    name: str
    sql: str
    columns: tuple[Column, ...] = Field(min_length=1, max_length=MAX_COLUMNS)
    constraints: tuple[Constraint, ...]


class Catalog(_Native):
    version: int = Field(ge=1, le=1)
    identity: TargetIdentity
    namespace: Literal["main"]
    objects: tuple[Table, ...]
    warnings: tuple[str, ...]
    fingerprint: str = Field(default="", pattern="^[a-f0-9]{64}$")

    @model_validator(mode="after")
    def _verify(self) -> Catalog:
        resource = self.identity.resource
        if (
            resource.backend != "duckdb"
            or len(resource.parts) != 1
            or type(resource.parts[0]) is not str
            or self.identity.role != "read_only"
            or resource.generation is None
        ):
            raise ValueError("Invalid DuckDB catalog identity")
        # Bind content to the native format, independent of profile, physical
        # filename, and the connection-specific IDs of DuckDB catalog entries.
        data = self.model_dump_json(exclude={"identity", "fingerprint"})
        digest = sha256(data.encode()).hexdigest()
        if self.fingerprint and self.fingerprint != digest:
            raise ValueError("Invalid DuckDB catalog fingerprint")
        object.__setattr__(self, "fingerprint", digest)
        return self


# DuckDB folds only ASCII letters in identifiers, even quoted ones.
_ASCII = str.maketrans("ABCDEFGHIJKLMNOPQRSTUVWXYZ", "abcdefghijklmnopqrstuvwxyz")


def _fold(name: str) -> str:
    return name.translate(_ASCII)


def _names(names: tuple[str, ...]) -> dict[str, str]:
    result = {_fold(name): name for name in names}
    if len(names) != len(result) or any(not name or "\0" in name for name in names):
        raise ValueError("Invalid DuckDB identifiers")
    return result


def _relation(table: Table) -> SchemaObject:
    fields = _names(tuple(c.name for c in table.columns))
    columns = []
    for position, column in enumerate(table.columns, 1):
        kind = family(column.data_type)
        if position != column.ordinal or kind == "unknown":
            raise ValueError("Invalid DuckDB column")
        columns.append(
            SchemaColumn(
                **column.model_dump(),
                family=kind,
                collation_name="BINARY" if kind == "text" else None,
            )
        )
    primary = None
    unique = []
    checks = []
    for constraint in table.constraints:
        names = tuple(fields[_fold(c)] for c in constraint.columns)
        if constraint.kind == "CHECK":
            checks.append(
                SchemaCheck(
                    name=constraint.name,
                    columns=names,
                    definition=constraint.definition,
                    validated=True,
                )
            )
            continue
        if not names or len(set(names)) != len(names):
            raise ValueError("Invalid DuckDB key")
        if constraint.kind == "FOREIGN KEY":
            continue
        key = SchemaKey(name=constraint.name, columns=names, validated=True)
        if constraint.kind == "PRIMARY KEY":
            if primary or any(c.nullable and c.name in names for c in columns):
                raise ValueError("Invalid DuckDB primary key")
            primary = key
        else:
            unique.append(key)
    return SchemaObject(
        namespace="main",
        name=table.name,
        kind="table",
        columns=tuple(columns),
        browsable=True,
        primary_key=primary,
        unique_constraints=tuple(unique),
        checks=tuple(checks),
        checks_complete=True,
        definition=table.sql,
        fingerprint=sha256(table.model_dump_json().encode()).hexdigest(),
    )


def normalize(catalog: Catalog) -> SchemaModel:
    evidence = catalog.model_dump_json().encode()
    if len(evidence) > MAX_BYTES:
        raise SnapshotReadError("snapshot_limit")
    names = _names(tuple(t.name for t in catalog.objects))
    tables = {t.name: _relation(t) for t in catalog.objects}
    fields = {t.name: {_fold(c.name): c for c in t.columns} for t in tables.values()}
    relationships = []
    for child in catalog.objects:
        for key in child.constraints:
            if key.kind != "FOREIGN KEY":
                continue
            parent = tables[names[_fold(key.referenced_table or "")]]
            source = tuple(fields[child.name][_fold(c)] for c in key.columns)
            target = tuple(
                fields[parent.name][_fold(c)] for c in key.referenced_columns
            )
            # The native FK arrays preserve declaration order, even when the
            # parent key order differs from its physical column ordinals.
            referenced = tuple(c.name for c in target)
            if (
                len(source) != len(target)
                or len(set(referenced)) != len(target)
                or not any(
                    k and set(k.columns) == set(referenced)
                    for k in (parent.primary_key, *parent.unique_constraints)
                )
                or any(a.data_type != b.data_type for a, b in zip(source, target))
            ):
                raise ValueError("Invalid DuckDB foreign key")
            relationships.append(
                SchemaRelationship(
                    name=key.name,
                    source_namespace="main",
                    source_table=child.name,
                    source_columns=tuple(c.name for c in source),
                    target_namespace="main",
                    target_table=parent.name,
                    target_columns=referenced,
                    validated=True,
                )
            )
    return SchemaModel(
        engine="duckdb",
        version=catalog.version,
        namespace=catalog.namespace,
        identity=catalog.identity,
        database=catalog.identity.resource.parts[0],
        objects=tuple(tables.values()),
        relationships=tuple(relationships),
        warnings=catalog.warnings,
        fingerprint=catalog.fingerprint,
        evidence=evidence,
    )


def readable(schema: SchemaModel) -> ReadableSchema:
    """Keep comparison and key facts, never source SQL, defaults or private evidence."""
    tables = []
    for table in schema.tables:
        columns = tuple(
            column.model_copy(update={"default_expression": None})
            for column in table.columns
        )
        required = {c.name for c in columns if c.nullable is False}
        tables.append(
            SchemaObject(
                namespace=table.namespace,
                name=table.name,
                kind=table.kind,
                columns=columns,
                primary_key=table.primary_key,
                fingerprint=table.fingerprint,
                unique_constraints=tuple(
                    k
                    for k in table.unique_constraints
                    if required.issuperset(k.columns)
                ),
            )
        )
    projected = SchemaModel(
        engine=schema.engine,
        version=schema.version,
        namespace=schema.namespace,
        identity=schema.identity,
        database=schema.database,
        fingerprint=schema.fingerprint,
        objects=tuple(tables),
        relationships=schema.relationships,
    )
    return ReadableSchema(
        projected, frozenset((t.name, c.name) for t in tables for c in t.columns)
    )


class CatalogCodec:
    def load_schema(self, payload: str | bytes) -> SchemaModel:
        if len(payload) > MAX_BYTES:
            raise ValueError("Oversized DuckDB catalog")
        catalog = Catalog.model_validate_json(payload)
        if "fingerprint" not in catalog.model_fields_set:
            raise ValueError("Missing DuckDB catalog fingerprint")
        return normalize(catalog)

    def dump_schema(self, schema: SchemaModel) -> str:
        if self.load_schema(schema.evidence) != schema:
            raise ValueError("Inconsistent DuckDB catalog evidence")
        return schema.evidence.decode()

    def schema_document(self, schema: SchemaModel) -> dict[str, object]:
        self.dump_schema(schema)
        return schema.model_dump(mode="json", by_alias=True, exclude={"identity"})

    def relation_document(self, schema: SchemaModel, name: str) -> dict[str, object]:
        self.dump_schema(schema)
        for relation in schema.tables:
            if relation.name == name:
                return relation.model_dump(mode="json", by_alias=True)
        raise KeyError(name)
