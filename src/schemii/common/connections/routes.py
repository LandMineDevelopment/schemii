"""PostgreSQL profile management and authorized target discovery."""

from collections.abc import Iterator
from contextlib import contextmanager
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response, status
from pydantic import Field

from schemii.common.api.errors import ApiProblem
from schemii.common.api.models import ApiModel
from schemii.common.api.targets import target_api_problem
from schemii.common.auth.service import COOKIE
from schemii.common.auth.sessions import SessionEndedError, WriteSession
from schemii.common.backends import BackendUnavailableError
from schemii.common.backends.budgets import ReadBudget
from schemii.common.backends.errors import GatewayError
from schemii.common.backends.files import SnapshotError, SnapshotReadError, WorkingError
from schemii.common.metadata.limit_events import LimitEventNotice
from schemii.common.metadata.models import Principal, get_current_principal

from .file_http import (
    SnapshotRequestBudget,
    budget_options,
    snapshot_budget,
    snapshot_problem,
    working_problem,
)
from .models import (
    ConnectionDescription,
    ConnectionId,
    ConnectionProfile,
    ConnectionResponse,
    ManagedSnapshotProfile,
    PostgresConnectionCreate,
    PostgresConnectionProfile,
    PostgresConnectionUpdate,
    is_working_id,
)
from .operations import AuthorizedTarget, TargetChangedError, TargetOperation
from .policy import ConnectionTargetForbiddenError
from .service import ConnectionInUseError, ConnectionService, ProductConnectionAccess
from .store import (
    ConnectionConflictError,
    ConnectionLimitError,
    ConnectionNotFoundError,
    WriteCheck,
)


class MutationPrincipal(Principal):
    """Only trusted adapters can supply a check for the metadata writer."""

    authorize: WriteCheck = Field(exclude=True, repr=False)


class ConnectionDiscoveryResponse(ApiModel):
    """Authorized database choices and recovery actions for the current actor."""

    actor_id: str
    connections: list[ConnectionDescription]


class ConnectionListResponse(ApiModel):
    """Visible, credential-free workspace connection profiles."""

    connections: list[ConnectionResponse]


class SnapshotListResponse(ApiModel):
    """Managed snapshot profiles visible to the caller."""

    snapshots: list[ManagedSnapshotProfile]


class ConnectionTestResponse(ApiModel):
    """Verified target identity returned by a connection test."""

    ok: bool
    database: str
    server_version: str


class NamespaceSummary(ApiModel):
    """One namespace visible through the selected role."""

    name: Annotated[str, Field(min_length=1, max_length=63)]
    system: bool


class ConnectionNamespaceListResponse(ApiModel):
    """Bounded namespaces read from one exact connection revision."""

    connection_id: ConnectionId
    connection_revision: Annotated[int, Field(strict=True, ge=1)]
    namespaces: list[NamespaceSummary] = Field(max_length=10_000)


class ConnectionDeletionDependency(ApiModel):
    """One exact product resource retaining the selected connection."""

    provider: Annotated[str, Field(min_length=1, max_length=128)]
    kind: Annotated[str, Field(min_length=1, max_length=64)]
    resource_id: Annotated[str, Field(min_length=1, max_length=128)]
    resource_revision: Annotated[int, Field(strict=True, ge=1)]
    name: Annotated[str, Field(min_length=1, max_length=128)]
    target: str | None = Field(default=None, max_length=255)
    deletion_blocked: bool
    blocking_reason: str | None = Field(default=None, max_length=1024)


class ConnectionDeletionImpactResponse(ApiModel):
    """Current owner-scoped resources preventing connection deletion."""

    connection_id: str = Field(pattern=r"^pg_[0-9a-f]{32}$")
    connection_revision: Annotated[int, Field(strict=True, ge=1)]
    can_delete: bool
    dependencies: list[ConnectionDeletionDependency] = Field(max_length=10_000)
    fingerprint: str = Field(pattern=r"^[0-9a-f]{64}$")


router = APIRouter(prefix="/api/v1/connections", tags=["connections"])


def _service(request: Request) -> ConnectionService:
    return request.app.state.services.connections


def _product_service(request: Request, product: Literal["schemii", "schemoo", "schemer"]) -> ProductConnectionAccess:
    return _service(request).for_product(product)


def _probe_options(request: Request, principal: Principal, connection_id: str) -> dict:
    options = budget_options(getattr(request.state, "snapshot_budget", None))
    if is_working_id(connection_id) and principal.authentication_source == "session":
        options["write_session"] = WriteSession(request.app.state.auth, request.cookies.get(COOKIE))
    return options


def connection_test_result(target: AuthorizedTarget) -> ConnectionTestResponse:
    """Return only the public probe fields for either authorized test route."""
    result = target.adapter.test_connection()
    return ConnectionTestResponse(
        ok=result.ok, database=result.database, server_version=result.server_version,
    )


