"""Strict domain models for PostgreSQL catalog snapshots."""

from __future__ import annotations

import hashlib
import json
from datetime import datetime, timedelta
from typing import Annotated, Any, Literal

from pydantic import (
    AfterValidator,
    BaseModel,
    ConfigDict,
    Field,
    SerializerFunctionWrapHandler,
    field_validator,
    model_serializer,
    model_validator,
)
from pydantic.alias_generators import to_camel


MAX_CATALOG_TEXT_BYTES = 1024 * 1024


def _validate_identifier(value: str) -> str:
    if "\x00" in value or len(value.encode("utf-8")) > 63:
        raise ValueError("value must be a valid PostgreSQL identifier")
    return value


def _validate_catalog_text(value: str) -> str:
    if "\x00" in value or len(value.encode("utf-8")) > MAX_CATALOG_TEXT_BYTES:
        raise ValueError("catalog text is invalid or too large")
    return value


PostgresIdentifier = Annotated[
    str,
    Field(strict=True, min_length=1),
    AfterValidator(_validate_identifier),
]
CatalogText = Annotated[
    str,
    Field(strict=True),
    AfterValidator(_validate_catalog_text),
]


class _PostgresModel(BaseModel):
    model_config = ConfigDict(
        alias_generator=to_camel,
        extra="forbid",
        frozen=True,
        hide_input_in_errors=True,
        populate_by_name=True,
        strict=True,
    )


class PostgresObjectIdentity(_PostgresModel):
    kind: Literal["relation", "type", "routine", "schema"]
    namespace: PostgresIdentifier
    name: PostgresIdentifier
    signature: CatalogText = ""


class PostgresColumn(_PostgresModel):
    name: PostgresIdentifier
    ordinal: Annotated[int, Field(ge=1, le=1600)]
    data_type: CatalogText
    nullable: bool
    default_expression: CatalogText | None = None
    identity: Literal["always", "by_default"] | None = None
    generated: Literal["stored", "virtual"] | None = None
    collation_schema: PostgresIdentifier | None = None
    collation_name: PostgresIdentifier | None = None

    @model_validator(mode="after")
    def require_complete_collation(self) -> "PostgresColumn":
        if (self.collation_schema is None) != (self.collation_name is None):
            raise ValueError("column collation must contain both schema and name")
        return self


class PostgresPrimaryKey(_PostgresModel):
    name: PostgresIdentifier
    table: PostgresIdentifier
    columns: Annotated[tuple[PostgresIdentifier, ...], Field(min_length=1, max_length=1600)]
    definition: CatalogText
    validated: bool
    deferrable: bool
    initially_deferred: bool


class PostgresUniqueConstraint(_PostgresModel):
    name: PostgresIdentifier
    table: PostgresIdentifier
    columns: Annotated[tuple[PostgresIdentifier, ...], Field(min_length=1, max_length=1600)]
    definition: CatalogText
    validated: bool
    deferrable: bool
    initially_deferred: bool


class PostgresCheckConstraint(_PostgresModel):
    name: PostgresIdentifier
    table: PostgresIdentifier
    columns: Annotated[tuple[PostgresIdentifier, ...], Field(max_length=1600)]
    definition: CatalogText
    validated: bool


class PostgresNotNullConstraint(_PostgresModel):
    name: PostgresIdentifier
    table: PostgresIdentifier
    columns: Annotated[tuple[PostgresIdentifier, ...], Field(min_length=1, max_length=1)]
    definition: CatalogText
    validated: bool
    is_local: bool | None = None
    inheritance_count: Annotated[int, Field(ge=0)] | None = None
    no_inherit: bool | None = None

    @model_serializer(mode="wrap")
    def _serialize_constraint(self, handler: SerializerFunctionWrapHandler):
        # Catalogs captured before ownership evidence omit these fields entirely.
        return {key: value for key, value in handler(self).items() if value is not None}


class PostgresExclusionConstraint(_PostgresModel):
    name: PostgresIdentifier
    table: PostgresIdentifier
    columns: Annotated[tuple[PostgresIdentifier, ...], Field(max_length=1600)]
    definition: CatalogText
    validated: bool
    deferrable: bool
    initially_deferred: bool


