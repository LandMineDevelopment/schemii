"""Owner-scoped diagrams for granted SQLite snapshots and working copies."""

from collections.abc import Callable, Iterator
from contextlib import contextmanager
from typing import Annotated, TypeVar

import anyio
from fastapi import APIRouter, Depends, Path, Query, Request, Response
from pydantic import Field, model_validator

from schemii.common.api.errors import ApiProblem
from schemii.common.api.models import ApiModel
from schemii.common.auth.service import COOKIE
from schemii.common.auth.sessions import WriteSession
from schemii.common.backends.budgets import ReadBudget
from schemii.common.connections.models import (
    ManagedSnapshotProfile, ManagedWorkingProfile, is_working_id,
)
from schemii.common.connections.routes import discovery_errors
from schemii.common.metadata.models import Principal, get_current_principal

from .routes import _workspace_conflict, _workspace_limit, _workspace_not_found
from .snapshot_models import SnapshotLayoutUpdate
from .snapshot_service import (
    Generation,
    Revision,
    SnapshotComparison,
    SnapshotDiagram,
    SnapshotInventory,
    SnapshotWorkspaceService,
)
from .store import (
    SnapshotLayoutError,
    WorkspaceConflictError,
    WorkspaceLimitError,
    WorkspaceNotFoundError,
)


router = APIRouter(prefix="/snapshot-workspaces", tags=["schemii-workspaces"])
WorkspaceId = Annotated[str, Path(pattern=r"^sw_[0-9a-f]{32}$")]


class OpenSnapshot(ApiModel):
    connection_id: str = Field(strict=True, pattern=r"^(?:sqlite|work)_[0-9a-f]{32}$")
    expected_connection_revision: Revision
    generation: Generation | None = None

    @model_validator(mode="after")
    def valid_generation(self) -> "OpenSnapshot":
        if (self.generation is None) != is_working_id(self.connection_id) or (
            self.generation is not None and int(self.generation) > 2**63 - 1
        ):
            raise ValueError("Invalid snapshot generation")
        return self

    @model_validator(mode="before")
    @classmethod
    def reference_only(cls, data):
        # The shared validation handler reports unknown keys. A submitted path
        # or native definition must remain private even when used as a key.
        if isinstance(data, dict) and data.keys() - {
            "connectionId",
            "expectedConnectionRevision",
            "generation",
        }:
            raise ValueError("Only the snapshot profile reference is accepted")
        return data


class DiagramLayout(SnapshotLayoutUpdate):
    expected_revision: Revision

    @model_validator(mode="before")
    @classmethod
    def positions_only(cls, data):
        if isinstance(data, dict):
            positions = data.get("tables")
            if data.keys() - {"expectedRevision", "tables"} or (
                isinstance(positions, list)
                and any(
                    isinstance(item, dict) and item.keys() - {"name", "x", "y"}
                    for item in positions
                )
            ):
                raise ValueError("Only table positions and a revision are accepted")
        return data


def _service(
    request: Request, principal: Principal = Depends(get_current_principal)
) -> SnapshotWorkspaceService:
    if principal.authentication_source != "session":
        raise ApiProblem(403, "snapshot_denied", "A Schemii account is required.")
    services = request.app.state.services
    return SnapshotWorkspaceService(
        principal.user_id,
        services.workspaces,
        services.connections.for_product("schemii"),
        WriteSession(request.app.state.auth, request.cookies.get(COOKIE)),
    )


Service = Annotated[SnapshotWorkspaceService, Depends(_service)]


@contextmanager
def _errors() -> Iterator[None]:
    with discovery_errors():
        try:
            yield
        except WorkspaceNotFoundError as error:
            raise _workspace_not_found(error) from error
        except WorkspaceConflictError as error:
            raise _workspace_conflict(error) from error
        except WorkspaceLimitError as error:
            raise _workspace_limit(error) from error
        except SnapshotLayoutError as error:
            raise ApiProblem(422, "invalid_snapshot_layout", str(error)) from error


_Result = TypeVar("_Result")


async def _live(request: Request, work: Callable[[ReadBudget], _Result]) -> _Result:
    """Include thread admission in the deadline. Join the worker on disconnect."""
    budget = ReadBudget.start()
    failure = None
    finished = False

    async def disconnect() -> None:
        try:
            while (await request.receive())["type"] != "http.disconnect":
                pass
        finally:
            if not finished:
                budget.cancel.cancel()

    async with anyio.create_task_group() as group:
        group.start_soon(disconnect)
        try:
            result = await anyio.to_thread.run_sync(work, budget)
            finished = True
        except Exception as error:
            # Preserve the original domain error outside the task group's
            # exception aggregation so discovery_errors can map it normally.
            failure = error
        finally:
            group.cancel_scope.cancel()
    if failure is not None:
        raise failure
    budget.check()
    return result


@router.get("")
def list_snapshot_workspaces(
    request: Request, service: Service, saved_only: bool = Query(False, alias="savedOnly")
) -> SnapshotInventory:
    """List live profile choices and the owner's saved diagrams."""
    with _errors():
        backends = request.app.state.services.connections.backends
        return service.inventory(
            enabled=backends.enabled(ManagedSnapshotProfile) or backends.enabled(ManagedWorkingProfile),
            saved_only=saved_only,
        )


@router.post("", response_model=SnapshotDiagram)
async def open_snapshot_workspace(
    body: OpenSnapshot, request: Request, service: Service
) -> Response:
    """Inspect the exact source and keep its immutable catalog once."""
    with _errors():
        document = await _live(
            request,
            lambda budget: service.open(
                body.connection_id,
                body.expected_connection_revision,
                int(body.generation) if body.generation is not None else None,
                budget,
            ),
        )
        return Response(document, media_type="application/json")


@router.get("/{workspace_id}", response_model=SnapshotDiagram)
def get_snapshot_workspace(workspace_id: WorkspaceId, service: Service) -> Response:
    """Open a saved diagram without requiring the live file."""
    with _errors():
        return Response(service.get(workspace_id), media_type="application/json")


@router.get("/{workspace_id}/comparison", response_model_exclude_none=True)
async def compare_snapshot_workspace(
    workspace_id: WorkspaceId, request: Request, service: Service
) -> SnapshotComparison:
    """Compare against the original binding without changing the saved source."""
    with _errors():
        return await _live(
            request, lambda budget: service.compare(workspace_id, budget)
        )


@router.put("/{workspace_id}/layout", response_model=SnapshotDiagram)
def update_snapshot_layout(
    workspace_id: WorkspaceId, body: DiagramLayout, service: Service
) -> Response:
    """Replace presentation coordinates for existing saved tables and views."""
    with _errors():
        return Response(
            service.layout(workspace_id, body), media_type="application/json"
        )


@router.delete("/{workspace_id}", status_code=204)
def delete_snapshot_workspace(
    workspace_id: WorkspaceId,
    service: Service,
    expected_revision: int = Query(alias="expectedRevision", ge=1, le=2**53 - 1),
) -> Response:
    """Allow explicit owner removal even after the grant is revoked."""
    with _errors():
        service.store.delete_snapshot(service.actor, workspace_id, expected_revision)
        return Response(status_code=204)
