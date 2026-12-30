"""Authored design values shared by offline codecs, design history and DDL."""

from __future__ import annotations

import hashlib
import json
from dataclasses import asdict, dataclass, field
from typing import Annotated, Any, Literal, Protocol, runtime_checkable

from pydantic import (
    AfterValidator,
    BaseModel,
    ConfigDict,
    Field,
    SerializerFunctionWrapHandler,
    model_serializer,
    model_validator,
)

from schemii.common.api.models import ApiModel
from .adapter import Dialect
from .budgets import ReadBudget
from .registry import analysis_dialect
from .schema import SchemaModel, TypeFamily


DesignIdentifier = Annotated[str, Field(min_length=1, max_length=63)]
DesignObjectId = Annotated[str, Field(pattern=r"^[a-z]+_[0-9a-f]{32}$")]
DesignExpression = Annotated[str, Field(max_length=262_144)]


def _derived(model: type[ApiModel], value: object, kind: str) -> object:
    """Legacy structured documents store only ID and source for SQL definitions."""
    if not isinstance(value, dict) or not isinstance(value.get("definition"), str):
        return value
    contract = analysis_dialect({}).analyze_definition(kind, value["definition"])
    data = dict(value)
    for name, result in asdict(contract).items():
        if name in model.model_fields:
            data.pop(model.model_fields[name].alias, None)
            data[name] = result
    return data


class DesignDomainCheck(ApiModel):
    """One source-derived domain CHECK constraint."""

    name: DesignIdentifier | None = None
    expression: DesignExpression


class DesignType(ApiModel):
    """Desired enum or domain whose complete contract is derived from SQL."""

    id: DesignObjectId
    name: DesignIdentifier
    kind: Literal["enum", "domain"]
    enum_values: list[Annotated[str, Field(max_length=63)]] = Field(
        default_factory=list,
        max_length=10_000,
    )
    base_type: Annotated[str, Field(min_length=1, max_length=512)] | None = None
    default_expression: DesignExpression | None = None
    not_null: bool = False
    checks: list[DesignDomainCheck] = Field(default_factory=list, max_length=10_000)
    collation: Annotated[str, Field(min_length=1, max_length=255)] | None = None
    definition: DesignExpression

    @model_validator(mode="before")
    @classmethod
    def derive_contract_from_definition(cls, value: object) -> object:
        return _derived(cls, value, "type")


def _constraint_name(value: str) -> str:
    return analysis_dialect({}).validate_identifier(value)


class DesignColumn(ApiModel):
    """One stable design column independent of live object identifiers."""

    id: DesignObjectId
    name: DesignIdentifier
    data_type: Annotated[str, Field(min_length=1, max_length=512)]
    nullable: bool = True
    not_null_constraint_name: (
        Annotated[
            str, Field(strict=True, min_length=1), AfterValidator(_constraint_name)
        ]
        | None
    ) = None
    default_expression: DesignExpression | None = None
    identity: Literal["always", "by_default"] | None = None
    generated_expression: DesignExpression | None = None
    generated_source_column_ids: list[DesignObjectId] = Field(
        default_factory=list,
        max_length=1600,
    )

    @model_validator(mode="after")
    def require_non_nullable_column(self) -> "DesignColumn":
        if self.nullable and self.not_null_constraint_name is not None:
            raise ValueError(
                "a named NOT NULL constraint requires a non-nullable column"
            )
        return self

    @model_serializer(mode="wrap")
    def _serialize_column(self, handler: SerializerFunctionWrapHandler):
        # Unnamed columns must retain their original authored document and hash.
        document = handler(self)
        if self.not_null_constraint_name is None:
            document.pop("not_null_constraint_name", None)
            document.pop("notNullConstraintName", None)
        return document


class DesignKeyConstraint(ApiModel):
    """Primary or unique key over stable column IDs."""

    id: DesignObjectId
    name: DesignIdentifier
    kind: Literal["primary", "unique"]
    column_ids: list[DesignObjectId] = Field(min_length=1, max_length=1600)


class DesignCheckConstraint(ApiModel):
    """Named table check with source-derived stable column dependencies."""

    id: DesignObjectId
    name: DesignIdentifier
    expression: DesignExpression
    column_ids: list[DesignObjectId] = Field(default_factory=list, max_length=1600)


