"""SQLite CALL catalog evidence and a separate, column-scoped readable result.

Neither result establishes access. The client compares the returned identity
with the independently authorized target before using it.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import asdict
import json
import re

from schemii.common.backends import (
    BackendUnavailableError,
    TargetIdentity,
    TargetResource,
)
from schemii.common.backends.files import (
    MAX_BYTES,
    MAX_COLUMNS,
    MAX_ROWS,
    SnapshotReadError,
)
from schemii.common.backends.schema import (
    ReadableSchema,
    SchemaColumn,
    SchemaKey,
    SchemaModel,
    SchemaObject,
    SchemaRelationship,
)
from schemii.common.connections.models import SCHEMII_CONNECTION_OWNER_ID

from ..calendar import temporal_family
from ..catalog import SQLiteCatalog, _affinity, _fold
from ..codec import _FAMILIES, database_key, native_catalog, normalize
from .fields import digest, fields, integer, require, resource
from .frames import ProtocolError, encode_frame
from .operations import _text


@contextmanager
def _checked() -> Iterator[None]:
    try:
        yield
    except (
        ValueError,
        TypeError,
        KeyError,
        AttributeError,
        SnapshotReadError,
        BackendUnavailableError,
    ):
        raise ProtocolError("Invalid SQLite inspection result") from None


def _bounded(document: dict) -> bytes:
    body = encode_frame(document)[4:]
    require(len(body) <= MAX_BYTES)

    def check(value: object) -> None:
        if type(value) is str:
            _text(value)
        elif type(value) is list:
            require(len(value) <= MAX_ROWS)
            for entry in value:
                check(entry)
        elif type(value) is dict:
            for entry in value.values():
                check(entry)

    check(document)
    return body


def _positive(value: str) -> int:
    require(type(value) is str and re.fullmatch("[1-9][0-9]{0,18}", value))
    number = int(value)
    require(number < 2**63)
    return number


def _identity(doc: dict) -> TargetIdentity:
    # The managed owner, engine and role are fixed for each resource shape.
    fields(doc, "resource", "generation", "profile", "revision")
    name, profile = doc["resource"], doc["profile"]
    require(resource(name) and type(profile) is str)
    generation: int | None
    if name.startswith("snapshot_"):
        require(re.fullmatch("sqlite_[0-9a-f]{32}", profile))
        generation, role = _positive(doc["generation"]), "read_only"
    else:
        require(
            re.fullmatch("work_[0-9a-f]{32}", profile) and doc["generation"] is None
        )
        generation, role = None, "working"
    return TargetIdentity(
        TargetResource("sqlite", (name,), generation),
        SCHEMII_CONNECTION_OWNER_ID,
        profile,
        _positive(doc["revision"]),
        role,
    )


def _binding(identity: TargetIdentity | None) -> dict:
    if identity is None:
        raise ProtocolError("Missing SQLite inspection identity")
    generation = identity.resource.generation
    doc = dict(
        resource=database_key(identity),
        generation=None if generation is None else str(generation),
        profile=identity.profile_id,
        revision=str(identity.revision),
    )
    require(_identity(doc) == identity)
    return doc


def _catalog(catalog: SQLiteCatalog) -> dict:
    names = set()
    remaining = MAX_ROWS
    for item in catalog.objects:
        # Only triggers have a separate namespace.
        name = item.kind == "trigger", _fold(item.name)
        require(name not in names)
        names.add(name)
        columns = item.columns or ()
        require(len(columns) <= MAX_COLUMNS)
        require(len({_fold(c.name) for c in columns}) == len(columns))
        require(all(c.cid == i for i, c in enumerate(columns)))
        require((item.kind == "index") == (item.index is not None))
        require(not item.virtual or item.kind == "table")
        require(item.sql or (item.index and item.index.origin != "c"))
        if item.kind in ("table", "view"):
            require(item.table_name == item.name)
        if item.kind == "table" and not item.virtual:
            require(
                columns and item.indexes is not None and item.foreign_keys is not None
            )
        else:
            require(item.indexes is None and item.foreign_keys is None)
            require(item.kind == "view" or item.columns is None)
        remaining -= 1 + len(columns)
        for i, key in enumerate(item.foreign_keys or ()):
            require(key.id == i and key.source_columns)
            require(
                key.target_columns is None
                or len(key.target_columns) == len(key.source_columns)
            )
            remaining -= len(key.source_columns)
        if item.index:
            require(item.index.terms and item.index.seq >= 0)
            require(all(t.seqno == i for i, t in enumerate(item.index.terms)))
            remaining -= len(item.index.terms)
        require(remaining >= 0)
    doc = catalog.model_dump(mode="json", exclude={"identity"})
    doc["identity"] = _binding(catalog.identity)
    return doc


def encode_catalog(schema: SchemaModel) -> dict:
    with _checked():
        require(type(schema) is SchemaModel and len(schema.evidence) <= MAX_BYTES)
        doc = _catalog(native_catalog(schema))
        _bounded(doc)
        return doc


def decode_catalog(document: dict) -> SchemaModel:
    with _checked():
        wire = _bounded(document)
        identity = _identity(document["identity"])
        native = dict(document, identity=asdict(identity))
        catalog = SQLiteCatalog.model_validate_json(
            json.dumps(native, ensure_ascii=False)
        )
        # Reject omitted defaults (including generated digests), unknown nested
        # fields and JSON booleans that compare equal to numeric literals.
        require(encode_frame(_catalog(catalog))[4:] == wire)
        return normalize(catalog)


def encode_readable(result: ReadableSchema) -> dict:
    """Project by positive field selection, including only complete visible keys."""
    with _checked():
        require(type(result) is ReadableSchema)
        schema = result.schema
        require(schema.engine == "sqlite" and schema.namespace == "main")
        binding = _binding(schema.identity)
        require(
            integer(schema.version, 1, 1) and schema.database == binding["resource"]
        )

        def visible(table: str, names: tuple[str, ...]) -> bool:
            return all((table, name) in result.allowed_columns for name in names)

        # A REFERENCES with omitted columns can repeat a very long parent
        # key thousands of times. Refer only to visible tables and ordinals.
        indexes: dict[str, int] = {}
        ordinals: dict[tuple[str, str], int] = {}

        def refs(table: str, parts: tuple[str, ...]) -> list[int]:
            return [ordinals[table, name] for name in parts]

        tables: list[dict] = []
        for table in schema.tables:
            if table.namespace != "main" or table.kind != "table":
                continue
            columns = [
                dict(
                    name=c.name,
                    ordinal=c.ordinal,
                    dataType=c.data_type,
                    family=c.family,
                    nullable=c.nullable,
                    collation=c.collation_name,
                )
                for c in table.columns
                if (table.name, c.name) in result.allowed_columns
            ]
            if columns:
                indexes[table.name] = len(tables)
                for column in table.columns:
                    if (table.name, column.name) in result.allowed_columns:
                        ordinals[table.name, column.name] = column.ordinal
                primary = table.primary_key
                tables.append(
                    dict(
                        name=table.name,
                        fingerprint=table.fingerprint,
                        columns=columns,
                        primaryKey=refs(table.name, primary.columns)
                        if primary
                        and primary.validated is True
                        and visible(table.name, primary.columns)
                        else None,
                        uniqueKeys=[
                            refs(table.name, k.columns)
                            for k in table.unique_constraints
                            if k.validated is True and visible(table.name, k.columns)
                        ],
                    )
                )
        relationships = [
            dict(
                source=indexes[r.source_table],
                sourceColumns=refs(r.source_table, r.source_columns),
                target=indexes[r.target_table],
                targetColumns=refs(r.target_table, r.target_columns),
            )
            for r in schema.relationships
            if r.source_namespace == r.target_namespace == "main"
            and r.target_columns
            and visible(r.source_table, r.source_columns)
            and visible(r.target_table, r.target_columns)
        ]
        doc = dict(
            identity=binding,
            fingerprint=schema.fingerprint,
            tables=tables,
            relationships=relationships,
        )
        # The single transmitted set of columns is the mask. No separate field
        # can widen access or reveal names outside the projection.
        require(ordinals.keys() == result.allowed_columns)
    if len(encode_frame(doc)) - 4 > MAX_BYTES:
        raise SnapshotReadError("snapshot_limit")
    return doc


def _parts(
    columns: dict[int, SchemaColumn], ordinals: list
) -> tuple[SchemaColumn, ...]:
    require(type(ordinals) is list and 0 < len(ordinals) <= MAX_COLUMNS)
    require(all(integer(n, 1, MAX_COLUMNS) for n in ordinals))
    require(len(set(ordinals)) == len(ordinals))
    parts = tuple(columns[n] for n in ordinals)
    require(all(c.collation_name and c.family != "unknown" for c in parts))
    return parts


def _table(doc: dict) -> SchemaObject:
    fields(doc, "name", "fingerprint", "columns", "primaryKey", "uniqueKeys")
    require(digest(doc["fingerprint"]) and _text(doc["name"], 8192))
    require(not doc["name"].lower().startswith(("pragma_", "sqlite_")))
    entries = doc["columns"]
    require(type(entries) is list and 0 < len(entries) <= MAX_COLUMNS)
    previous = 0
    names = set()
    columns: dict[int, SchemaColumn] = {}
    for entry in entries:
        fields(entry, "name", "ordinal", "dataType", "family", "nullable", "collation")
        name, ordinal, declared = entry["name"], entry["ordinal"], entry["dataType"]
        require(_text(name) and _fold(name) not in names)
        require(integer(ordinal, previous + 1, MAX_COLUMNS))
        require(type(entry["nullable"]) is bool)
        require(entry["collation"] in (None, "BINARY", "NOCASE", "RTRIM"))
        family = (
            "unknown"
            if not declared or _fold(declared) == "ANY"
            else (temporal_family(declared) or _FAMILIES[_affinity(declared, None)])
        )
        require(entry["family"] == family)
        columns[ordinal] = SchemaColumn(
            name=name,
            ordinal=ordinal,
            data_type=declared,
            family=entry["family"],
            nullable=entry["nullable"],
            collation_name=entry["collation"],
        )
        previous = ordinal
        names.add(_fold(name))

    keys: set[tuple[str, ...]] = set()

    def key(parts: list) -> SchemaKey:
        facts = _parts(columns, parts)
        labels = tuple(c.name for c in facts)
        require(labels not in keys and all(c.nullable is False for c in facts))
        keys.add(labels)
        return SchemaKey(columns=labels, validated=True)

    require(type(doc["uniqueKeys"]) is list)
    return SchemaObject(
        kind="table",
        namespace="main",
        name=doc["name"],
        fingerprint=doc["fingerprint"],
        columns=tuple(columns.values()),
        primary_key=None if doc["primaryKey"] is None else key(doc["primaryKey"]),
        unique_constraints=tuple(key(parts) for parts in doc["uniqueKeys"]),
    )


def decode_readable(document: dict) -> ReadableSchema:
    with _checked():
        _bounded(document)
        fields(document, "identity", "fingerprint", "tables", "relationships")
        identity = _identity(document["identity"])
        require(digest(document["fingerprint"]))
        require(
            type(document["tables"]) is list and type(document["relationships"]) is list
        )
        remaining = MAX_ROWS
        objects, relationships = [], []
        tables: list[dict[int, SchemaColumn]] = []
        names = set()
        for entry in document["tables"]:
            table = _table(entry)
            require(_fold(table.name) not in names)
            names.add(_fold(table.name))
            tables.append({c.ordinal: c for c in table.columns})
            objects.append(table)
            remaining -= 1 + len(table.columns) + len(table.unique_constraints)
            require(remaining >= 0)
        for edge in document["relationships"]:
            fields(edge, "source", "sourceColumns", "target", "targetColumns")
            left, right = edge["source"], edge["target"]
            require(
                integer(left, 0, len(tables) - 1) and integer(right, 0, len(tables) - 1)
            )
            source = _parts(tables[left], edge["sourceColumns"])
            target = _parts(tables[right], edge["targetColumns"])
            require(
                all(s.family == t.family for s, t in zip(source, target, strict=True))
            )
            # Nullable UNIQUE proves equality joins but does not appear
            # in the stable keys. A fully non-null target must be present.
            parent = objects[right]
            target_names = tuple(c.name for c in target)
            if all(c.nullable is False for c in target):
                require(
                    any(
                        key is not None and set(key.columns) == set(target_names)
                        for key in (parent.primary_key, *parent.unique_constraints)
                    )
                )
            remaining -= len(source)
            require(remaining >= 0)
            relationships.append(
                SchemaRelationship(
                    source_namespace="main",
                    source_table=objects[left].name,
                    source_columns=tuple(c.name for c in source),
                    target_namespace="main",
                    target_table=parent.name,
                    target_columns=target_names,
                )
            )
        schema = SchemaModel(
            engine="sqlite",
            namespace="main",
            database=database_key(identity),
            identity=identity,
            fingerprint=document["fingerprint"],
            objects=tuple(objects),
            relationships=tuple(relationships),
        )
        return ReadableSchema(
            schema,
            frozenset((table.name, c.name) for table in objects for c in table.columns),
        )