def namespace_result(target: AuthorizedTarget) -> ConnectionNamespaceListResponse:
    namespaces = target.adapter.list_namespaces()
    return ConnectionNamespaceListResponse(
        connection_id=target.binding.identity.profile_id,
        connection_revision=target.binding.identity.revision,
        namespaces=[
            NamespaceSummary(name=item.name, system=item.system)
            for item in namespaces
        ],
    )


def _not_found(error: ConnectionNotFoundError) -> ApiProblem:
    return ApiProblem(404, "connection_not_found", str(error))


def _forbidden_target(error: ConnectionTargetForbiddenError) -> ApiProblem:
    return ApiProblem(403, error.code, str(error))


@contextmanager
def discovery_errors(*, for_grant: bool = False) -> Iterator[None]:
    """Preserve non-disclosing errors on probes, registration and grants."""
    try:
        yield
    except SessionEndedError:
        raise ApiProblem(401, "working_denied", "Sign in again.") from None
    except WorkingError as error:
        raise working_problem(error) from error
    except (SnapshotError, SnapshotReadError) as error:
        raise snapshot_problem(error) from error
    except BackendUnavailableError as error:
        raise ApiProblem(503, error.code, str(error)) from error
    except TargetChangedError as error:
        raise ApiProblem(409, error.code, str(error)) from error
    except ConnectionTargetForbiddenError as error:
        raise _forbidden_target(error) from error
    except ConnectionNotFoundError as error:
        if for_grant:
            raise HTTPException(422, "The selected database connection is unavailable") from error
        raise _not_found(error) from error
    except GatewayError as error:
        raise target_api_problem(error) from error


@router.get("", response_model=ConnectionListResponse)
def list_connections(
    request: Request,
    product: Literal["schemii", "schemoo", "schemer"] = Query("schemii"),
    principal: Principal = Depends(get_current_principal),
) -> ConnectionListResponse:
    """List the caller's visible connection profiles without credentials."""

    with discovery_errors():
        profiles = _product_service(request, product).list(principal.user_id)
        return ConnectionListResponse.model_validate({"connections": profiles})


def connection_discovery(
    access: ProductConnectionAccess, actor: str, budget: ReadBudget | None,
) -> ConnectionDiscoveryResponse:
    with discovery_errors():
        descriptions = access.describe(actor, **budget_options(budget))
        return ConnectionDiscoveryResponse(actor_id=actor, connections=descriptions)


@router.get("/discovery")
def discover_connections(
    request: Request,
    product: Literal["schemii", "schemoo", "schemer"] = Query("schemii"),
    principal: Principal = Depends(get_current_principal),
    budget: SnapshotRequestBudget = None,
) -> ConnectionDiscoveryResponse:
    """List the actor's authorized sources, including unavailable saved references."""
    return connection_discovery(_product_service(request, product), principal.user_id, budget)


@router.post("", response_model=PostgresConnectionProfile, status_code=status.HTTP_201_CREATED)
def create_connection(
    body: PostgresConnectionCreate,
    request: Request,
    principal: Principal = Depends(get_current_principal),
) -> PostgresConnectionProfile:
    """Validate and retain a new owner-scoped PostgreSQL connection profile."""

    try:
        with discovery_errors():
            return _service(request).create(
                principal.user_id, body,
                authorize=principal.authorize if isinstance(principal, MutationPrincipal) else None,
            )
    except ConnectionLimitError as error:
        raise ApiProblem(
            409,
            "connection_limit_reached",
            f"This user already has {error.limit} saved connections. Delete an unused connection or ask the administrator to raise resources.maximum_connections_per_user.",
            details={"resource": "saved_connections", "limitName": "resources.maximum_connections_per_user", "limit": error.limit, "observed": error.limit},
            limit_event=LimitEventNotice(
                resource="saved_connections",
                limit_name="resources.maximum_connections_per_user",
                configured_limit=error.limit,
                observed_value=error.limit,
            ),
        ) from error


@router.get("/snapshots", response_model=SnapshotListResponse)
def list_granted_snapshots(
    request: Request,
    product: Literal["schemii"] = Query("schemii"),
    principal: Principal = Depends(get_current_principal),
    budget: SnapshotRequestBudget = None,
) -> SnapshotListResponse:
    """List only the snapshots granted for this actor's Schemii access."""
    with discovery_errors():
        profiles = _product_service(request, product).list(principal.user_id)
        if budget is not None:
            budget.check()
        return SnapshotListResponse(
            snapshots=[p for p in profiles if isinstance(p, ManagedSnapshotProfile)]
        )


