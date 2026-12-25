"""Portable, immutable catalog facts. Only provider codecs interpret evidence."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator
from pydantic.alias_generators import to_camel

from . import TargetIdentity


class _Fact(BaseModel):
    model_config = ConfigDict(
        alias_generator=to_camel,
        extra="forbid",
        frozen=True,
        hide_input_in_errors=True,
        populate_by_name=True,
        strict=True,
        from_attributes=True,
    )

    def __repr_args__(self):
        # Identifiers and expressions may contain sensitive data.
        return ()


class ObjectIdentity(_Fact):
    kind: str
    namespace: str
    name: str
    signature: str = ""


class SchemaDependency(_Fact):
    source: ObjectIdentity
    target: ObjectIdentity
    kind: str


TypeFamily = Literal[
    "boolean",
    "integer",
    "numeric",
    "float",
    "text",
    "binary",
    "date",
    "time",
    "timestamp",
    "interval",
    "json",
    "uuid",
    "array",
    "date_range",
    "other",
    "unknown",
]

_TABLE_KINDS = frozenset({"table", "partitioned_table", "foreign_table"})
_RELATION_KINDS = _TABLE_KINDS | {"view", "materialized_view"}


class SchemaColumn(_Fact):
    name: str
    ordinal: int
    data_type: str
    family: TypeFamily = Field(exclude=True)
    nullable: bool | None
    default_expression: str | None = None
    identity: str | None = None
    generated: str | None = None
    collation_schema: str | None = None
    collation_name: str | None = None


class SchemaKey(_Fact):
    name: str | None = None
    columns: tuple[str, ...]
    validated: bool | None = None
    definition: str | None = None
    deferrable: bool | None = None
    initially_deferred: bool | None = None


class SchemaCheck(_Fact):
    name: str | None = None
    columns: tuple[str, ...] | None = None
    definition: str
    validated: bool | None = None


class SchemaIndex(_Fact):
    name: str
    columns: tuple[str | None, ...] | None = None
    definition: str | None = None
    method: str | None = None
    unique: bool | None = None
    valid: bool | None = None
    predicate: str | None = None


class SchemaTrigger(_Fact):
    name: str
    definition: str
    enabled: str | None = None


class SchemaRelationship(_Fact):
    name: str | None = None
    source_namespace: str
    source_table: str
    source_columns: tuple[str, ...]
    target_namespace: str
    target_table: str
    target_columns: tuple[str, ...] | None
    definition: str | None = None
    on_update: str | None = None
    on_delete: str | None = None
    match_type: str | None = None
    validated: bool | None = None
    deferrable: bool | None = None
    initially_deferred: bool | None = None

    @model_validator(mode="after")
    def _matching_columns(self) -> SchemaRelationship:
        if self.target_columns is not None and len(self.source_columns) != len(
            self.target_columns
        ):
            raise ValueError("Mismatched relationship columns")
        return self


class SchemaObject(_Fact):
    """Qualified schema object. None distinguishes unavailable evidence from false."""

    namespace: str
    name: str
    kind: str
    columns: tuple[SchemaColumn, ...] = ()
    primary_key: SchemaKey | None = None
    unique_constraints: tuple[SchemaKey, ...] = ()
    indexes: tuple[SchemaIndex, ...] = ()
    checks: tuple[SchemaCheck, ...] = ()
    # Empty checks prove absence only after a complete inspection.
    checks_complete: bool | None = Field(default=None, exclude=True)
    triggers: tuple[SchemaTrigger, ...] = ()
    not_null_constraints: tuple[SchemaCheck, ...] = ()
    exclusion_constraints: tuple[SchemaCheck, ...] = ()
    is_partition: bool | None = None
    browsable: bool | None = Field(default=None, exclude=True)
    partition_key: str | None = None
    definition: str | None = None
    query_definition: str | None = None
    populated: bool | None = None
    identity_arguments: str | None = None
    arguments: str | None = None
    return_type: str | None = None
    language: str | None = None
    warnings: tuple[str, ...] = ()
    fingerprint: str | None = None


class SchemaModel(_Fact):
    """Normalized projection plus opaque evidence for exact legacy round trips.

    Fingerprints belong to the provider's original format. Never recompute a
    fingerprint from the normalized projection or use it as a grant.
    """

    engine: str
    version: int = 1
    namespace: str
    fingerprint: str
    objects: tuple[SchemaObject, ...]
    relationships: tuple[SchemaRelationship, ...] = ()
    warnings: tuple[str, ...] = ()
    dependencies: tuple[SchemaDependency, ...] = ()
    identity: TargetIdentity | None = None
    database: str | None = None
    captured_at: datetime | None = None
    evidence: bytes = Field(default=b"", repr=False, exclude=True)

    @model_validator(mode="after")
    def _consistent_engine(self) -> SchemaModel:
        if self.identity is not None and self.identity.resource.backend != self.engine:
            raise ValueError("Catalog and target engine differ")
        return self

    @property
    def tables(self) -> tuple[SchemaObject, ...]:
        return tuple(o for o in self.objects if o.kind in _TABLE_KINDS)

    @property
    def views(self) -> tuple[SchemaObject, ...]:
        return tuple(o for o in self.objects if o.kind == "view")

    @property
    def materialized_views(self) -> tuple[SchemaObject, ...]:
        return tuple(o for o in self.objects if o.kind == "materialized_view")

    @property
    def functions(self) -> tuple[SchemaObject, ...]:
        return tuple(o for o in self.objects if o.kind in {"function", "procedure"})

    @property
    def types(self) -> tuple[SchemaObject, ...]:
        return tuple(o for o in self.objects if o.kind in {"enum", "domain", "type"})


@dataclass(frozen=True, slots=True, repr=False)
class ReadableSchema:
    """The visibility mask belongs to this exact inspection."""

    schema: SchemaModel
    allowed_columns: frozenset[tuple[str, str]]

    def __post_init__(self) -> None:
        object.__setattr__(self, "allowed_columns", frozenset(self.allowed_columns))

    def visible(self) -> SchemaModel:
        """Project only readable names and types from this inspection.

        The mask is scoped to one namespace. Even an allowed column's default,
        collation or generated expression can name a protected object. Construct
        new values so newly added evidence never becomes visible by default.
        """
        schema = self.schema
        objects = []
        for relation in schema.objects:
            if (
                relation.namespace != schema.namespace
                or relation.kind not in _RELATION_KINDS
            ):
                continue
            columns = tuple(
                SchemaColumn(
                    name=column.name,
                    ordinal=column.ordinal,
                    data_type=column.data_type,
                    family=column.family,
                    nullable=column.nullable,
                )
                for column in relation.columns
                if (relation.name, column.name) in self.allowed_columns
            )
            if columns:
                objects.append(
                    SchemaObject(
                        namespace=relation.namespace,
                        name=relation.name,
                        kind=relation.kind,
                        columns=columns,
                        fingerprint=relation.fingerprint,
                    )
                )
        return SchemaModel(
            engine=schema.engine,
            version=schema.version,
            database=schema.database,
            namespace=schema.namespace,
            captured_at=schema.captured_at,
            fingerprint=schema.fingerprint,
            objects=tuple(objects),
        )
