"""Provisioner-only lifecycle for managed PostgreSQL logins and file profiles."""

from typing import Literal

from fastapi import APIRouter, Depends, Query, Request, Response, status
from pydantic import Field, model_validator

from schemii.common.api.errors import ApiProblem
from schemii.common.api.models import ApiModel
from schemii.common.connections.models import (
    ManagedFileProfile,
    ManagedFileReference,
    ManagedSnapshotProfile,
    ManagedWorkingProfile,
    Password,
    PostgresConnectionCreate,
    PostgresConnectionProfile,
    PostgresConnectionUpdate,
)
from schemii.common.connections.policy import ConnectionTargetForbiddenError
from schemii.common.connections.enrollment import approved_snapshots, approved_working, register
from schemii.common.connections.routes import (
    ConnectionDiscoveryResponse,
    SnapshotListResponse,
    connection_discovery,
    connection_test_result,
    discovery_errors,
)
from schemii.common.connections.store import (
    ConnectionConflictError,
    ConnectionInUseError,
    ConnectionLimitError,
    ConnectionNotFoundError,
)
from schemii.common.connections.file_http import SnapshotRequestBudget, budget_options

from .routes import admin


router = APIRouter(prefix="/api/v1/admin", tags=["administration"])


class SchemiiConnectionCreate(PostgresConnectionCreate):
    password: Password


class SchemiiConnectionList(ApiModel):
    connections: list[PostgresConnectionProfile]


class SnapshotRegistration(ApiModel):
    snapshot_id: str = Field(strict=True, pattern=r"^snapshot_[0-9a-f]{32}$")
    generation: int = Field(strict=True, ge=1, le=2**63 - 1)

    @model_validator(mode="before")
    @classmethod
    def only_reference_fields(cls, data):
        # The shared validation envelope includes unknown field names. Never
        # return a client-supplied location, even when it was used as a key.
        if isinstance(data, dict) and data.keys() - {"snapshotId", "snapshot_id", "generation"}:
            raise ValueError("Only a snapshot ID and generation are accepted")
        return data


class ManagedFileRegistration(ManagedFileReference):
    @model_validator(mode="before")
    @classmethod
    def only_reference_fields(cls, data):
        fields = {"backend", "profileVersion", "profile_version", "resourceId", "resource_id", "generation"}
        if isinstance(data, dict) and data.keys() - fields:
            raise ValueError("Only a registered file reference is accepted")
        return data


class AvailableSnapshot(ApiModel):
    snapshot_id: str
    generation: int
    label: str
    refreshed_at: str
    mode: Literal["read_only"]


class AvailableSnapshotList(ApiModel):
    snapshots: list[AvailableSnapshot]


class WorkingRegistration(ApiModel):
    writable_id: str = Field(strict=True, pattern=r"^writable_[0-9a-f]{32}$")

    @model_validator(mode="before")
    @classmethod
    def only_reference(cls, data):
        if isinstance(data, dict) and data.keys() - {"writableId", "writable_id"}:
            raise ValueError("Only a working copy ID is accepted")
        return data


class AvailableWorking(ApiModel):
    writable_id: str
    label: str


class AvailableWorkingList(ApiModel):
    working_copies: list[AvailableWorking]


class RegisteredWorkingList(ApiModel):
    working_copies: list[ManagedWorkingProfile]


def _connections(request: Request):
    return request.app.state.services.connections


def _audit(request: Request, actor: str, action: str, connection_id: str) -> None:
    with request.app.state.auth.store.transaction(write=True) as state:
        state["audit"].append((actor, action, connection_id))


def _profile(request: Request, connection_id: str) -> PostgresConnectionProfile:
    try:
        return _connections(request).get_schemii_owned(connection_id)
    except ConnectionNotFoundError as error:
        raise ApiProblem(404, "connection_not_found", str(error)) from error


@router.get("/schemii-connections", response_model=SchemiiConnectionList)
def list_schemii_connections(request: Request, actor: str = Depends(admin)):
    """List only Schemii-owned profiles; never enumerate personal credentials."""
    return {"connections": _connections(request).list_schemii_owned()}