@router.get("/{connection_id}", response_model=ConnectionResponse)
def get_connection(
    connection_id: str,
    request: Request,
    product: Literal["schemii", "schemoo", "schemer"] = Query("schemii"),
    principal: Principal = Depends(get_current_principal),
) -> ConnectionProfile:
    """Return one owner-scoped connection without exposing its credential."""

    with discovery_errors():
        return _product_service(request, product).get(principal.user_id, connection_id)


@router.patch("/{connection_id}", response_model=PostgresConnectionProfile)
def update_connection(
    connection_id: str,
    body: PostgresConnectionUpdate,
    request: Request,
    principal: Principal = Depends(get_current_principal),
) -> PostgresConnectionProfile:
    """Apply an optimistic revision-checked update to connection metadata."""

    try:
        with discovery_errors():
            return _service(request).update(
                principal.user_id, connection_id, body,
                authorize=principal.authorize if isinstance(principal, MutationPrincipal) else None,
            )
    except ConnectionConflictError as error:
        raise ApiProblem(
            409,
            "connection_conflict",
            str(error),
            details={"currentRevision": error.current_revision},
        ) from error
    except ConnectionInUseError as error:
        raise ApiProblem(
            409,
            "connection_target_in_use",
            "Host, port, database, and username cannot change while this connection has saved database workspaces",
            details={"dependencies": error.dependencies},
        ) from error


@router.post(
    "/{connection_id}/test", response_model=ConnectionTestResponse,
    dependencies=[Depends(snapshot_budget)],
)
def test_connection(
    connection_id: str,
    request: Request,
    product: Literal["schemii", "schemoo", "schemer"] = Query("schemii"),
    principal: Principal = Depends(get_current_principal),
) -> ConnectionTestResponse:
    """Verify the exact target under the caller's current grant."""

    with discovery_errors(), _product_service(request, product).use_operation(
        principal.user_id, connection_id, TargetOperation.TEST_CONNECTION,
        **_probe_options(request, principal, connection_id),
    ) as target:
        return connection_test_result(target)


@router.get(
    "/{connection_id}/namespaces",
    response_model=ConnectionNamespaceListResponse,
    dependencies=[Depends(snapshot_budget)],
)
def list_connection_namespaces(
    connection_id: str,
    request: Request,
    product: Literal["schemii", "schemoo", "schemer"] = Query("schemii"),
    principal: Principal = Depends(get_current_principal),
) -> ConnectionNamespaceListResponse:
    """List bounded namespaces visible to an owner-scoped connection."""

    with discovery_errors(), _product_service(request, product).use_operation(
        principal.user_id, connection_id, TargetOperation.LIST_NAMESPACES,
        **_probe_options(request, principal, connection_id),
    ) as target:
        return namespace_result(target)


@router.get(
    "/{connection_id}/deletion-impact",
    response_model=ConnectionDeletionImpactResponse,
)
def get_connection_deletion_impact(
    connection_id: str,
    request: Request,
    principal: Principal = Depends(get_current_principal),
) -> ConnectionDeletionImpactResponse:
    """Preview exact product dependencies before a revision-checked deletion."""

    try:
        impact = _service(request).deletion_impact(
            principal.user_id,
            connection_id,
        )
    except ConnectionNotFoundError as error:
        raise _not_found(error) from error
    return ConnectionDeletionImpactResponse(
        connection_id=impact.connection_id,
        connection_revision=impact.connection_revision,
        can_delete=not impact.dependencies,
        dependencies=[
            ConnectionDeletionDependency(
                provider=item.provider,
                kind=item.kind,
                resource_id=item.resource_id,
                resource_revision=item.revision,
                name=item.name,
                target=item.target,
                deletion_blocked=item.deletion_blocked,
                blocking_reason=item.blocking_reason,
            )
            for item in impact.dependencies
        ],
        fingerprint=impact.fingerprint,
    )


@router.delete("/{connection_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_connection(
    connection_id: str,
    request: Request,
    expected_revision: int = Query(alias="expectedRevision", ge=1),
    principal: Principal = Depends(get_current_principal),
) -> Response:
    """Delete an unused connection when its expected revision still matches."""

    try:
        with discovery_errors():
            _service(request).delete(
                principal.user_id, connection_id, expected_revision,
                authorize=principal.authorize if isinstance(principal, MutationPrincipal) else None,
            )
    except ConnectionInUseError as error:
        raise ApiProblem(
            409,
            "connection_in_use",
            str(error),
            details={"dependencies": error.dependencies},
        ) from error
    except ConnectionConflictError as error:
        raise ApiProblem(
            409,
            "connection_conflict",
            str(error),
            details={"currentRevision": error.current_revision},
        ) from error
    return Response(status_code=status.HTTP_204_NO_CONTENT)
