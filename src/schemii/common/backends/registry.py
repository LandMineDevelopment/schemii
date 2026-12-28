"""Audited provider entry points. Profile data never names importable code."""

from __future__ import annotations

from collections.abc import Callable, Iterable, Iterator, Mapping
from contextlib import AbstractContextManager, ExitStack, contextmanager
from dataclasses import dataclass
from importlib.metadata import EntryPoint
from types import MappingProxyType
from typing import TYPE_CHECKING, Protocol, TypeGuard, get_args

from pydantic import BaseModel, ValidationError

from schemii.common.connections.models import (
    ConnectionMode,
    ManagedFileProfile,
    ManagedProfile,
    ManagedSnapshotProfile,
    ManagedWorkingProfile,
    ResolvedManagedFile,
    ResolvedManagedSnapshot,
    ResolvedWorkingCopy,
)

from . import BackendUnavailableError, TargetIdentity, TargetOperation, TargetResource
from .adapter import AnalysisDialect, ConsoleDialect, DatabaseAdapter, Dialect
from .placement import Locality, PlacementPolicy, ResourceOffer, SessionTrait

if TYPE_CHECKING:
    from schemii.common.admin_config import AdminConfig
    from schemii.common.connections.operations import OperationScope

    from .design import DesignDialect
    from .files import ManagedFiles


_PROVIDERS = (
    EntryPoint(
        name="postgresql",
        value="schemii.common.postgres.provider",
        group="schemii.backends",
    ),
    EntryPoint(
        name="sqlite", value="schemii.common.sqlite.provider", group="schemii.backends"
    ),
    EntryPoint(
        name="duckdb", value="schemii.common.duckdb.provider", group="schemii.backends"
    ),
)


class _Provider(Protocol):
    MANAGED_FILE_VERSIONS: tuple[int, ...]

    def register(
        self, config: AdminConfig, *, serving: bool
    ) -> tuple[Registration, ...]: ...

    def dialect(self, version: int) -> Dialect: ...


def _provider(engine: str) -> _Provider:
    if type(engine) is not str:
        raise BackendUnavailableError()
    entries = [entry for entry in _PROVIDERS if entry.name == engine]
    if len(entries) != 1:
        raise BackendUnavailableError()
    entry = entries[0]
    provider = entry.load()
    if not callable(provider.register) or not callable(provider.dialect):
        raise BackendUnavailableError()
    return provider


def _version(value: object) -> TypeGuard[int]:
    return type(value) is int and value > 0


def managed_file_versions() -> frozenset[tuple[str, int]]:
    """Exact opt-ins for generic managed files, independent of live mounts."""
    keys = set()
    for entry in _PROVIDERS:
        for version in _provider(entry.name).MANAGED_FILE_VERSIONS:
            key = (entry.name, version)
            if not _version(version) or key in keys:
                raise BackendUnavailableError()
            keys.add(key)
    return frozenset(keys)


def dialect(engine: str, document_version: int = 1) -> Dialect:
    """Select an offline codec without consulting a live target registry."""
    if not _version(document_version):
        raise BackendUnavailableError()
    result = _provider(engine).dialect(document_version)
    if (
        not isinstance(result, Dialect)
        or result.engine != engine
        or not _version(result.version)
        or result.version != document_version
    ):
        raise BackendUnavailableError()
    return result


def file_namespace(engine: str, version: int = 1) -> str:
    """The offline codec owns the fixed file namespace, even after retirement."""
    namespace = getattr(dialect(engine, version), "namespace", None)
    if type(namespace) is not str or not namespace.strip() or not namespace.isprintable():
        raise BackendUnavailableError()
    return namespace


def _document_dialect(document: Mapping[str, object]) -> Dialect:
    if not isinstance(document, Mapping):
        raise BackendUnavailableError()
    if any(key in document for key in ("backend", "profileVersion", "profile_version")):
        raise BackendUnavailableError()
    if "engine" not in document and "version" not in document:
        version = document.get("formatVersion", 1)
        if type(version) is not int:
            raise BackendUnavailableError()
        return dialect("postgresql", version)
    engine = document.get("engine")
    version = document.get("version")
    if (
        type(engine) is not str
        or type(version) is not int
        or "formatVersion" in document
    ):
        raise BackendUnavailableError()
    return dialect(engine, version)


