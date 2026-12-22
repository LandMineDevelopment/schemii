"""Trusted target configuration. Metadata never connects through this registry."""

from collections.abc import Mapping
from dataclasses import dataclass
from enum import Enum
from types import MappingProxyType
from typing import Any, ClassVar, Generic, Protocol, TypeVar


class TargetOperation(Enum):
    TEST_CONNECTION = "test_connection"
    LIST_NAMESPACES = "list_namespaces"
    INSPECT_CATALOG = "inspect_catalog"
    INSPECT_READABLE = "inspect_readable"
    BROWSE_ROWS = "browse_rows"
    CONSOLE_READ = "console_read"
    EXPLAIN = "explain"
    RAW_SESSION = "raw_session"
    MIGRATION_REVIEW = "migration_review"
    MIGRATION_APPLY = "migration_apply"
    BULK_IMPORT = "bulk_import"
    CSV_EXPORT = "csv_export"
    MODEL_READ = "model_read"
    REPORT_READ = "report_read"
    REPORT_EXPORT = "report_export"
    AI_READ = "ai_read"
    AI_WRITE = "ai_write"
    ASSIGN_ROLE = "assign_role"


@dataclass(frozen=True)
class TargetResource:
    """Configured destination independent of login. Live servers lack a generation."""

    backend: str
    parts: tuple[str | int, ...]
    generation: int | None = None


@dataclass(frozen=True)
class TargetIdentity:
    """Non-secret profile and role evidence. Equality does not confer access."""

    resource: TargetResource
    owner_id: str | None
    profile_id: str
    revision: int
    role: str


class ConnectionTest(Protocol):
    @property
    def ok(self) -> bool: ...

    @property
    def database(self) -> str: ...

    @property
    def server_version(self) -> str: ...


class Namespace(Protocol):
    @property
    def name(self) -> str: ...

    @property
    def system(self) -> bool: ...


class Catalog(Protocol):
    """Identity shared by native catalogs. Each engine keeps its own schema details."""

    @property
    def namespace(self) -> str: ...

    @property
    def fingerprint(self) -> str: ...


class TargetBackend(Protocol):
    """An installed adapter declares its exact profile shapes and capabilities."""

    profile_type: ClassVar[type]
    resolved_type: ClassVar[type]
    profile_version: ClassVar[int]
    operations: ClassVar[frozenset[TargetOperation]]

    def __init__(self, target: Any, runtime: Any) -> None: ...

    @staticmethod
    def identity_for(profile: Any) -> TargetIdentity: ...

    @property
    def identity(self) -> TargetIdentity: ...

    def test_connection(self) -> ConnectionTest: ...

    def list_namespaces(self) -> tuple[Namespace, ...]: ...

    def inspect_catalog(self, namespace: str) -> Catalog: ...


class BackendUnavailableError(RuntimeError):
    code = "target_backend_unavailable"

    def __init__(self) -> None:
        super().__init__("The requested database backend is unavailable")


Backend = TypeVar("Backend", bound=TargetBackend)


class BackendRegistry(Generic[Backend]):
    """Select only installed factories. Never cache a resolved credential."""

    def __init__(self, factories: Mapping[str, type[Backend]]) -> None:
        self._factories = MappingProxyType(dict(factories))

    def _registered(self, profile: object) -> type[Backend]:
        key = getattr(profile, "backend", None)
        version = getattr(profile, "profile_version", None)
        factory = self._factories.get(key) if type(key) is str else None
        if (
            factory is None
            or type(version) is not int
            or version != factory.profile_version
        ):
            raise BackendUnavailableError()
        return factory

    def for_profile(self, profile: object) -> type[Backend]:
        factory = self._registered(profile)
        if type(profile) is not factory.profile_type:
            raise BackendUnavailableError()
        return factory

    def for_target(self, target: object) -> type[Backend]:
        factory = self._registered(target)
        if type(target) is not factory.resolved_type:
            raise BackendUnavailableError()
        return factory

    def resolve(self, target: object, runtime: object) -> Backend:
        factory = self.for_target(target)
        if runtime is None:
            raise BackendUnavailableError()
        return factory(target, runtime)
