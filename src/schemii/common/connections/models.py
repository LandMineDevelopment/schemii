"""Versioned target metadata and saved profile identifiers."""

from __future__ import annotations

import unicodedata
from abc import ABC, abstractmethod
from datetime import datetime
from enum import Enum
from typing import TYPE_CHECKING, Annotated, Literal, TypeVar

from pydantic import (
    AfterValidator,
    AwareDatetime,
    BaseModel,
    ConfigDict,
    Field,
    SecretStr,
    field_validator,
    model_validator,
)
from pydantic.alias_generators import to_camel

from schemii.common.backends import TargetOperation

if TYPE_CHECKING:
    # Bare @computed_field wraps the getter in a read-only property.
    from builtins import property as computed_field
else:
    from pydantic import computed_field

ConnectionId = Annotated[str, Field(strict=True, pattern=r"^(?:pg|file|sqlite|work)_[0-9a-f]{32}$")]
ConnectionMode = Literal["server", "read_only", "read_write"]
ConnectionName = Annotated[str, Field(min_length=1, max_length=128)]
Host = Annotated[str, Field(min_length=1, max_length=255)]
MAX_CONNECT_TIMEOUT_SECONDS = 30
SCHEMII_CONNECTION_OWNER_ID = "user_schemii_connection_pool"
ConnectionOwnership = Literal["user", "schemii"]
ProfileVersion = Annotated[int, Field(strict=True, ge=1, le=1, frozen=True)]


def ownership_for_owner(owner_id: str | None) -> ConnectionOwnership:
    return "schemii" if owner_id == SCHEMII_CONNECTION_OWNER_ID else "user"


def _postgres_identifier(value: str) -> str:
    if "\x00" in value or len(value.encode("utf-8")) > 63:
        raise ValueError("value must be a valid PostgreSQL identifier")
    return value


DatabaseName = Annotated[
    str,
    Field(min_length=1),
    AfterValidator(_postgres_identifier),
]
Username = Annotated[
    str,
    Field(min_length=1),
    AfterValidator(_postgres_identifier),
]
Port = Annotated[int, Field(strict=True, ge=1, le=65535)]
ConnectTimeout = Annotated[
    int,
    Field(strict=True, ge=1, le=MAX_CONNECT_TIMEOUT_SECONDS),
]


def _bounded_password(value: SecretStr) -> SecretStr:
    if len(value.get_secret_value().encode("utf-8")) > 4096:
        raise ValueError("password must not exceed 4096 UTF-8 bytes")
    return value


Password = Annotated[
    SecretStr,
    Field(min_length=1, max_length=4096),
    AfterValidator(_bounded_password),
]


class PostgresSslMode(str, Enum):
    DISABLE = "disable"
    ALLOW = "allow"
    PREFER = "prefer"
    REQUIRE = "require"
    VERIFY_CA = "verify-ca"
    VERIFY_FULL = "verify-full"


class _ConnectionModel(BaseModel):
    model_config = ConfigDict(
        alias_generator=to_camel,
        extra="forbid",
        populate_by_name=True,
    )


class _TargetMetadata(_ConnectionModel):
    name: ConnectionName


class ConnectionProfile(_TargetMetadata):
    """A credential-free, workspace-selectable connection."""

    id: ConnectionId
    owner_id: str | None
    ownership: ConnectionOwnership
    backend: str
    profile_version: ProfileVersion
    revision: Annotated[int, Field(strict=True, ge=1)]
    created_at: AwareDatetime
    updated_at: AwareDatetime

    if TYPE_CHECKING:
        # Legacy file profiles derive this value without adding a wire field.
        @property
        def database(self) -> str: ...


class PostgresConnectionMetadata(_TargetMetadata):
    """Keep the flat PostgreSQL contract for legacy and explicitly tagged input."""

    backend: Literal["postgresql"] = Field(default="postgresql", frozen=True)
    profile_version: ProfileVersion = 1
    host: Host
    port: Port = 5432
    database: DatabaseName
    username: Username
    ssl_mode: PostgresSslMode = PostgresSslMode.VERIFY_FULL
    connect_timeout: ConnectTimeout = 10

    @model_validator(mode="after")
    def complete_profile_tag(self) -> "PostgresConnectionMetadata":
        if ("backend" in self.model_fields_set) != ("profile_version" in self.model_fields_set):
            raise ValueError("backend and profileVersion must be supplied together")
        return self

    @field_validator("name", "host", mode="before")
    @classmethod
    def normalize_metadata_text(cls, value: object) -> object:
        return value.strip() if isinstance(value, str) else value

    @field_validator("host")
    @classmethod
    def validate_host(cls, value: str) -> str:
        if "," in value or any(
            character.isspace() or ord(character) < 32 or ord(character) == 127
            for character in value
        ):
            raise ValueError(
                "host must identify one server and contain no whitespace or control characters"
            )
        return value