class PostgresIndex(_PostgresModel):
    name: PostgresIdentifier
    table: PostgresIdentifier
    definition: CatalogText
    method: PostgresIdentifier
    unique: bool
    valid: bool
    predicate: CatalogText | None = None


class PostgresTrigger(_PostgresModel):
    name: PostgresIdentifier
    table: PostgresIdentifier
    definition: CatalogText
    enabled: Literal["origin", "disabled", "replica", "always"]


class PostgresForeignKeyRelationship(_PostgresModel):
    name: PostgresIdentifier
    source_namespace: PostgresIdentifier
    source_table: PostgresIdentifier
    source_columns: Annotated[
        tuple[PostgresIdentifier, ...],
        Field(min_length=1, max_length=1600),
    ]
    target_namespace: PostgresIdentifier
    target_table: PostgresIdentifier
    target_columns: Annotated[
        tuple[PostgresIdentifier, ...],
        Field(min_length=1, max_length=1600),
    ]
    definition: CatalogText
    on_update: Literal["NO ACTION", "RESTRICT", "CASCADE", "SET NULL", "SET DEFAULT"]
    on_delete: Literal["NO ACTION", "RESTRICT", "CASCADE", "SET NULL", "SET DEFAULT"]
    match_type: Literal["FULL", "PARTIAL", "SIMPLE"]
    validated: bool
    deferrable: bool
    initially_deferred: bool

    @model_validator(mode="after")
    def require_matching_column_counts(self) -> "PostgresForeignKeyRelationship":
        if len(self.source_columns) != len(self.target_columns):
            raise ValueError("foreign-key column counts must match")
        return self


class PostgresFunction(_PostgresModel):
    namespace: PostgresIdentifier
    name: PostgresIdentifier
    kind: Literal["function", "procedure"]
    identity_arguments: CatalogText
    arguments: CatalogText
    return_type: CatalogText | None = None
    language: PostgresIdentifier
    definition: CatalogText


class PostgresType(_PostgresModel):
    namespace: PostgresIdentifier
    name: PostgresIdentifier
    kind: Literal["enum", "domain"]
    definition: CatalogText


class PostgresView(_PostgresModel):
    namespace: PostgresIdentifier
    name: PostgresIdentifier
    columns: tuple[PostgresColumn, ...]
    query_definition: CatalogText
    triggers: tuple[PostgresTrigger, ...] = ()

    @model_serializer(mode="wrap")
    def _serialize_view(self, handler: SerializerFunctionWrapHandler):
        # Empty trigger lists must preserve historical catalog and relation hashes.
        document = handler(self)
        if not self.triggers:
            document.pop("triggers", None)
        return document


class PostgresMaterializedView(_PostgresModel):
    namespace: PostgresIdentifier
    name: PostgresIdentifier
    columns: tuple[PostgresColumn, ...]
    query_definition: CatalogText
    populated: bool


class PostgresTable(_PostgresModel):
    namespace: PostgresIdentifier
    name: PostgresIdentifier
    kind: Literal["table", "partitioned_table"]
    is_partition: bool
    partition_key: CatalogText | None = None
    columns: tuple[PostgresColumn, ...]
    primary_key: PostgresPrimaryKey | None = None
    unique_constraints: tuple[PostgresUniqueConstraint, ...] = ()
    checks: tuple[PostgresCheckConstraint, ...] = ()
    not_null_constraints: tuple[PostgresNotNullConstraint, ...] = ()
    exclusion_constraints: tuple[PostgresExclusionConstraint, ...] = ()
    indexes: tuple[PostgresIndex, ...] = ()
    triggers: tuple[PostgresTrigger, ...] = ()


class PostgresDependency(_PostgresModel):
    source: PostgresObjectIdentity
    target: PostgresObjectIdentity
    kind: CatalogText


class PostgresGrant(_PostgresModel):
    grantor: PostgresIdentifier
    grantee: PostgresIdentifier
    privilege: Literal[
        "SELECT",
        "INSERT",
        "UPDATE",
        "DELETE",
        "TRUNCATE",
        "REFERENCES",
        "TRIGGER",
        "MAINTAIN",
        "USAGE",
    ]
    grantable: bool


