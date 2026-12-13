"""Target discovery after authorization. Metadata never uses this registry."""

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from types import MappingProxyType
from typing import Generic, Protocol, TypeVar


@dataclass(frozen=True)
class TargetResource:
    """The configured destination, independent of the login used to reach it."""

    backend: str
    parts: tuple[str | int, ...]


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


class TargetBackend(Protocol):
    """Discovery operations on one already authorized target."""

    @property
    def identity(self) -> TargetIdentity: ...

    def test_connection(self) -> ConnectionTest: ...

    def list_namespaces(self) -> tuple[Namespace, ...]: ...


class BackendUnavailableError(RuntimeError):
    def __init__(self) -> None:
        super().__init__("The requested database backend is unavailable")


Target = TypeVar("Target")
Runtime = TypeVar("Runtime")
Backend = TypeVar("Backend", bound=TargetBackend)


class BackendRegistry(Generic[Target, Runtime, Backend]):
    """Bind a trusted factory per use, never cache a resolved credential.

    Legacy profiles have no engine field. Their exact resolved type is the
    discriminator, so a new shape cannot silently inherit an existing driver.
    """

    def __init__(
        self, factories: Mapping[type[Target], Callable[[Target, Runtime], Backend]]
    ) -> None:
        self._factories = MappingProxyType(dict(factories))

    def resolve(self, target: Target, runtime: Runtime) -> Backend:
        factory = self._factories.get(type(target))
        if factory is None or runtime is None:
            raise BackendUnavailableError()
        return factory(target, runtime)
