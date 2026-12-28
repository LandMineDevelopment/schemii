"""Additional database authority for assistant actions and data delivery."""

from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import asdict
from hashlib import sha256
import json
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from _typeshed import DataclassInstance

from schemii.common.api.errors import ApiProblem
from schemii.common.auth.sessions import WriteSession
from schemii.common.backends import BackendUnavailableError
from schemii.common.connections.models import is_file_id, is_working_id
from schemii.common.connections.operations import (
    TargetBinding,
    TargetChangedError,
    TargetOperation,
)
from schemii.common.connections.policy import ConnectionTargetForbiddenError
from schemii.common.connections.routes import (
    ConnectionNamespaceListResponse,
    discovery_errors,
    namespace_result,
)
from schemii.common.connections.service import ProductConnectionAccess
from schemii.common.connections.store import ConnectionNotFoundError


# Active only for the signed-in Schemii request or its explicit background task.
# Shared provider administration and unscoped inventories never inherit a grant.
assistant_session: ContextVar[WriteSession | None] = ContextVar("assistant_session", default=None)


def needs_working_session(product, key):
    return product == "schemii" and is_working_id(key)


def ai_file_grants(auth, actor, product, profiles):
    """Only grant-bearing picker results can enter a file assistant inventory."""
    if not auth or not auth.enabled or not any(is_file_id(p.id) for p in profiles):
        return {}
    return {g["connection_id"]: g for _, g in auth.authoring_grants(actor, product)
            if g.get("allow_ai") is True and is_file_id(g["connection_id"])
            and not needs_working_session(product, g["connection_id"])}


def assistant_grants(auth, actor, product, profiles):
    """Capture a whole initial inventory with the same fences as profile_query."""
    if not auth or not auth.enabled or not profiles:
        return {}
    private = [p for p in profiles if p.ownership == "user"]
    grants: dict[str, dict] = {}
    if private:
        capabilities = ("schemer:access", "schemer:author") if product == "schemer" else (f"{product}:access",)
        revision = auth.capability_revision(actor, capabilities)
        if revision is not None:
            grants.update((p.id, {"grant_revision": revision}) for p in private)
    if len(private) < len(profiles):
        for _, grant in auth.authoring_grants(actor, product):
            key = grant["connection_id"]
            if not is_file_id(key) or (grant.get("allow_ai") and not needs_working_session(product, key)):
                grants.setdefault(key, grant)
    return grants


def supports_assistant(connections, actor, product, profile, *, grant=None) -> bool:
    """Filter an already grant-scoped inventory, including detached admin snapshots."""
    if needs_working_session(product, profile.id):
        return False
    try:
        connections.check_profile_operation(
            actor, product, profile, TargetOperation.AI_READ, grant=grant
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
        if isinstance(access, ProductConnectionAccess):
            options = {}
            if needs_working_session(access.product, connection_id):
                options["write_session"] = assistant_session.get()
            return access.check_operation(
                actor, connection_id, TargetOperation.AI_READ, expected=expected, also=operations, **options
            )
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
    *,
    check_sources=None,
    also=(),
    expected_permissions=None,
):
    """Recheck assistant authority after waiting for the target and before disclosure."""
    actor, key = binding.actor_id, binding.identity.profile_id

    # Keep file checks on the original role and permit. A second file
    # validation inside the provider's callback would need a nested reader.
    joint = isinstance(access, ProductConnectionAccess) and is_file_id(key)
    options = {"also": (TargetOperation.AI_READ, *also)} if joint else {}

    if joint and needs_working_session(binding.product, key):
        options.update(write_session=assistant_session.get(), expected_permissions=expected_permissions)

    def check_access():
        if not joint:
            check_target(access, actor, key, operation, *also, expected=binding)
        if check_sources is not None:
            check_sources()

    with discovery_errors():
        with access.use_operation(
            actor, key, operation, expected=binding, check_access=check_access, **options
        ) as target:
            check_access()
            yield target
        if joint:
            check_target(access, actor, key, operation, *also, expected=binding)
        check_access()


def list_namespaces(
    access, binding: TargetBinding, *, check_sources=None
) -> ConnectionNamespaceListResponse:
    with use_probe(
        access,
        binding,
        TargetOperation.LIST_NAMESPACES,
        check_sources=check_sources,
    ) as target:
        return namespace_result(target)


def fingerprint(binding: "DataclassInstance") -> str:
    """Only an opaque comparison value may enter a durable review document."""
    return sha256(
        json.dumps(asdict(binding), sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()