def is_working_id(connection_id: str) -> bool:
    return connection_id.startswith("work_")


def is_sqlite_id(connection_id: str) -> bool:
    return connection_id.startswith("sqlite_") or is_working_id(connection_id)


def is_file_id(connection_id: str) -> bool:
    return connection_id.startswith("file_") or is_sqlite_id(connection_id)


class ManagedMetadata(_TargetMetadata):
    """Operator-managed reference only. No file locations or connection credentials."""

    model_config = ConfigDict(frozen=True, revalidate_instances="always")

    backend: str
    profile_version: ProfileVersion

    @field_validator("name")
    @classmethod
    def public_label(cls, value: str) -> str:
        normalized = unicodedata.normalize("NFKC", value).casefold()
        if (
            not value.isprintable()
            or value != value.strip()
            or normalized in {".", ".."}
            or any(char in normalized for char in "/\\:")
        ):
            raise ValueError("Managed file name must be a public label")
        return value


class ManagedSnapshotMetadata(ManagedMetadata):
    backend: Literal["sqlite"]
    snapshot_id: str = Field(strict=True, pattern=r"^snapshot_[0-9a-f]{32}$")
    generation: Annotated[int, Field(strict=True, ge=1, le=2**63 - 1)]


class ManagedWorkingMetadata(ManagedMetadata):
    backend: Literal["sqlite"]
    writable_id: str = Field(strict=True, pattern=r"^writable_[0-9a-f]{32}$")


class ManagedProfile(ManagedMetadata, ConnectionProfile):
    owner_id: str
    ownership: Literal["schemii"]

    @model_validator(mode="after")
    def valid_binding(self) -> "ManagedProfile":
        if self.owner_id != SCHEMII_CONNECTION_OWNER_ID:
            raise ValueError("File profiles require the managed connection owner")
        if self.updated_at < self.created_at:
            raise ValueError("updated_at cannot be earlier than created_at")
        return self


FileProfile = TypeVar("FileProfile", bound=ManagedProfile)


class ResolvedFile(ManagedProfile, ABC):
    @abstractmethod
    def public_profile(self) -> ManagedProfile: ...


class ManagedWorkingProfile(ManagedWorkingMetadata, ManagedProfile):
    backend: Literal["sqlite"]
    id: str = Field(strict=True, pattern=r"^work_[0-9a-f]{32}$")

    @property
    def database(self) -> str:
        return self.writable_id


class ResolvedWorkingCopy(ManagedWorkingProfile, ResolvedFile):
    """A working copy needs no credential, generation or content digest."""

    def public_profile(self) -> ManagedWorkingProfile:
        return ManagedWorkingProfile.model_validate(self.model_dump())


class ManagedSnapshotProfile(ManagedSnapshotMetadata, ManagedProfile):
    """Public metadata for one immutable, Schemii-owned snapshot binding."""

    backend: Literal["sqlite"]
    id: str = Field(strict=True, pattern=r"^sqlite_[0-9a-f]{32}$")
    mode: Literal["read_only"] = "read_only"

    @property
    def database(self) -> str:
        return self.snapshot_id


class ResolvedManagedSnapshot(ManagedSnapshotProfile, ResolvedFile):
    """Internal identity for comparison with the operator registry on every use."""

    model_config = ConfigDict(hide_input_in_errors=True)

    sha256: str = Field(strict=True, pattern=r"^[0-9a-f]{64}$", repr=False, exclude=True)

    def public_profile(self) -> ManagedSnapshotProfile:
        return ManagedSnapshotProfile.model_validate(self.model_dump())


class ManagedFileReference(_ConnectionModel):
    """Only an audited profile version and an opaque operator-approved generation."""

    backend: str = Field(strict=True, pattern=r"^[a-z][a-z0-9_]{0,31}$")
    profile_version: ProfileVersion
    resource_id: str = Field(strict=True, pattern=r"^resource_[0-9a-f]{32}$")
    generation: Annotated[int, Field(strict=True, ge=1, le=2**63 - 1)]

    @model_validator(mode="after")
    def registered(self) -> "ManagedFileReference":
        from schemii.common.backends.registry import managed_file_versions

        if (self.backend, self.profile_version) not in managed_file_versions():
            raise ValueError("Unsupported managed file profile")
        return self


class ManagedFileMetadata(ManagedFileReference, ManagedMetadata):
    """Only the provider supplies the public label for a registered generation."""