class PostgresColumnGrant(PostgresGrant):
    privilege: Literal["SELECT", "INSERT", "UPDATE", "REFERENCES"]
    column: PostgresIdentifier
    ordinal: Annotated[int, Field(ge=1, le=1600)]


class PostgresIdentitySequenceOwner(_PostgresModel):
    table: PostgresObjectIdentity
    column: PostgresIdentifier
    ordinal: Annotated[int, Field(ge=1, le=1600)]
    table_owner: PostgresIdentifier
    dependency_kind: Literal["i"]


class PostgresPreservation(_PostgresModel):
    identity: PostgresObjectIdentity
    relation_kind: Literal["r", "p", "v", "m", "f", "S", "c"]
    owner: PostgresIdentifier
    actor: PostgresIdentifier
    acl: tuple[PostgresGrant, ...]
    # None means historical evidence did not inspect column privileges.
    column_acl: (
        Annotated[tuple[PostgresColumnGrant, ...], Field(max_length=160_000)] | None
    ) = None
    identity_sequence_owner: PostgresIdentitySequenceOwner | None = None
    reloptions: tuple[CatalogText, ...]
    tablespace: PostgresIdentifier | None
    access_method: PostgresIdentifier | None
    partition_bound: CatalogText | None
    partition_parents: tuple[PostgresObjectIdentity, ...]
    indexes: tuple[PostgresIndex, ...]
    default_grantees: tuple[PostgresIdentifier, ...]
    properties: CatalogText


class PostgresSafetyEvidence(_PostgresModel):
    version: Literal[1, 2] = 1
    dependencies: tuple[PostgresDependency, ...]
    preservation: tuple[PostgresPreservation, ...]
    dependency_complete: bool
    unknown_reasons: tuple[CatalogText, ...]

    @field_validator("version", mode="before")
    @classmethod
    def strict_evidence_version(cls, value: Any) -> int:
        if type(value) is not int or value not in {1, 2}:
            raise ValueError("unknown catalog evidence version")
        return value

    @model_validator(mode="after")
    def honest_completeness(self) -> "PostgresSafetyEvidence":
        if self.dependency_complete == bool(self.unknown_reasons):
            raise ValueError("dependency completeness must agree with unknown reasons")
        if self.version == 1 and any(
            item.column_acl is not None or item.identity_sequence_owner is not None
            for item in self.preservation
        ):
            raise ValueError(
                "historical evidence cannot acquire new preservation authority"
            )
        if self.version == 2 and any(
            item.column_acl is None for item in self.preservation
        ):
            raise ValueError(
                "current evidence must inspect column privilege presence or absence"
            )
        if self.version == 2 and self.dependency_complete:
            for item in self.preservation:
                owner = item.identity_sequence_owner
                if owner is not None and (
                    item.relation_kind != "S"
                    or not any(
                        edge.source == item.identity
                        and edge.target == owner.table
                        and edge.kind == "i"
                        for edge in self.dependencies
                    )
                ):
                    raise ValueError(
                        "complete identity ownership evidence requires the exact internal dependency"
                    )
        identities = [item.identity for item in self.preservation]
        if len(identities) != len(set(identities)):
            raise ValueError("preservation identities must be unique")
        return self


class _PostgresCatalogContent(_PostgresModel):
    database: PostgresIdentifier
    namespace: PostgresIdentifier
    server_version: CatalogText
    server_version_num: Annotated[int, Field(ge=0)]
    server_timezone: CatalogText
    types: tuple[PostgresType, ...] = ()
    tables: tuple[PostgresTable, ...]
    relationships: tuple[PostgresForeignKeyRelationship, ...]
    functions: tuple[PostgresFunction, ...]
    views: tuple[PostgresView, ...]
    materialized_views: tuple[PostgresMaterializedView, ...]
    catalog_overlaps: tuple[PostgresIdentifier, ...] = ()


