"""Runtime routes shared by all product APIs."""

from typing import Literal

from fastapi import APIRouter, Depends, Request, Response, status

from schemii.common.errors import MetadataCapacityError, MetadataStorageUnavailableError

from schemii.common.metadata.models import Principal, get_current_principal

from .models import ApiModel


router = APIRouter(prefix="/api/v1", tags=["runtime"])


class SessionResponse(ApiModel):
    """Identity and persistence characteristics of the active local session."""

    user_id: str
    authentication_source: str
    ephemeral: bool


class ReadinessResponse(ApiModel):
    """Readiness and storage mode reported by this Schemii process."""

    ready: bool
    metadata: str
    persistence: str
    reason: (
        Literal[
            "starting",
            "draining",
            "owner_lost",
            "ingress_unavailable",
            "metadata_busy",
            "metadata_unavailable",
        ]
        | None
    ) = None


@router.get("/session", response_model=SessionResponse)
def session(
    request: Request,
    principal: Principal = Depends(get_current_principal),
) -> SessionResponse:
    """Describe the owner identity used to scope requests in this process."""

    return SessionResponse(
        user_id=principal.user_id,
        authentication_source=principal.authentication_source,
        ephemeral=not request.app.state.services.metadata.durable,
    )


async def _routing_ready(request: Request) -> bool:
    ingress = getattr(request.app.state, "owner_ingress", None)
    try:
        return ingress is None or bool(await ingress.addresses())
    except MetadataStorageUnavailableError:
        return False


@router.get(
    "/readiness",
    response_model=ReadinessResponse,
    response_model_exclude_none=True,
    responses={
        status.HTTP_503_SERVICE_UNAVAILABLE: {
            "model": ReadinessResponse,
            "description": "Metadata dependency is unavailable",
        }
    },
)
def readiness(
    request: Request, response: Response, routing: bool = Depends(_routing_ready)
) -> ReadinessResponse:
    """Report whether this process can currently serve API requests."""

    state = request.app.state
    metadata = state.services.metadata
    result = ReadinessResponse(
        ready=True,
        metadata=metadata.storage,
        persistence="durable" if metadata.durable else "memory",
    )
    try:
        metadata.check_readiness()
    except MetadataCapacityError:
        result.reason = "metadata_busy"
    except MetadataStorageUnavailableError:
        result.reason = "metadata_unavailable"
    # Ownership can change while the dependency check is in flight.
    if not metadata.serving.live:
        result.reason = "owner_lost"
    elif not state.accepting or (
        getattr(metadata, "member", None) and not metadata.member.accepting
    ):
        result.reason = "draining"
    elif not routing:
        result.reason = "ingress_unavailable"
    if result.reason:
        result.ready = False
        response.status_code = status.HTTP_503_SERVICE_UNAVAILABLE
        response.headers["Retry-After"] = "1"
    return result
