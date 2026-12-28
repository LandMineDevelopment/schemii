"""Metadata repository composition boundary."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Callable, Mapping

if TYPE_CHECKING:
    from schemii.common.ai.credential_store import MemoryAiCredentialStore, PostgresAiCredentialStore
    from schemii.common.ai.instance_provider_store import MemoryInstanceAiProviderStore, PostgresInstanceAiProviderStore
from schemii.common.connections.store import (
    ConnectionRepository,
    InMemoryConnectionRepository,
)
from schemii.common.connections.policy import (
    AllowAllConnectionTargetPolicy,
    ConnectionTargetPolicy,
    MetadataControlPlaneTargetPolicy,
)

from .capacity import ClusterMetadata, control_factory
from .config import MetadataConfig
from .crypto import CredentialCipher
from .database import MetadataReadinessProbe
from .member_lease import MemberLease
from .permits import PermitLedger
from .serving import ApplicationConnections, ServingOwner
from .limit_events import (
    InMemoryLimitEventRecorder,
    LimitEventRecorder,
    PostgresLimitEventRecorder,
)
from .secrets import read_encryption_key


def _no_runtime_work() -> None:
    """No probe or shutdown work is owned by this repository."""


def _memory_ai_credentials() -> MemoryAiCredentialStore:
    from schemii.common.ai.credential_store import MemoryAiCredentialStore

    return MemoryAiCredentialStore()


def _memory_ai_instance_providers() -> MemoryInstanceAiProviderStore:
    from schemii.common.ai.instance_provider_store import MemoryInstanceAiProviderStore

    return MemoryInstanceAiProviderStore()


@dataclass(frozen=True)
class MetadataRepositories:
    connections: ConnectionRepository
    limit_events: LimitEventRecorder = field(
        default_factory=InMemoryLimitEventRecorder,
        repr=False,
        compare=False,
    )
    serving: ServingOwner | MemberLease = field(default_factory=ServingOwner, repr=False, compare=False)
    lanes: ClusterMetadata | None = field(default=None, repr=False, compare=False)
    storage: str = "memory"
    durable: bool = False
    readiness_probe: Callable[[], None] = field(
        default=_no_runtime_work,
        repr=False,
        compare=False,
    )
    target_policy: ConnectionTargetPolicy = field(
        default_factory=AllowAllConnectionTargetPolicy,
        repr=False,
        compare=False,
    )
    connection_factory: Callable[[], Any] | None = field(
        default=None,
        repr=False,
        compare=False,
    )
    ai_credentials: MemoryAiCredentialStore | PostgresAiCredentialStore = field(
        default_factory=_memory_ai_credentials,
        repr=False,
        compare=False,
    )
    ai_instance_providers: MemoryInstanceAiProviderStore | PostgresInstanceAiProviderStore = field(
        default_factory=_memory_ai_instance_providers,
        repr=False,
        compare=False,
    )
    close_runtime: Callable[[], None] = field(
        default=_no_runtime_work,
        repr=False,
        compare=False,
    )

    @property
    def member(self) -> MemberLease | None:
        return self.serving if isinstance(self.serving, MemberLease) else None

    def permits(self, role: str = "api") -> PermitLedger | None:
        member = self.member
        if member is None:
            return None
        if self.lanes is None or role not in member.identity.roles:
            raise RuntimeError("Expected an admitted resource owner")
        return PermitLedger(member, self.lanes.ordinary, self.lanes.control, role=role)

    def check_readiness(self) -> None:
        self.readiness_probe()

    def close(self) -> None:
        self.close_runtime()


def create_metadata_repositories(
    env: Mapping[str, str] | None = None,
    *,
    member: MemberLease | None = None,
    lanes: ClusterMetadata | None = None,
    maximum_connections_per_owner: int = 100,
    limit_event_retention_days: int = 30,
    maximum_limit_events: int = 100_000,
    credential_inactivity_days: int = 30,
    credential_expiration_enabled: bool = True,
) -> MetadataRepositories:
    """Construct repositories without migrating or claiming a serving role."""

    config = MetadataConfig.from_env(env)
    if (member is None) != (lanes is None) or (
        member is not None and (
            lanes is None or config is None or not member.live
            or member.membership.connections is not lanes.control
        )
    ):
        raise RuntimeError("Incomplete or mismatched member admission")
    if config is None:
        from schemii.common.ai.credential_store import MemoryAiCredentialStore
        from schemii.common.ai.instance_provider_store import MemoryInstanceAiProviderStore

        return MetadataRepositories(
            ai_credentials=MemoryAiCredentialStore(
                inactivity_days=credential_inactivity_days,
                expiration_enabled=credential_expiration_enabled,
            ),
            ai_instance_providers=MemoryInstanceAiProviderStore(),
            connections=InMemoryConnectionRepository(
                max_connections_per_owner=maximum_connections_per_owner
            ),
            limit_events=InMemoryLimitEventRecorder(
                retention_days=limit_event_retention_days,
                maximum_events=maximum_limit_events,
            ),
        )
    from schemii.common.connections.postgres_store import PostgresConnectionRepository
    from schemii.common.ai.credential_store import PostgresAiCredentialStore
    from schemii.common.ai.instance_provider_store import PostgresInstanceAiProviderStore

    cipher = CredentialCipher(read_encryption_key(config.encryption_key_file))
    connection_factory = lanes.ordinary if lanes else ApplicationConnections(config)
    readiness_factory = lanes.readiness if lanes else control_factory(config, "readiness")

    def close_runtime() -> None:
        try:
            connection_factory.close()
        finally:
            readiness_factory.close()

    return MetadataRepositories(
        connections=PostgresConnectionRepository(
            connection_factory,
            cipher,
            max_connections_per_owner=maximum_connections_per_owner,
        ),
        limit_events=PostgresLimitEventRecorder(
            connection_factory,
            retention_days=limit_event_retention_days,
            maximum_events=maximum_limit_events,
        ),
        storage="postgresql",
        serving=member or ServingOwner(config),
        lanes=lanes,
        durable=True,
        readiness_probe=MetadataReadinessProbe(readiness_factory),
        target_policy=lanes.target_policy if lanes else MetadataControlPlaneTargetPolicy.from_dsn(
            config.dsn,
            host_aliases=config.target_host_aliases,
        ),
        connection_factory=connection_factory,
        # The enclosing lease retires only after the last native worker and
        # publication. Its factories must survive until the retirement commits.
        close_runtime=_no_runtime_work if lanes else close_runtime,
        ai_credentials=PostgresAiCredentialStore(
            connection_factory, cipher, inactivity_days=credential_inactivity_days,
            expiration_enabled=credential_expiration_enabled,
        ),
        ai_instance_providers=PostgresInstanceAiProviderStore(connection_factory, cipher),
    )