class ManagedFileProfile(ManagedFileMetadata, ManagedProfile):
    id: str = Field(strict=True, pattern=r"^file_[0-9a-f]{32}$")
    database: DatabaseName

    @model_validator(mode="after")
    def valid_resource(self) -> "ManagedFileProfile":
        if self.database != self.resource_id:
            raise ValueError("Database reference does not match the registered file")
        return self


class ResolvedManagedFile(ManagedFileProfile, ResolvedFile):
    def public_profile(self) -> ManagedFileProfile:
        return ManagedFileProfile.model_validate(self.model_dump())


class PostgresConnectionCreate(PostgresConnectionMetadata):
    model_config = ConfigDict(revalidate_instances="always")

    password: Password | None = None


class PostgresConnectionUpdate(_ConnectionModel):
    expected_revision: Annotated[int, Field(strict=True, ge=1)]
    name: ConnectionName | None = None
    host: Host | None = None
    port: Port | None = None
    database: DatabaseName | None = None
    username: Username | None = None
    ssl_mode: PostgresSslMode | None = None
    connect_timeout: ConnectTimeout | None = None
    password: Password | None = None

    @field_validator("name", "host", mode="before")
    @classmethod
    def normalize_metadata_text(cls, value: object) -> object:
        return value.strip() if isinstance(value, str) else value

    @field_validator("host")
    @classmethod
    def validate_host(cls, value: str | None) -> str | None:
        if value is not None and (
            "," in value
            or any(
                character.isspace() or ord(character) < 32 or ord(character) == 127
                for character in value
            )
        ):
            raise ValueError(
                "host must identify one server and contain no whitespace or control characters"
            )
        return value

    @model_validator(mode="after")
    def validate_changes(self) -> "PostgresConnectionUpdate":
        changed = self.model_fields_set - {"expected_revision"}
        if not changed:
            raise ValueError("at least one connection field must be provided")
        if any(field != "password" and getattr(self, field) is None for field in changed):
            raise ValueError("connection fields cannot be null")
        return self


class PostgresConnectionProfile(PostgresConnectionMetadata, ConnectionProfile):
    """Public connection metadata; credentials are intentionally absent."""

    backend: Literal["postgresql"] = Field(default="postgresql", frozen=True)
    id: str = Field(pattern=r"^pg_[0-9a-f]{32}$")
    owner_id: str | None = None
    ownership: ConnectionOwnership = "user"
    revision: Annotated[int, Field(strict=True, ge=1)]
    credential_stored: bool = Field(strict=True)
    created_at: datetime
    updated_at: datetime

    @field_validator("created_at", "updated_at")
    @classmethod
    def require_timezone(cls, value: datetime) -> datetime:
        if value.utcoffset() is None:
            raise ValueError("connection timestamps must include a timezone")
        return value

    @model_validator(mode="after")
    def valid_chronology(self) -> "PostgresConnectionProfile":
        if self.updated_at < self.created_at:
            raise ValueError("updated_at cannot be earlier than created_at")
        if self.ownership != ownership_for_owner(self.owner_id):
            raise ValueError("connection ownership does not match its owner")
        return self


ConnectionResponse = (
    PostgresConnectionProfile | ManagedSnapshotProfile | ManagedWorkingProfile | ManagedFileProfile
)


class ConnectionDescription(_ConnectionModel):
    """One actor's current choices. Live operations always check authority again."""

    profile: ConnectionResponse
    namespace: str | None
    mode: ConnectionMode
    available: bool
    actions: tuple[TargetOperation, ...]
    can_analyze: bool = False
    can_review: bool = False
    can_check_outcome: bool = False

    @computed_field
    def database(self) -> str:
        return self.profile.database

    @computed_field
    def generation(self) -> str | None:
        # Preserve all 63 bits through JavaScript without changing legacy profiles.
        if isinstance(self.profile, (ManagedSnapshotProfile, ManagedFileProfile)):
            return str(self.profile.generation)
        return None


class ResolvedPostgresConnection(PostgresConnectionMetadata):
    """Internal target resolved only when opening PostgreSQL."""

    id: str = Field(pattern=r"^pg_[0-9a-f]{32}$")
    owner_id: str | None = None
    ownership: ConnectionOwnership = "user"
    revision: Annotated[int, Field(strict=True, ge=1)]
    password: SecretStr | None = None

    @model_validator(mode="after")
    def valid_ownership(self) -> "ResolvedPostgresConnection":
        if self.ownership != ownership_for_owner(self.owner_id):
            raise ValueError("connection ownership does not match its owner")
        return self
