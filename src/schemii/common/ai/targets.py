"""Additional database authority for assistant actions and data delivery."""

from contextlib import contextmanager
from dataclasses import asdict
from hashlib import sha256
import json

from schemii.common.api.errors import ApiProblem
from schemii.common.backends import BackendUnavailableError
from schemii.common.connections.operations import (
    TargetBinding,
    TargetChangedError,
    TargetOperation,
)
from schemii.common.connections.policy import ConnectionTargetForbiddenError
from schemii.common.connections.routes import (
    ConnectionNamespaceListResponse,
    PostgresNamespaceSummary,
    discovery_errors,
)
from schemii.common.connections.store import ConnectionNotFoundError


def supports_assistant(connections, actor, product, profile) -> bool:
    """Filter an already grant-scoped inventory, including detached admin snapshots."""
    try:
        connections.check_profile_operation(
            actor, product, profile, TargetOperation.AI_READ
        )
    except (
        ConnectionNotFoundError,
        ConnectionTargetForbiddenError,
        BackendUnavailableError,
    ):
        return False
    return True


def check_target(
    access, actor, connection_id, *operations, expected=None
) -> TargetBinding:
    """Keep the caller's specialized access and intersect it with assistant access."""
    with discovery_errors():
        binding = access.check_operation(
            actor, connection_id, TargetOperation.AI_READ, expected=expected
        )
        for operation in operations:
            access.check_operation(actor, connection_id, operation, expected=binding)
        return binding


def check_source(access, actor, source, *operations, expected=None) -> TargetBinding:
    """A private profile with a matching ID cannot replace a saved managed source."""
    if not source.connection_id:
        raise ApiProblem(
            409, "ai_target_required", "Select a database before using this action."
        )
    binding = check_target(
        access, actor, source.connection_id, *operations, expected=expected
    )
    with discovery_errors():
        if (source.connection_owner_id or actor) != binding.identity.owner_id:
            raise TargetChangedError()
        if source.database != access.get(actor, source.connection_id).database:
            raise TargetChangedError()
    return binding


@contextmanager
def use_probe(
    access,
    binding: TargetBinding,
    operation: TargetOperation,
    gateway,
    *,
    check_sources=None,
):
    """Recheck assistant authority after waiting for the target and before disclosure."""
    actor, key = binding.actor_id, binding.identity.profile_id

    def check_access():
        check_target(access, actor, key, expected=binding)
        if check_sources is not None:
            check_sources()

    with discovery_errors():
        with access.use_operation(
            actor, key, operation, gateway, expected=binding, check_access=check_access
        ) as target:
            check_access()
            yield target
        check_target(access, actor, key, operation, expected=binding)
        if check_sources is not None:
            check_sources()


def list_namespaces(
    access, binding: TargetBinding, gateway, *, check_sources=None
) -> ConnectionNamespaceListResponse:
    with use_probe(
        access,
        binding,
        TargetOperation.LIST_NAMESPACES,
        gateway,
        check_sources=check_sources,
    ) as target:
        names = target.backend.list_namespaces()
    return ConnectionNamespaceListResponse(
        connection_id=binding.identity.profile_id,
        connection_revision=binding.identity.revision,
        namespaces=[
            PostgresNamespaceSummary(name=item.name, system=item.system)
            for item in names
        ],
    )


def fingerprint(binding: TargetBinding) -> str:
    """Only an opaque comparison value may enter a durable review document."""
    return sha256(
        json.dumps(asdict(binding), sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()
