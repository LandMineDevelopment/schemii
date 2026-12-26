"""Private saved file catalogs and the only client-editable presentation state."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import asdict, dataclass, field
from datetime import datetime
import json
import re
from typing import Annotated

from pydantic import ConfigDict, Field, TypeAdapter, field_validator, model_validator

from schemii.common.api.models import ApiModel
from schemii.common.backends import BackendUnavailableError
from schemii.common.backends.design import DesignDialect
from schemii.common.backends.files import SnapshotReadError
from schemii.common.backends.registry import dialect, file_namespace, managed_file_versions
from schemii.common.backends.schema import SchemaModel
from schemii.common.connections.models import SCHEMII_CONNECTION_OWNER_ID, is_sqlite_id
from schemii.common.connections.operations import TargetBinding

from .models import Coordinate


# The caller checks the *saved* profile and grant, even when the file is offline.
# This check must raise on denial and never substitute a newer live binding.
SnapshotAuthorizer = Callable[[TargetBinding], None]
_MAX_LAYOUT_BYTES = 4 * 1024 * 1024
_MAX_CATALOG_BYTES = 16 * 1024 * 1024


def valid_diagram_binding(owner_id: str, binding: TargetBinding) -> bool:
    identity = binding.identity
    resource = identity.resource
    if (
        not owner_id
        or binding.actor_id != owner_id
        or binding.product != "schemii"
        or identity.owner_id != SCHEMII_CONNECTION_OWNER_ID
        or type(identity.profile_id) is not str
        or type(identity.revision) is not int
        or not 1 <= identity.revision <= 2**31 - 1
        or type(resource.backend) is not str
        or type(resource.parts) is not tuple
        or len(resource.parts) != 1
        or type(resource.parts[0]) is not str
    ):
        return False
    if identity.role == "working":
        return (
            resource.backend == "sqlite"
            and re.fullmatch(r"work_[0-9a-f]{32}", identity.profile_id) is not None
            and re.fullmatch(r"writable_[0-9a-f]{32}", resource.parts[0]) is not None
            and resource.generation is None
        )
    if (
        identity.role != "read_only"
        or type(resource.generation) is not int
        or not 1 <= resource.generation <= 2**63 - 1
    ):
        return False
    if resource.backend == "sqlite":
        return (
            re.fullmatch(r"sqlite_[0-9a-f]{32}", identity.profile_id) is not None
            and re.fullmatch(r"snapshot_[0-9a-f]{32}", resource.parts[0]) is not None
        )
    return (
        resource.backend != "postgresql"
        and re.fullmatch(r"file_[0-9a-f]{32}", identity.profile_id) is not None
        and re.fullmatch(r"resource_[0-9a-f]{32}", resource.parts[0]) is not None
        and (resource.backend, 1) in managed_file_versions()
    )


def valid_snapshot_binding(owner_id: str, binding: TargetBinding) -> bool:
    """The snapshot console accepts immutable generations only."""
    return binding.identity.role == "read_only" and valid_diagram_binding(owner_id, binding)


def supports_snapshot_design(binding: TargetBinding) -> bool:
    """Only the two legacy shapes have a persisted definition format (0051)."""
    if not is_sqlite_id(binding.identity.profile_id) or not valid_diagram_binding(
        binding.actor_id, binding
    ):
        return False
    try:
        return isinstance(dialect(binding.identity.resource.backend, 1), DesignDialect)
    except BackendUnavailableError:
        return False


def _schema_fields(pairs: list[tuple[str, object]]) -> dict[str, object]:
    fields = dict(pairs)
    if len(fields) != len(pairs) or fields.keys() & {
        "rows",
        "sha256",
        "snapshot_sha256",
        "snapshotSha256",
    }:
        raise ValueError("Invalid snapshot document fields")
    return fields


def _invalid_constant(value: str) -> None:
    raise ValueError("Invalid JSON number")


def valid_diagram_catalog(
    binding: TargetBinding, catalog: SchemaModel, namespace: str,
) -> bool:
    """Check live and decoded schema facts before indexing them by exact names."""
    resource = binding.identity.resource
    if (
        not isinstance(catalog, SchemaModel)
        or catalog.identity != binding.identity
        or catalog.engine != resource.backend
        or type(catalog.version) is not int
        or catalog.version != 1
        or catalog.database != resource.parts[0]
        or catalog.namespace != namespace
        or type(catalog.fingerprint) is not str
        or not re.fullmatch(r"[0-9a-f]{64}", catalog.fingerprint)
        or any(item.namespace != namespace for item in catalog.objects)
        or any(
            link.source_namespace != namespace or link.target_namespace != namespace
            for link in catalog.relationships
        )
    ):
        return False
    relations = (*catalog.tables, *catalog.views)
    return len({item.name for item in relations}) == len(relations)


def catalog_evidence(
    binding: TargetBinding, catalog_json: str, expected_fingerprint: str,
) -> SchemaModel:
    """Bind the envelope to the inspection or saved index, then verify with its codec."""
    if (
        type(catalog_json) is not str
        or len(catalog_json) > _MAX_CATALOG_BYTES
        or len(catalog_json.encode()) > _MAX_CATALOG_BYTES
    ):
        raise ValueError("Invalid snapshot document size")
    document = json.loads(
        catalog_json, object_pairs_hook=_schema_fields, parse_constant=_invalid_constant
    )
    if (
        not isinstance(document, dict)
        or document.keys()
        != {"version", "identity", "namespace", "objects", "warnings", "fingerprint"}
        or type(document["version"]) is not int
        or document["version"] != 1
        or document["fingerprint"] != expected_fingerprint
        or not isinstance(document["objects"], list)
        or not all(isinstance(item, dict) for item in document["objects"])
        or not isinstance(document["warnings"], list)
        or not all(isinstance(item, str) for item in document["warnings"])
        or json.dumps(document["identity"], sort_keys=True)
        != json.dumps(asdict(binding.identity), sort_keys=True)
    ):
        raise ValueError("Invalid snapshot document binding")
    try:
        engine = binding.identity.resource.backend
        namespace = file_namespace(engine, 1)
        if document["namespace"] != namespace:
            raise ValueError("Invalid snapshot namespace")
        codec = dialect(engine, document["version"])
        catalog = codec.load_schema(catalog_json)
    except (BackendUnavailableError, SnapshotReadError):
        raise ValueError("Invalid snapshot document") from None
    if (
        not valid_diagram_catalog(binding, catalog, namespace)
        or catalog.fingerprint != document["fingerprint"]
    ):
        raise ValueError("Invalid snapshot catalog evidence")
    return catalog


class SnapshotTablePosition(ApiModel):
    """Names are exact, single identifiers, including dots and whitespace."""

    model_config = ConfigDict(frozen=True, revalidate_instances="always")

    name: str = Field(strict=True, max_length=1_048_576)
    x: Coordinate
    y: Coordinate

    @field_validator("name")
    @classmethod
    def exact_name(cls, name: str) -> str:
        if "\x00" in name:
            raise ValueError("Invalid diagram object name")
        return name


_POSITIONS = TypeAdapter(tuple[SnapshotTablePosition, ...])


class SnapshotLayoutUpdate(ApiModel):
    model_config = ConfigDict(frozen=True, revalidate_instances="always")

    expected_revision: Annotated[int, Field(strict=True, ge=1)]
    tables: tuple[SnapshotTablePosition, ...] = Field(max_length=10_000)

    @model_validator(mode="after")
    def bounded_positions(self) -> SnapshotLayoutUpdate:
        if len({position.name for position in self.tables}) != len(self.tables):
            raise ValueError("Table positions must have unique names")
        # Measure just the persisted positions. A revision gaining a digit must
        # never make a previously accepted layout impossible to reopen.
        if sum(len(position.name) for position in self.tables) > _MAX_LAYOUT_BYTES or (
            len(_POSITIONS.dump_json(self.tables)) > _MAX_LAYOUT_BYTES
        ):
            raise ValueError("Snapshot layout is too large")
        return self

    def tables_json(self) -> str:
        return _POSITIONS.dump_json(self.tables).decode()


@dataclass(frozen=True, slots=True)
class SnapshotWorkspaceSummary:
    """Private owner index. Resolve the binding before disclosing any source details."""

    id: str
    revision: int
    name: str = field(repr=False)
    created_at: datetime
    updated_at: datetime
    binding: TargetBinding = field(repr=False)
    fingerprint: str = field(repr=False)


@dataclass(frozen=True, slots=True)
class SnapshotWorkspace(SnapshotWorkspaceSummary):
    """Never an editable design or an API response. No file digest or live handle."""

    catalog_json: str = field(repr=False)
    tables: tuple[SnapshotTablePosition, ...] = field(repr=False)

    def summary(self) -> SnapshotWorkspaceSummary:
        return SnapshotWorkspaceSummary(
            id=self.id,
            revision=self.revision,
            name=self.name,
            created_at=self.created_at,
            updated_at=self.updated_at,
            binding=self.binding,
            fingerprint=self.fingerprint,
        )