def _catalog_digest(catalog: Any) -> str:
    # The first evidence format predates column ACLs and sequence ownership.
    # Neither missing field contributed to the original fingerprint.
    exclude: dict[str, Any] = {"captured_at": True, "fingerprint": True}
    if isinstance(catalog, PostgresCatalog) and catalog.safety is not None:
        if catalog.safety.version == 1:
            exclude["safety"] = {
                "preservation": {"__all__": {"column_acl", "identity_sequence_owner"}}
            }
    else:
        exclude.update(fingerprint_version=True, safety=True)
    payload = catalog.model_dump(mode="json", exclude=exclude)
    if not payload.get("catalog_overlaps"):
        payload.pop("catalog_overlaps", None)
    canonical = json.dumps(
        payload,
        ensure_ascii=False,
        allow_nan=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    return hashlib.sha256(canonical).hexdigest()


class PostgresCatalog(_PostgresCatalogContent):
    captured_at: datetime
    fingerprint: str = Field(pattern=r"^[0-9a-f]{64}$")

    # Only retained catalogs supply these fields. Live introspection still
    # produces the original unversioned format and gains no new authority.
    fingerprint_version: Literal[1, 2] = 1
    safety: PostgresSafetyEvidence | None = None

    @model_serializer(mode="wrap")
    def _serialize_catalog(self, handler: SerializerFunctionWrapHandler):
        document = handler(self)
        for field in ("catalog_overlaps", "fingerprint_version", "safety"):
            if field not in self.model_fields_set or (field == "catalog_overlaps" and not self.catalog_overlaps):
                document.pop(field, None)
                document.pop(to_camel(field), None)
        return document

    @field_validator("fingerprint_version", mode="before")
    @classmethod
    def strict_fingerprint_version(cls, value: Any) -> int:
        if type(value) is not int or value not in {1, 2}:
            raise ValueError("unknown catalog fingerprint version")
        return value

    @field_validator("captured_at")
    @classmethod
    def require_utc_timestamp(cls, value: datetime) -> datetime:
        if value.utcoffset() != timedelta(0):
            raise ValueError("captured_at must be UTC")
        return value

    @model_validator(mode="after")
    def require_matching_fingerprint(self) -> "PostgresCatalog":
        if any(
            constraint.is_local is not None
            or constraint.inheritance_count is not None
            or constraint.no_inherit is not None
            for table in self.tables
            for constraint in table.not_null_constraints
        ) and (
            self.fingerprint_version != 2
            or self.safety is None
            or self.safety.version != 2
        ):
            raise ValueError(
                "historical catalog cannot carry new NOT NULL ownership evidence"
            )
        if (self.fingerprint_version == 2) != (self.safety is not None):
            raise ValueError("only version 2 catalogs must carry safety evidence")
        if self.safety is not None and self.safety.dependency_complete:
            expected = {
                PostgresObjectIdentity(kind="relation", namespace=item.namespace, name=item.name)
                for item in (*self.tables, *self.views, *self.materialized_views)
            }
            if not expected.issubset({item.identity for item in self.safety.preservation}):
                raise ValueError("complete safety evidence requires every selected relation descriptor")
        if self.fingerprint != _catalog_digest(self):
            raise ValueError("fingerprint does not match the catalog")
        return self


def compute_catalog_fingerprint(catalog: PostgresCatalog) -> str:
    """Return the canonical SHA-256 fingerprint for catalog authority fields."""

    return _catalog_digest(catalog)


def build_postgres_catalog(
    *,
    database: str,
    namespace: str,
    server_version: str,
    server_version_num: int,
    server_timezone: str,
    catalog_overlaps: tuple[PostgresIdentifier, ...] = (),
    types: tuple[PostgresType, ...] = (),
    tables: tuple[PostgresTable, ...],
    relationships: tuple[PostgresForeignKeyRelationship, ...],
    functions: tuple[PostgresFunction, ...],
    views: tuple[PostgresView, ...],
    materialized_views: tuple[PostgresMaterializedView, ...],
    captured_at: datetime,
) -> PostgresCatalog:
    """Build a validated catalog and derive its content fingerprint."""

    content = _PostgresCatalogContent(
        database=database,
        namespace=namespace,
        server_version=server_version,
        server_version_num=server_version_num,
        server_timezone=server_timezone,
        catalog_overlaps=catalog_overlaps,
        types=types,
        tables=tables,
        relationships=relationships,
        functions=functions,
        views=views,
        materialized_views=materialized_views,
    )
    return PostgresCatalog(
        **content.model_dump(),
        captured_at=captured_at,
        fingerprint=_catalog_digest(content),
    )
