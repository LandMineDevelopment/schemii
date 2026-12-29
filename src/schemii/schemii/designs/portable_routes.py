"""Review an uploaded design without saving, then confirm one fresh local workspace."""

from __future__ import annotations

import hashlib
import json
import secrets
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.routing import APIRoute
from pydantic import ConfigDict, Field, field_validator
from starlette.exceptions import HTTPException

from schemii.common.api.errors import ApiProblem
from schemii.common.api.models import ApiModel
from schemii.common.auth.service import COOKIE
from schemii.common.auth.sessions import SessionEndedError, WriteSession
from schemii.common.metadata.models import Principal, get_current_principal
from schemii.schemii.workspaces.models import SchemiiWorkspace, WorkspaceCreateRecord, WorkspaceName
from schemii.schemii.workspaces.routes import _workspace_limit
from schemii.schemii.workspaces.store import (
    WorkspaceAlreadyCreatedError,
    WorkspaceDesignBootstrap,
    WorkspaceLimitError,
    WorkspaceMutationGuard,
    WorkspaceRepository,
)

from .importer import initial_layout, object_counts
from .portable import (
    MAX_FILE_BYTES,
    PortableHeader,
    decode_json,
    fresh_content,
    load_document,
)

ReviewDigest = Annotated[str, Field(pattern=r"^[0-9a-f]{96}$")]


class _Upload(Request):
    async def stream(self):
        # JSON.stringify can double the size of the file text by escaping it.
        remaining = MAX_FILE_BYTES * 2 + 2048
        async for chunk in super().stream():
            remaining -= len(chunk)
            if remaining < 0:
                raise HTTPException(413)
            yield chunk

    async def json(self):
        return decode_json((await self.body()).decode(), wrapper=True)


class _UploadRoute(APIRoute):
    def get_route_handler(self):
        handler = super().get_route_handler()

        async def bounded(request: Request) -> Response:
            try:
                if request.query_params:
                    raise HTTPException(422)
                return await handler(_Upload(request.scope, request.receive))
            except (HTTPException, RequestValidationError) as error:
                if isinstance(error, HTTPException):
                    if error.status_code == 413:
                        raise ApiProblem(
                            413, "design_file_limit", "Choose a file up to 4 MiB."
                        ) from None
                    if error.status_code not in (400, 422):
                        raise
                raise ApiProblem(
                    422,
                    "invalid_design_request",
                    "Check the file, the new name (1–128 characters) and the review confirmation.",
                ) from None

        return bounded


router = APIRouter(prefix="/workspaces/design-import", route_class=_UploadRoute)


class ReviewFile(ApiModel):
    model_config = ConfigDict(strict=True, validate_by_name=False, populate_by_name=False)
    content: str = Field(min_length=1, repr=False)
    name: WorkspaceName | None = None

    @field_validator("name", mode="before")
    @classmethod
    def trim(cls, value: object) -> object:
        return value.strip() if isinstance(value, str) else value


class FileReview(PortableHeader):
    counts: dict[str, int]
    review_digest: ReviewDigest


class ConfirmFile(ReviewFile):
    name: WorkspaceName
    review_digest: ReviewDigest
    confirm: bool = Field(strict=True)

    @field_validator("confirm")
    @classmethod
    def explicit(cls, value: bool) -> bool:
        if not value:
            raise ValueError("Confirmation is required")
        return value


def _review_digest(owner: str, name: str, text: str, nonce: str) -> str:
    # Bind the exact file bytes and the fresh destination. No workspace is
    # reserved by a read-only preview, and a new preview may import a second copy.
    scope = ["new-detached-design", owner, name, hashlib.sha256(text.encode()).hexdigest(), nonce]
    return nonce + hashlib.sha256(json.dumps(scope).encode()).hexdigest()


@router.post("/review")
def review_file(
    body: ReviewFile, principal: Principal = Depends(get_current_principal)
) -> FileReview:
    """Check the complete file offline. Cancelling needs no server cleanup."""
    document, content = load_document(body.content)
    name = body.name or document.name
    return FileReview(
        name=name,
        format_version=document.format_version,
        design_revision=document.design_revision,
        dialect=document.dialect,
        warnings=document.warnings,
        fingerprint=document.fingerprint,
        counts=object_counts(content),
        review_digest=_review_digest(principal.user_id, name, body.content, secrets.token_hex(16)),
    )


def _write_guard(request: Request, owner: str) -> WorkspaceMutationGuard | None:
    auth = getattr(request.app.state, "auth", None)
    if auth is None or not auth.enabled:
        return None
    token = request.cookies.get(COOKIE)

    def authorize(cursor: Any) -> None:
        if cursor is None:
            identity = auth.authorize_session(token)
            if (
                identity
                and identity.user["id"] == owner
                and "schemii:access" in identity.capabilities
            ):
                return
        elif auth.lock_capability(cursor, owner, "schemii:access"):
            WriteSession(auth, token).require_on_cursor(cursor, owner, pin=True)
            return
        raise SessionEndedError()

    return WorkspaceMutationGuard(None, authorize)


@router.post("/confirm", status_code=201)
def confirm_file(
    body: ConfirmFile,
    request: Request,
    principal: Principal = Depends(get_current_principal),
) -> SchemiiWorkspace:
    """Revalidate and atomically insert a detached initial revision."""
    owner = principal.user_id
    document, content = load_document(body.content)
    digest = _review_digest(owner, body.name, body.content, body.review_digest[:32])
    if digest != body.review_digest:
        raise ApiProblem(
            409,
            "design_review_changed",
            "The file or destination changed. Review the design again.",
        )
    fresh = fresh_content(content)
    workspaces: WorkspaceRepository = request.app.state.services.workspaces
    try:
        return workspaces.create(
            owner,
            WorkspaceCreateRecord(
                name=body.name,
                reviewed_id=f"ws_{digest[-32:]}",
                portable_warnings=document.warnings,
            ),
            bootstrap=WorkspaceDesignBootstrap(content=fresh, layout=initial_layout(fresh)),
            guard=_write_guard(request, owner),
        )
    except WorkspaceAlreadyCreatedError:
        raise ApiProblem(
            409,
            "design_already_imported",
            "This review has already been used. Refresh your workspaces or review another copy.",
        ) from None
    except WorkspaceLimitError as error:
        raise _workspace_limit(error) from error
    except SessionEndedError:
        raise ApiProblem(
            403, "design_import_denied", "Sign in and review your access again."
        ) from None