@router.get("/schemii-connections/discovery")
def discover_managed_connections(
    request: Request, actor: str = Depends(admin), budget: SnapshotRequestBudget = None,
) -> ConnectionDiscoveryResponse:
    """Review all managed sources, including unavailable registrations for revocation."""
    return connection_discovery(_connections(request).for_product("admin"), actor, budget)


@router.post("/schemii-connections", response_model=PostgresConnectionProfile, status_code=status.HTTP_201_CREATED)
def create_schemii_connection(
    body: SchemiiConnectionCreate, request: Request, actor: str = Depends(admin),
):
    try:
        profile = _connections(request).create_schemii_owned(body)
    except ConnectionTargetForbiddenError as error:
        raise ApiProblem(403, error.code, str(error)) from error
    except ConnectionLimitError as error:
        raise ApiProblem(409, "connection_limit_reached", str(error)) from error
    _audit(request, actor, "schemii_connection.create", profile.id)
    return profile


@router.get("/schemii-connections/{connection_id}", response_model=PostgresConnectionProfile)
def get_schemii_connection(
    connection_id: str, request: Request, actor: str = Depends(admin),
):
    return _profile(request, connection_id)


@router.patch("/schemii-connections/{connection_id}", response_model=PostgresConnectionProfile)
def update_schemii_connection(
    connection_id: str, body: PostgresConnectionUpdate,
    request: Request, actor: str = Depends(admin),
):
    try:
        profile = _connections(request).update_schemii_owned(connection_id, body)
    except ConnectionTargetForbiddenError as error:
        raise ApiProblem(403, error.code, str(error)) from error
    except ConnectionNotFoundError as error:
        raise ApiProblem(404, "connection_not_found", str(error)) from error
    except ConnectionConflictError as error:
        raise ApiProblem(409, "connection_conflict", str(error), details={"currentRevision": error.current_revision}) from error
    except ConnectionInUseError as error:
        raise ApiProblem(409, "connection_target_in_use", str(error), details={"dependencies": error.dependencies}) from error
    _audit(request, actor, "schemii_connection.update", profile.id)
    return profile


@router.post("/schemii-connections/{connection_id}/test")
def test_schemii_connection(
    connection_id: str, request: Request, actor: str = Depends(admin),
    budget: SnapshotRequestBudget = None,
):
    with discovery_errors(), _connections(request).use_managed_test(
        actor, connection_id, **budget_options(budget),
    ) as target:
        return connection_test_result(target)


@router.delete("/schemii-connections/{connection_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_schemii_connection(
    connection_id: str, request: Request,
    expected_revision: int = Query(alias="expectedRevision", ge=1),
    actor: str = Depends(admin),
):
    try:
        _connections(request).delete_schemii_owned(connection_id, expected_revision)
    except ConnectionNotFoundError as error:
        raise ApiProblem(404, "connection_not_found", str(error)) from error
    except ConnectionConflictError as error:
        raise ApiProblem(409, "connection_conflict", str(error), details={"currentRevision": error.current_revision}) from error
    except ConnectionInUseError as error:
        raise ApiProblem(409, "connection_in_use", str(error), details={"dependencies": error.dependencies}) from error
    _audit(request, actor, "schemii_connection.delete", connection_id)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.get("/schemii-snapshots/available", response_model=AvailableSnapshotList)
def available_snapshots(
    request: Request, actor: str = Depends(admin), budget: SnapshotRequestBudget = None,
):
    """Show only public fields of generations validated by the operator registry."""
    with discovery_errors():
        sources = _connections(request)
        available = (list(approved_snapshots(sources.directory, actor)) if sources.directory
                     else sources.snapshots.list_available(actor, **budget_options(budget)))
        return {"snapshots": available}


@router.get("/schemii-snapshots", response_model=SnapshotListResponse)
def managed_snapshots(
    request: Request, actor: str = Depends(admin), budget: SnapshotRequestBudget = None,
):
    """Include retired references so an administrator can revoke and remove them."""
    with discovery_errors():
        profiles = _connections(request).snapshots.list_registered(actor, **budget_options(budget))
        return {"snapshots": profiles}