def design_dialect(document: Mapping[str, object]) -> DesignDialect:
    from .design import DesignDialect

    selected = _document_dialect(document)
    if not isinstance(selected, DesignDialect):
        raise BackendUnavailableError()
    return selected


def analysis_dialect(document: Mapping[str, object]) -> AnalysisDialect:
    selected = _document_dialect(document)
    if not isinstance(selected, AnalysisDialect):
        raise BackendUnavailableError()
    return selected


def console_dialect(engine: str) -> ConsoleDialect:
    selected = dialect(engine)
    if not isinstance(selected, ConsoleDialect):
        raise BackendUnavailableError()
    return selected


Reclaimer = Callable[[str, int, bool], bool]
Observation = dict[str, dict[str, int]]

_FILE_SHAPES = {
    ManagedSnapshotProfile: (ResolvedManagedSnapshot, "read_only"),
    ManagedWorkingProfile: (ResolvedWorkingCopy, "read_write"),
    ManagedFileProfile: (ResolvedManagedFile, "read_only"),
}


@dataclass(frozen=True, slots=True)
class Registration:
    """One exact profile shape. A disabled mode supplies identity but no opener."""

    backend: str
    profile_type: type[BaseModel]
    resolved_type: type[BaseModel]
    profile_version: int
    placement: PlacementPolicy
    identity_for: Callable[[BaseModel], TargetIdentity]
    open: (
        Callable[[BaseModel, OperationScope], AbstractContextManager[DatabaseAdapter]]
        | None
    )
    local_operations: frozenset[TargetOperation] | None = None
    immutable_proof: Callable[[BaseModel], bytes] | None = None
    files: ManagedFiles | None = None
    close: Callable[[], None] | None = None
    diagnostics: Callable[..., dict] | None = None
    observation_snapshot: Callable[[], Observation] | None = None
    register_retained_connection_reclaimer: Callable[[Reclaimer], None] | None = None
    mode: ConnectionMode = "server"
    namespace: str | None = None

    @property
    def operations(self) -> frozenset[TargetOperation]:
        return self.placement.operations if self.local_operations is None else self.local_operations

    def offer(self, resource: TargetResource) -> ResourceOffer:
        """Describe local support. Live publication also needs owner and storage proof."""
        if self.open is None or type(resource) is not TargetResource or resource.backend != self.backend:
            raise BackendUnavailableError()
        return self.placement.offer(resource, self.profile_version, self.operations)

    def __post_init__(self) -> None:
        if (
            type(self.backend) is not str
            or not self.backend
            or not _version(self.profile_version)
            or self.profile_type is self.resolved_type
            or not all(
                isinstance(model, type) and issubclass(model, BaseModel)
                for model in (self.profile_type, self.resolved_type)
            )
            or type(self.mode) is not str
            or self.mode not in get_args(ConnectionMode)
            or issubclass(self.profile_type, ManagedProfile) != (self.mode != "server")
            or (
                self.namespace is not None
                and (
                    type(self.namespace) is not str
                    or not self.namespace
                    or "\x00" in self.namespace
                )
            )
            or type(self.placement) is not PlacementPolicy
            or (self.mode == "read_only") != callable(self.immutable_proof)
            or (self.mode == "server" and self.placement.locality is not Locality.NETWORK)
            or type(self.operations) is not frozenset
            or not self.operations <= self.placement.operations
            or not all(type(item) is TargetOperation for item in self.operations)
            or not callable(self.identity_for)
            or any(
                hook is not None and not callable(hook)
                for hook in (
                    self.open,
                    self.close,
                    self.diagnostics,
                    self.observation_snapshot,
                    self.register_retained_connection_reclaimer,
                )
            )
        ):
            raise BackendUnavailableError()
        if self.mode != "server":
            if (
                self.placement.locality is not (
                    Locality.IMMUTABLE if self.mode == "read_only" else Locality.EXCLUSIVE
                )
                or _FILE_SHAPES.get(self.profile_type) != (self.resolved_type, self.mode)
                or self.namespace != file_namespace(self.backend, self.profile_version)
                or (self.open is not None and self.files is None)
                or (
                    self.profile_type is ManagedFileProfile
                    and (self.backend, self.profile_version) not in managed_file_versions()
                )
            ):
                raise BackendUnavailableError()
            if self.mode == "read_only":
                from schemii.common.connections.operations import FILE_WRITES

                if self.placement.operations & FILE_WRITES or self.placement.operations & {
                    TargetOperation.RAW_SESSION,
                    TargetOperation.AI_WRITE,
                    TargetOperation.MIGRATION_REVIEW,
                }:
                    raise BackendUnavailableError()

    def check_file_identity(self, profile: ManagedProfile, identity: TargetIdentity) -> None:
        """An adapter cannot substitute another saved reference for the same label."""
        generation = getattr(profile, "generation", None)
        role = "working" if self.mode == "read_write" else "read_only"
        if (
            type(identity) is not TargetIdentity
            or type(identity.revision) is not int
            or type(identity.resource) is not TargetResource
            or type(identity.resource.generation) is not type(generation)
            or identity != TargetIdentity(
                TargetResource(self.backend, (profile.database,), generation),
                profile.owner_id, profile.id, profile.revision, role,
            )
        ):
            raise BackendUnavailableError()