class DesignIndex(ApiModel):
    """Desired index definition attached to one design table."""

    id: DesignObjectId
    name: DesignIdentifier
    method: DesignIdentifier = "btree"
    column_ids: list[DesignObjectId] = Field(default_factory=list, max_length=1600)
    include_column_ids: list[DesignObjectId] = Field(
        default_factory=list, max_length=1600
    )
    expression: DesignExpression | None = None
    expression_source_column_ids: list[DesignObjectId] = Field(
        default_factory=list,
        max_length=1600,
    )
    predicate: DesignExpression | None = None
    predicate_column_ids: list[DesignObjectId] = Field(
        default_factory=list,
        max_length=1600,
    )
    unique: bool = False


class DesignTable(ApiModel):
    """Desired table shape and locally owned constraints."""

    id: DesignObjectId
    name: DesignIdentifier
    columns: list[DesignColumn] = Field(min_length=1, max_length=1600)
    keys: list[DesignKeyConstraint] = Field(default_factory=list, max_length=1600)
    checks: list[DesignCheckConstraint] = Field(default_factory=list, max_length=1600)
    indexes: list[DesignIndex] = Field(default_factory=list, max_length=1600)


class DesignRelationship(ApiModel):
    """Desired foreign key expressed with stable table and column IDs."""

    id: DesignObjectId
    name: DesignIdentifier
    source_table_id: DesignObjectId
    source_column_ids: list[DesignObjectId] = Field(min_length=1, max_length=1600)
    target_table_id: DesignObjectId
    target_column_ids: list[DesignObjectId] = Field(min_length=1, max_length=1600)
    on_update: Literal[
        "NO ACTION", "RESTRICT", "CASCADE", "SET NULL", "SET DEFAULT"
    ] = "NO ACTION"
    on_delete: Literal[
        "NO ACTION", "RESTRICT", "CASCADE", "SET NULL", "SET DEFAULT"
    ] = "NO ACTION"
    deferrable: bool = False
    initially_deferred: bool = False


class DesignFunction(ApiModel):
    """Desired routine whose presentation contract is always derived from SQL."""

    id: DesignObjectId
    name: DesignIdentifier
    kind: Literal["function", "procedure"]
    arguments: DesignExpression
    identity_arguments: DesignExpression
    return_type: DesignExpression | None = None
    language: DesignIdentifier
    definition: DesignExpression

    @model_validator(mode="before")
    @classmethod
    def derive_contract_from_definition(cls, value: object) -> object:
        return _derived(cls, value, "routine")


class DesignTrigger(ApiModel):
    """Desired trigger whose complete presentation contract comes from SQL."""

    id: DesignObjectId
    name: DesignIdentifier
    relation_name: DesignIdentifier
    timing: Literal["before", "after", "instead_of"]
    events: list[Literal["insert", "update", "delete", "truncate"]] = Field(
        min_length=1,
        max_length=4,
    )
    orientation: Literal["row", "statement"]
    function_name: Annotated[str, Field(min_length=1, max_length=255)]
    function_arguments: list[DesignExpression] = Field(
        default_factory=list, max_length=100
    )
    update_columns: list[DesignIdentifier] = Field(
        default_factory=list, max_length=1600
    )
    referenced_columns: list[DesignIdentifier] = Field(
        default_factory=list, max_length=1600
    )
    when_expression: DesignExpression | None = None
    transition_relations: list[DesignExpression] = Field(
        default_factory=list, max_length=2
    )
    constraint: bool
    deferrable: bool
    initially_deferred: bool
    definition: DesignExpression

    @model_validator(mode="before")
    @classmethod
    def derive_contract_from_definition(cls, value: object) -> object:
        return _derived(cls, value, "trigger")


class DesignView(ApiModel):
    """Desired ordinary or materialized view definition."""

    id: DesignObjectId
    name: DesignIdentifier
    kind: Literal["view", "materialized_view"]
    definition: DesignExpression
    populate_on_create: bool | None = None

    @model_validator(mode="before")
    @classmethod
    def migrate_legacy_population_intent(cls, value: object) -> object:
        """Read the former ambiguous field without retaining it in new designs."""

        if not isinstance(value, dict):
            return value
        migrated = dict(value)
        legacy = migrated.pop("populated", None)
        if "populateOnCreate" not in migrated and "populate_on_create" not in migrated:
            if legacy is not None:
                migrated["populateOnCreate"] = legacy
        return migrated

    @model_validator(mode="after")
    def valid_population_intent(self) -> "DesignView":
        if self.kind == "view" and self.populate_on_create is not None:
            raise ValueError(
                "ordinary views cannot have materialized population intent"
            )
        if self.kind == "materialized_view" and self.populate_on_create is None:
            self.populate_on_create = True
        return self