@router.post(
    "/schemii-snapshots", response_model=ManagedSnapshotProfile | ManagedFileProfile,
    status_code=status.HTTP_201_CREATED,
)
def register_snapshot(
    body: SnapshotRegistration | ManagedFileRegistration, request: Request, actor: str = Depends(admin),
    budget: SnapshotRequestBudget = None,
):
    """Register a whole, read-only dataset using the operator's label."""
    with discovery_errors():
        connections = _connections(request)
        if isinstance(body, ManagedFileRegistration):
            service, resource = connections.managed_files(body.backend), body.resource_id
        else:
            service, resource = connections.snapshots, body.snapshot_id
        try:
            profile = register(request, actor, service, resource, body.generation, budget_options(budget))
        except ConnectionLimitError as error:
            raise ApiProblem(409, "connection_limit_reached", "The managed connection limit has been reached") from error
    _audit(request, actor, "schemii_snapshot.create", profile.id)
    return profile


@router.delete("/schemii-snapshots/{connection_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_snapshot(
    connection_id: str, request: Request,
    expected_revision: int = Query(alias="expectedRevision", ge=1),
    actor: str = Depends(admin),
    budget: SnapshotRequestBudget = None,
):
    """Remove only the saved reference after its grants have been revoked."""
    with discovery_errors():
        connections = _connections(request)
        service = connections.snapshots
        if connection_id.startswith("file_"):
            profile = connections.for_product("admin").get(actor, connection_id)
            service = connections.managed_files(profile.backend)
        try:
            service.delete(actor, connection_id, expected_revision, **budget_options(budget))
        except ConnectionConflictError as error:
            raise ApiProblem(
                409, "connection_conflict", "The snapshot profile changed in another request",
                details={"currentRevision": error.current_revision},
            ) from error
        except ConnectionInUseError as error:
            raise ApiProblem(
                409, "connection_in_use", "Remove the snapshot grants before deleting this profile",
                details={"dependencies": error.dependencies},
            ) from error
    _audit(request, actor, "schemii_snapshot.delete", connection_id)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.get("/schemii-working-copies/available", response_model=AvailableWorkingList)
def available_working_copies(
    request: Request, actor: str = Depends(admin), budget: SnapshotRequestBudget = None,
):
    with discovery_errors():
        sources = _connections(request)
        return {"working_copies": approved_working(sources.directory, actor) if sources.directory
                else sources.working.list_available(actor, **budget_options(budget))}


@router.get("/schemii-working-copies", response_model=RegisteredWorkingList)
def managed_working_copies(
    request: Request, actor: str = Depends(admin), budget: SnapshotRequestBudget = None,
):
    with discovery_errors():
        return {"working_copies": _connections(request).working.list_registered(actor, **budget_options(budget))}


@router.post("/schemii-working-copies", response_model=ManagedWorkingProfile, status_code=status.HTTP_201_CREATED)
def register_working_copy(
    body: WorkingRegistration, request: Request, actor: str = Depends(admin),
    budget: SnapshotRequestBudget = None,
):
    with discovery_errors():
        try:
            profile = register(request, actor, _connections(request).working, body.writable_id,
                               None, budget_options(budget))
        except ConnectionLimitError as error:
            raise ApiProblem(409, "connection_limit_reached", "The managed connection limit has been reached") from error
    _audit(request, actor, "schemii_working_copy.create", profile.id)
    return profile


@router.delete("/schemii-working-copies/{connection_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_working_copy(
    connection_id: str, request: Request,
    expected_revision: int = Query(alias="expectedRevision", ge=1),
    actor: str = Depends(admin), budget: SnapshotRequestBudget = None,
):
    """Remove only an unused registration, including after offline retirement."""
    with discovery_errors():
        try:
            _connections(request).working.delete(actor, connection_id, expected_revision, **budget_options(budget))
        except ConnectionConflictError as error:
            raise ApiProblem(
                409, "connection_conflict", "The working copy profile changed in another request",
                details={"currentRevision": error.current_revision},
            ) from error
        except ConnectionInUseError as error:
            raise ApiProblem(
                409, "connection_in_use", "Remove the grants before deleting this working copy profile",
                details={"dependencies": error.dependencies},
            ) from error
    _audit(request, actor, "schemii_working_copy.delete", connection_id)
    return Response(status_code=status.HTTP_204_NO_CONTENT)