_Key = tuple[str, type[BaseModel], int]


class BackendRegistry:
    """Live runtimes owned by one application. Never cache resolved credentials."""

    @classmethod
    def from_config(
        cls, config: AdminConfig, *, serving: bool = False
    ) -> BackendRegistry:
        registrations = []
        with ExitStack() as startup:
            for entry in _PROVIDERS:
                for item in _provider(entry.name).register(config, serving=serving):
                    if item.close is not None:
                        startup.callback(item.close)
                    if item.backend != entry.name:
                        raise BackendUnavailableError()
                    registrations.append(item)
            registry = cls(registrations)
            startup.pop_all()
            return registry

    def __init__(self, registrations: Iterable[Registration]) -> None:
        profiles: dict[_Key, Registration] = {}
        targets: dict[_Key, Registration] = {}
        for item in registrations:
            for index, model in (
                (profiles, item.profile_type),
                (targets, item.resolved_type),
            ):
                key = item.backend, model, item.profile_version
                if key in profiles or key in targets:
                    raise BackendUnavailableError()
                index[key] = item
        self._profiles = MappingProxyType(profiles)
        self._targets = MappingProxyType(targets)
        self._closed = False

    def registered(
        self, backend: str, profile_type: type[BaseModel], profile_version: int
    ) -> bool:
        key = (backend, profile_type, profile_version)
        return type(backend) is str and _version(profile_version) and key in self._profiles

    def bulk_providers(self) -> list[str]:
        return sorted({p.backend for p in self._profiles.values() if not self._closed and p.open
                       and TargetOperation.BULK_IMPORT in p.operations and SessionTrait.SQL_BATCH in p.placement.traits})

    def for_locality(self, locality: Locality) -> tuple[Registration, ...]:
        if self._closed:
            raise BackendUnavailableError()
        return tuple(item for item in self._profiles.values() if item.placement.locality is locality)

    def _matches(
        self, profile_type: type[BaseModel], backend: str | None
    ) -> list[Registration]:
        return [
            item
            for item in self._profiles.values()
            if not self._closed
            and item.open is not None
            and item.profile_type is profile_type
            and (backend is None or type(backend) is str and backend == item.backend)
        ]

    def enabled(
        self, profile_type: type[BaseModel], *, backend: str | None = None
    ) -> bool:
        return len(self._matches(profile_type, backend)) == 1

    def file_inspection_enabled(self) -> bool:
        """Multiple providers can share the generic managed file profile."""
        return not self._closed and any(
            item.mode != "server"
            and item.open is not None
            and item.files is not None
            and TargetOperation.INSPECT_CATALOG in item.operations
            for item in self._profiles.values()
        )

    def files(
        self, profile_type: type[BaseModel], *, backend: str | None = None
    ) -> ManagedFiles:
        matches = self._matches(profile_type, backend)
        if len(matches) != 1 or matches[0].files is None:
            raise BackendUnavailableError()
        return matches[0].files

    @staticmethod
    def _validated(
        value: BaseModel, index: Mapping[_Key, Registration]
    ) -> tuple[Registration, BaseModel]:
        # model_copy(update=...) bypasses Pydantic validation even on a frozen
        # model. Rebuild from the actual fields, including excluded credentials.
        if not isinstance(value, BaseModel):
            raise BackendUnavailableError()
        data = vars(value)
        tag = data.get("backend")
        version = data.get("profile_version")
        if type(tag) is not str or not _version(version):
            raise BackendUnavailableError()
        item = index.get((tag, type(value), version))
        if item is None:
            raise BackendUnavailableError()
        try:
            fields = value.model_fields_set
            if ("backend" in fields) != ("profile_version" in fields):
                raise BackendUnavailableError()
            validated = type(value).model_validate(data, strict=True)
        except (AttributeError, TypeError, ValidationError):
            raise BackendUnavailableError() from None
        if vars(validated) != data:
            raise BackendUnavailableError()
        if isinstance(validated, ManagedProfile):
            item.check_file_identity(validated, item.identity_for(validated))
        return item, validated

    def saved_identity(self, profile: BaseModel) -> TargetIdentity:
        """Compare saved evidence after retirement. Cannot provide a live opener."""
        item, validated = self._validated(profile, self._profiles)
        return item.identity_for(validated)

    def saved_registration(self, profile: BaseModel) -> Registration:
        """Describe saved metadata even when the provider's live mount is absent."""
        item, _ = self._validated(profile, self._profiles)
        return item

    def _live(
        self, value: BaseModel, index: Mapping[_Key, Registration]
    ) -> Registration:
        item, _ = self._validated(value, index)
        if self._closed or item.open is None:
            raise BackendUnavailableError()
        return item

    def for_profile(self, profile: BaseModel) -> Registration:
        return self._live(profile, self._profiles)

    def for_target(self, target: BaseModel) -> Registration:
        return self._live(target, self._targets)

    @contextmanager
    def open(
        self, target: BaseModel, scope: OperationScope
    ) -> Iterator[DatabaseAdapter]:
        from schemii.common.connections.operations import (
            TargetChangedError,
            require_operation,
        )

        try:
            item, validated = self._validated(target, self._targets)
            if self._closed or item.open is None:
                raise BackendUnavailableError()
            ownership = vars(validated).get("ownership")
            if ownership not in ("user", "schemii"):
                raise BackendUnavailableError()
            require_operation(
                scope.binding.product,
                scope.operation,
                item.operations,
                managed=ownership == "schemii",
            )
            identity = item.identity_for(validated)
            if scope.binding.identity != identity:
                raise TargetChangedError()
            scope.recheck()
            with item.open(validated, scope) as adapter:
                if adapter.identity != identity:
                    raise TargetChangedError()
                if isinstance(validated, ManagedProfile):
                    item.check_file_identity(validated, adapter.identity)
                    if (
                        adapter.database != validated.database
                        or getattr(adapter.dialect, "namespace", None) != item.namespace
                        or not _version(adapter.dialect.version)
                        or adapter.dialect.version != item.profile_version
                    ):
                        raise BackendUnavailableError()
                if (
                    adapter.operations != item.operations
                    or adapter.dialect.engine != item.backend
                ):
                    raise BackendUnavailableError()
                scope.recheck()
                yield adapter
        finally:
            scope.close()

    def diagnostics(self, *, application: object, analysis: object) -> dict:
        builders = [
            item.diagnostics for item in self._profiles.values() if item.diagnostics
        ]
        if self._closed or len(builders) != 1:
            raise BackendUnavailableError()
        return builders[0](application=application, analysis=analysis)

    def observation_snapshot(self) -> Observation:
        snapshot = {}
        for item in self._profiles.values():
            if item.observation_snapshot is not None:
                snapshot.update(item.observation_snapshot())
        return snapshot

    def register_retained_connection_reclaimer(self, reclaimer: Reclaimer) -> None:
        for item in self._profiles.values():
            if item.register_retained_connection_reclaimer is not None:
                item.register_retained_connection_reclaimer(reclaimer)

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        with ExitStack() as cleanup:
            for item in self._profiles.values():
                if item.close is not None:
                    cleanup.callback(item.close)
