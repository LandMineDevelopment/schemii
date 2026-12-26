"""Prove readable SQLite keys and complete foreign-key comparisons."""

from __future__ import annotations

from dataclasses import dataclass

from schemii.common.backends.design import DefinitionError
from schemii.common.backends.schema import (
    SchemaColumn,
    SchemaKey,
    SchemaModel,
    SchemaObject,
    SchemaRelationship,
)

from .browse import _indexes, rowid_key
from .catalog import SQLiteCatalog, SQLiteIndex, SQLiteObject, _fold
from .tokens import definition_tokens, identifier


def _collations(table: SQLiteObject) -> dict[str, str]:
    """table_xinfo omits COLLATE. Match each declaration to its native ordinal."""
    try:
        tokens = definition_tokens(table.sql or "", 0)
    except DefinitionError:
        return {}
    # Only top-level column constraints count. Parenthesized CHECKs, defaults,
    # quoted strings and table-level index terms cannot set column collations.
    declarations: list[list[str]] = [[]]
    depth = 0
    for token in tokens:
        if token == "(":
            depth += 1
        elif token == ")":
            depth -= 1
            if depth == 0:
                break
        elif depth == 1:
            if token == ",":
                declarations.append([])
            else:
                declarations[-1].append(token)
    else:
        return {}

    result = {}
    for column in table.columns or ():
        if not 0 <= column.cid < len(declarations):
            return {}
        parts = declarations[column.cid]
        if not parts or identifier(parts[0]) != column.name:
            return {}
        clauses = [
            i for i, token in enumerate(parts) if i and _fold(token) == "COLLATE"
        ]
        if not clauses:
            result[column.name] = "BINARY"
        elif len(clauses) == 1 and clauses[0] + 1 < len(parts):
            name = _fold(identifier(parts[clauses[0] + 1]))
            if name in ("BINARY", "NOCASE", "RTRIM"):
                result[column.name] = name
    return result


def _indexed_key(
    index: SQLiteIndex, columns: dict[str, SchemaColumn]
) -> tuple[str, ...]:
    """Require every key term to use its column's declared comparator."""
    if not index.unique or index.partial:
        return ()
    names = []
    for term in index.terms:
        if not term.key:
            continue
        column = columns.get(term.name) if term.name else None
        if (
            column is None
            or column.ordinal != term.cid + 1
            or column.collation_name != _fold(term.collation or "")
            or column.name in names
        ):
            return ()
        names.append(column.name)
    return tuple(names)


@dataclass(frozen=True)
class _Table:
    model: SchemaObject
    columns: dict[str, SchemaColumn]
    primary: tuple[str, ...]
    unique: set[frozenset[str]]

    def resolve(self, names: tuple[str, ...]) -> tuple[SchemaColumn, ...]:
        try:
            fields = tuple(self.columns[_fold(name)] for name in names)
        except KeyError:
            return ()
        return fields if len({field.name for field in fields}) == len(fields) else ()


def _prove(catalog: SQLiteCatalog, native: SQLiteObject, table: SchemaObject) -> _Table:
    collations = _collations(native)
    visible = tuple(
        field.model_copy(update={"collation_name": collations.get(field.name)})
        for field in table.columns
    )
    columns = {
        field.name: field
        for field in visible
        if field.family != "unknown" and field.collation_name
    }
    alias = rowid_key(catalog, native)
    primary = (alias,) if alias is not None and alias in columns else ()
    keys = set()
    for index in _indexes(catalog, native):
        key = _indexed_key(index, columns)
        if not key:
            continue
        if index.origin == "pk":
            if key == native.primary_key:
                primary = key
        else:
            keys.add(key)
    if primary:
        keys.add(primary)

    # Nullable UNIQUE keys still prove at most one match for equality (NULL
    # cannot match). They do not provide stable identities for every row.
    stable = {
        key: SchemaKey(columns=key, validated=True)
        for key in sorted(keys)
        if all(columns[name].nullable is False for name in key)
    }
    model = table.model_copy(
        update={
            "columns": visible,
            "primary_key": stable.pop(primary, None),
            "unique_constraints": tuple(stable.values()),
        }
    )
    return _Table(
        model,
        {_fold(name): field for name, field in columns.items()},
        primary,
        {frozenset(key) for key in keys},
    )


def with_proven_keys(catalog: SQLiteCatalog, visible: SchemaModel) -> SchemaModel:
    native = {item.name: item for item in catalog.objects if item.kind == "table"}
    tables = {
        _fold(table.name): _prove(catalog, native[table.name], table)
        for table in visible.tables
    }
    relationships = []
    for child in tables.values():
        for key in native[child.model.name].foreign_keys or ():
            parent = tables.get(_fold(key.target_table))
            if parent is None:
                continue
            source = child.resolve(key.source_columns)
            target = parent.resolve(
                parent.primary if key.target_columns is None else key.target_columns
            )
            # An explicit REFERENCES can reorder a unique index. Keep the
            # declared pair order. Only omission follows primary-key order.
            if not source or len(source) != len(target):
                continue
            targets = tuple(column.name for column in target)
            if frozenset(targets) not in parent.unique or any(
                left.family != right.family
                for left, right in zip(source, target, strict=True)
            ):
                continue
            relationships.append(
                SchemaRelationship(
                    source_namespace=visible.namespace,
                    source_table=child.model.name,
                    source_columns=tuple(column.name for column in source),
                    target_namespace=visible.namespace,
                    target_table=parent.model.name,
                    target_columns=targets,
                    # Structural proof only. Existing rows need not satisfy the FK.
                )
            )
    return visible.model_copy(
        update={
            "objects": tuple(table.model for table in tables.values()),
            "relationships": tuple(relationships),
        }
    )