class SchemiiDesignContent(ApiModel):
    """Database-independent desired schema authored by the user."""

    types: list[DesignType] = Field(default_factory=list, max_length=5_000)
    tables: list[DesignTable] = Field(default_factory=list, max_length=10_000)
    relationships: list[DesignRelationship] = Field(
        default_factory=list, max_length=20_000
    )
    functions: list[DesignFunction] = Field(default_factory=list, max_length=5_000)
    views: list[DesignView] = Field(default_factory=list, max_length=5_000)
    triggers: list[DesignTrigger] = Field(default_factory=list, max_length=10_000)


def authored_content_document(
    content: SchemiiDesignContent,
    *,
    by_alias: bool = False,
) -> dict[str, Any]:
    """Serialize only authored inputs; SQL object metadata is always re-derived."""

    document = content.model_dump(mode="json", by_alias=by_alias)
    document["types"] = [
        {"id": design_type.id, "definition": design_type.definition}
        for design_type in content.types
    ]
    document["functions"] = [
        {"id": routine.id, "definition": routine.definition}
        for routine in content.functions
    ]
    document["triggers"] = [
        {"id": trigger.id, "definition": trigger.definition}
        for trigger in content.triggers
    ]
    return document


def canonical_content(content: SchemiiDesignContent) -> str:
    """Return the one stable representation used for storage fingerprints."""

    return json.dumps(
        authored_content_document(content),
        ensure_ascii=False,
        separators=(",", ":"),
        sort_keys=True,
    )


def design_fingerprint(content: SchemiiDesignContent) -> str:
    return hashlib.sha256(canonical_content(content).encode("utf-8")).hexdigest()


class DesignValidationError(RuntimeError):
    """Desired state contains semantically inconsistent references."""

    def __init__(self, message: str, *, details: dict[str, Any] | None = None) -> None:
        self.details = details or {}
        super().__init__(message)


class DefinitionError(ValueError):
    """A safe ordinal and reason code. Native messages never cross this boundary."""

    def __init__(self, code: str, ordinal: int | None = None) -> None:
        self.code = code
        self.ordinal = ordinal
        super().__init__(code)


class DefinitionEdit(BaseModel):
    """Replace one existing object by exact kind and name."""

    model_config = ConfigDict(
        extra="forbid", frozen=True, strict=True, hide_input_in_errors=True
    )
    kind: Literal["table", "view", "index", "trigger"]
    name: str = Field(repr=False)
    sql: str = Field(repr=False)


@dataclass(frozen=True, slots=True)
class Eligibility:
    ordinal: int
    role: Literal["definition", "auxiliary", "protected"]
    reason: str | None

    @property
    def editable(self) -> bool:
        return self.role == "definition" and self.reason is None


@dataclass(frozen=True, slots=True)
class DefinitionDesign:
    """Canonical identity-free JSON and its provider-checked editing policy."""

    content: str = field(repr=False)
    eligibility: tuple[Eligibility, ...]


@dataclass(frozen=True, slots=True)
class ImportIssue:
    category: str
    object_name: str
    reason: str


DesignDocument = SchemiiDesignContent | DefinitionDesign
DesignEdits = SchemiiDesignContent | tuple[DefinitionEdit, ...]


@dataclass(frozen=True, slots=True)
class DesignImport:
    document: DesignDocument
    issues: tuple[ImportIssue, ...] = ()


@dataclass(frozen=True, slots=True)
class CreationStep:
    """A design-local lookup key and one-based positions in creation order."""

    object_id: str
    requires: tuple[int, ...]
    external: bool


@dataclass(frozen=True, slots=True)
class CreationPlan:
    column_families: dict[str, TypeFamily]
    steps: tuple[CreationStep, ...] = ()
    blocker: str | None = None


@runtime_checkable
class CreationDialect(Protocol):
    """Optional evidence for an offline, structured design handoff."""

    def creation_plan(
        self, document: SchemiiDesignContent, *, namespace: str | None = None
    ) -> CreationPlan: ...


@runtime_checkable
class DesignDialect(Dialect, Protocol):
    """Optional offline design capability. Never requires an authorized target."""

    def import_design(
        self, schema: SchemaModel, saved: str | None = None
    ) -> DesignImport: ...

    def validate_design(
        self, document: DesignDocument, *, budget: ReadBudget | None = None
    ) -> None: ...

    def edit_design(
        self,
        document: DesignDocument,
        edits: DesignEdits,
        *,
        budget: ReadBudget | None = None,
    ) -> DesignDocument: ...

    def export_design(
        self,
        document: DesignDocument,
        format: Literal["json", "sql"],
        *,
        include_drops: bool = False,
        namespace: str | None = None,
        budget: ReadBudget | None = None,
    ) -> str: ...
