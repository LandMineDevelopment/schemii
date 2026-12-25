"""Private saved SQLite documents and the only client-editable presentation state."""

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
from schemii.common.backends.files import SnapshotReadError
from schemii.common.backends.registry import dialect
from schemii.common.backends.schema import SchemaModel
from schemii.common.connections.models import SCHEMII_CONNECTION_OWNER_ID
from schemii.common.connections.operations import TargetBinding

from .models import Coordinate


# The caller checks the *saved* profile and grant, even when the file is offline.
# This check must raise on denial and never substitute a newer live binding.
SnapshotAuthorizer = Callable[[TargetBinding], None]
_MAX_LAYOUT_BYTES = 4 * 1024 * 1024


def valid_diagram_binding(owner_id: str, binding: TargetBinding) -> bool:
    identity = binding.identity
    resource = identity.resource
    return (
        bool(owner_id)
        and binding.actor_id == owner_id
        and binding.product == "schemii"
        and identity.owner_id == SCHEMII_CONNECTION_OWNER_ID
        and isinstance(identity.profile_id, str)
        and type(identity.revision) is int
        and 1 <= identity.revision <= 2**31 - 1
        and resource.backend == "sqlite"
        and isinstance(resource.parts, tuple)
        and len(resource.parts) == 1
        and isinstance(resource.parts[0], str)
        and (
            (
                identity.role == "read_only"
                and re.fullmatch(r"sqlite_[0-9a-f]{32}", identity.profile_id) is not None
                and re.fullmatch(r"snapshot_[0-9a-f]{32}", resource.parts[0]) is not None
                and type(resource.generation) is int
                and 1 <= resource.generation <= 2**63 - 1
            )
            or (
                identity.role == "working"
                and re.fullmatch(r"work_[0-9a-f]{32}", identity.profile_id) is not None
                and re.fullmatch(r"writable_[0-9a-f]{32}", resource.parts[0]) is not None
                and resource.generation is None
            )
        )
    )


def valid_snapshot_binding(owner_id: str, binding: TargetBinding) -> bool:
    """The snapshot console accepts immutable generations only."""
    return binding.identity.role == "read_only" and valid_diagram_binding(owner_id, binding)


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


def catalog_evidence(binding: TargetBinding, catalog_json: str) -> SchemaModel:
    """Bind the saved envelope before the offline codec verifies its contents."""
    if not isinstance(catalog_json, str) or len(catalog_json.encode()) > 16 * 1024 * 1024:
        raise ValueError("Invalid snapshot document size")
    document = json.loads(catalog_json, object_pairs_hook=_schema_fields)
    if (
        not isinstance(document, dict)
        or document.keys()
        != {"version", "identity", "namespace", "objects", "warnings", "fingerprint"}
        or document["namespace"] != "main"
        or json.dumps(document["identity"], sort_keys=True)
        != json.dumps(asdict(binding.identity), sort_keys=True)
    ):
        raise ValueError("Invalid snapshot document binding")
    try:
        codec = dialect(binding.identity.resource.backend, document["version"])
        catalog = codec.load_schema(catalog_json)
    except (BackendUnavailableError, SnapshotReadError):
        raise ValueError("Invalid snapshot document") from None
    if catalog.identity != binding.identity or catalog.fingerprint != document["fingerprint"]:
        raise ValueError("Invalid snapshot catalog evidence")
    return catalog


class SnapshotTablePosition(ApiModel):
    """SQLite names are exact, single identifiers, including dots and whitespace."""

    model_config = ConfigDict(frozen=True, revalidate_instances="always")

    name: str = Field(strict=True, max_length=1_048_576)
    x: Coordinate
    y: Coordinate

    @field_validator("name")
    @classmethod
    def exact_name(cls, name: str) -> str:
        if "\x00" in name:
            raise ValueError("Invalid SQLite object name")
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
