"""Snapshot workspace authorization and response delivery through the final frame."""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime
import json
import re
from typing import Annotated, Literal

import anyio
from fastapi import Depends, Query, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.routing import APIRoute
from pydantic import ConfigDict, Field
from starlette.exceptions import HTTPException
from starlette.types import Message, Receive, Scope, Send

from schemii.common.api.errors import ApiProblem
from schemii.common.api.models import ApiModel
from schemii.common.auth.service import COOKIE
from schemii.common.auth.sessions import SessionEndedError
from schemii.common.backends import BackendUnavailableError
from schemii.common.backends.budgets import ReadBudget
from schemii.common.backends.design import (
    DefinitionDesign,
    DefinitionEdit,
    DefinitionError,
)
from schemii.common.backends.files import MAX_ROWS, SnapshotReadError, WorkingError
from schemii.common.connections.file_http import snapshot_problem, working_problem
from schemii.common.connections.operations import TargetBinding
from schemii.common.connections.policy import ConnectionTargetForbiddenError
from schemii.common.connections.store import ConnectionNotFoundError
from schemii.common.errors import MetadataStorageUnavailableError
from schemii.schemii.workspaces.routes import _workspace_conflict
from schemii.schemii.workspaces.snapshot_routes import Service, WorkspaceId
from schemii.schemii.workspaces.snapshot_design import SnapshotDesignState
from schemii.schemii.workspaces.snapshot_models import (
    SnapshotWorkspace,
    SnapshotWorkspaceSummary,
    supports_snapshot_design,
    valid_diagram_binding,
)
from schemii.schemii.workspaces.snapshot_service import (
    Revision,
    SnapshotWorkspaceService,
    _validated_catalog,
)
from schemii.schemii.workspaces.store import (
    WorkspaceConflictError,
    WorkspaceNotFoundError,
    WorkspaceStorageUnavailableError,
)

from .service import DesignService

# These are the only diagnostics crossing from scratch validation to the wire.
_REASONS = frozenset(
    """
    protected_schema virtual_table_uninspected possible_shadow_table
    view_columns_unavailable table_flags_unavailable unresolved_foreign_key
    internal_table internal_object unknown_metadata definition_unavailable
    columns_unavailable table_metadata_unavailable index_metadata_unavailable
    ambiguous_index automatic_index automatic_sequence invalid_definition
    invalid_document invalid_catalog protected_object
    definition_identity unsupported_definition unresolved_dependency unknown_object
    duplicate_edit incomplete_definition object_set_changed identity_mismatch
    unintended_change positional_dependency definition_mismatch recreation_mismatch snapshot_cancelled
    snapshot_timeout snapshot_busy sqlite_unavailable snapshot_limit
    """.split()
)


def public_reason(code: str) -> str:
    return code if code in _REASONS else "invalid_definition"


class DefinitionUpdate(ApiModel):
    model_config = ConfigDict(validate_by_name=False, populate_by_name=False)

    expected_revision: Revision
    source_fingerprint: str = Field(strict=True, pattern="^[0-9a-f]{64}$")
    edits: list[DefinitionEdit] = Field(min_length=1, max_length=MAX_ROWS, repr=False)


class ObjectEligibility(ApiModel):
    ordinal: int
    role: Literal["definition", "auxiliary", "protected"]
    reason: str | None
    editable: bool


class DefinitionView(ApiModel):
    workspace_id: str
    revision: Revision
    updated_at: datetime
    source_fingerprint: str
    saved: bool
    document: dict[str, object] = Field(repr=False)
    eligibility: tuple[ObjectEligibility, ...]
    can_edit: bool
    can_export_sql: bool
    unavailable_reason: str | None
    unavailable_ordinal: int | None


@dataclass(frozen=True)
class DesignDelivery:
    expected: SnapshotWorkspaceSummary = field(repr=False)
    body: str = field(repr=False)
    review: bool = False


def design_view(
    state: SnapshotDesignState,
    document: DefinitionDesign,
    reason: str | None,
    ordinal: int | None = None,
) -> DesignDelivery:
    entries = tuple(
        ObjectEligibility(
            ordinal=entry.ordinal,
            role=entry.role,
            reason=public_reason(entry.reason) if entry.reason is not None else None,
            editable=entry.editable,
        )
        for entry in document.eligibility
    )
    saved = state.workspace
    result = DefinitionView(
        workspace_id=saved.id,
        revision=saved.revision,
        updated_at=saved.updated_at,
        source_fingerprint=saved.fingerprint,
        saved=state.design_json is not None,
        document=json.loads(document.content),
        eligibility=entries,
        can_edit=reason is None and any(item.editable for item in entries),
        can_export_sql=reason is None,
        unavailable_reason=reason,
        unavailable_ordinal=ordinal,
    )
    return DesignDelivery(saved.summary(), result.model_dump_json(by_alias=True))


@dataclass(frozen=True)
class RevisionGuard:
    """Pin an owner, grant and workspace revision through save and final delivery."""

    workspaces: SnapshotWorkspaceService
    workspace_id: str
    session: Callable[[], None] = field(repr=False)
    budget: ReadBudget

    def _authorize(self, binding: TargetBinding) -> None:
        self.budget.check()
        self.workspaces.authorize(binding)
        self.session()
        self.budget.check()

    def confirm_delivery(self, result: DesignDelivery) -> None:
        if result.review:
            with self.workspaces.review_source(result.expected, self.budget):
                self.confirm(result.expected)
        else:
            self.confirm(result.expected)

    def confirm(self, expected: SnapshotWorkspaceSummary) -> None:
        """Check the owner, original grant and shared revision after each wait."""
        self.budget.check()
        current = self.workspaces.store.get_snapshot_summary(
            self.workspaces.actor, self.workspace_id
        )
        if (
            current.id != self.workspace_id
            or current.binding != expected.binding
            or current.fingerprint != expected.fingerprint
        ):
            raise WorkspaceNotFoundError("Snapshot workspace was not found")
        self._authorize(current.binding)
        if current.revision != expected.revision:
            raise WorkspaceConflictError(current.revision)

    def open(
        self,
        revision: int | None = None,
        fingerprint: str | None = None,
    ) -> tuple[SnapshotDesignState, DesignService[DefinitionDesign]]:
        self.budget.check()
        self.session()
        state = self.workspaces.store.get_snapshot_design(
            self.workspaces.actor,
            self.workspace_id,
            authorize=self._authorize,
            check=self.budget.check,
        )
        saved = state.workspace
        if saved.id != self.workspace_id or not valid_diagram_binding(
            self.workspaces.actor, saved.binding
        ):
            raise WorkspaceNotFoundError("Snapshot workspace was not found")
        self.budget.check()
        if not supports_snapshot_design(saved.binding):
            raise ApiProblem(
                422,
                "unsupported_definition",
                "This diagram does not support offline designs.",
            )
        if revision is not None and revision != saved.revision:
            raise WorkspaceConflictError(saved.revision)
        if fingerprint is not None and saved.fingerprint != fingerprint:
            raise WorkspaceConflictError(saved.revision)
        catalog = _validated_catalog(
            saved.binding, saved.catalog_json, saved.fingerprint
        )
        try:
            editor = DesignService.restore(catalog, state.design_json, self.budget)
        except (ValueError, RecursionError, TypeError):
            raise WorkspaceStorageUnavailableError(
                "Invalid saved SQLite design"
            ) from None
        self.confirm(saved.summary())
        return state, editor

    def persist(
        self,
        saved: SnapshotWorkspace,
        desired: DefinitionDesign,
    ) -> DesignDelivery:
        self.confirm(saved.summary())
        encoded = desired.content
        updated = self.workspaces.store.save_snapshot_design(
            self.workspaces.actor,
            self.workspace_id,
            expected_revision=saved.revision,
            binding=saved.binding,
            source_fingerprint=saved.fingerprint,
            design_json=encoded,
            session=self.workspaces.session,
            authorize=self._authorize,
            check=self.budget.check,
        )
        self.budget.check()
        _verify_save(saved, updated, encoded)
        return design_view(updated, desired, None)


def _verify_save(
    saved: SnapshotWorkspace, updated: SnapshotDesignState, encoded: str
) -> None:
    current = updated.workspace
    if (
        current.id != saved.id
        or current.revision != saved.revision + 1
        or current.binding != saved.binding
        or current.fingerprint != saved.fingerprint
        or current.catalog_json != saved.catalog_json
        or current.tables != saved.tables
        or updated.design_json != encoded
    ):
        raise WorkspaceStorageUnavailableError("Invalid SQLite design update")


def _unique(pairs: list[tuple[str, object]]) -> dict[str, object]:
    fields = dict(pairs)
    if len(fields) != len(pairs):
        raise ValueError("Duplicate JSON field")
    return fields


class _DesignRequest(Request):
    async def json(self):
        return json.loads((await self.body()).decode(), object_pairs_hook=_unique)


class DesignRoute(APIRoute):
    """Bound chunked requests before parsing. Never echo arbitrary field names."""

    def get_route_handler(self):
        handler = super().get_route_handler()
        allowed = {field.alias for field in self.dependant.query_params}

        async def validated(request: Request) -> Response:
            remaining = 16 * 1024 * 1024

            async def receive() -> Message:
                nonlocal remaining
                message = await request.receive()
                remaining -= len(message.get("body", b""))
                if remaining < 0:
                    raise HTTPException(422)
                return message

            try:
                params = request.query_params
                if (
                    params.keys() - allowed
                    or len(params.multi_items()) != len(params)
                    or (
                        "expectedRevision" in params
                        and not re.fullmatch(
                            "[1-9][0-9]{0,15}", params["expectedRevision"]
                        )
                    )
                ):
                    raise HTTPException(422)
                budget = ReadBudget.start()
                request.state.design_budget = budget
                with anyio.CancelScope(deadline=budget.deadline):
                    return await handler(_DesignRequest(request.scope, receive))
                raise SnapshotReadError("snapshot_timeout")
            except SnapshotReadError as error:
                raise snapshot_problem(error) from None
            except (RequestValidationError, HTTPException) as error:
                if isinstance(error, HTTPException) and error.status_code not in (
                    400,
                    422,
                ):
                    raise
                if remaining < 0:
                    raise snapshot_problem(
                        SnapshotReadError("snapshot_limit")
                    ) from None
                raise ApiProblem(
                    422, "validation_error", "Invalid SQLite design request."
                ) from None

        return validated


def _guard(
    request: Request, workspace_id: WorkspaceId, workspaces: Service
) -> RevisionGuard:
    auth = request.app.state.auth
    token = request.cookies.get(COOKIE)

    def session() -> None:
        identity = auth.authorize_session(token)
        if identity is None or identity.user["id"] != workspaces.actor:
            raise ApiProblem(401, "snapshot_denied", "Sign in required.")
        if "schemii:access" not in identity.capabilities:
            raise ApiProblem(403, "snapshot_denied", "Schemii access is required.")

    return RevisionGuard(
        workspaces,
        workspace_id,
        session,
        request.state.design_budget,
    )


Guard = Annotated[RevisionGuard, Depends(_guard)]
Expected = Annotated[int, Query(alias="expectedRevision", ge=1, le=2**53 - 1)]


@contextmanager
def _errors() -> Iterator[None]:
    try:
        yield
    except SessionEndedError:
        raise ApiProblem(401, "snapshot_denied", "Sign in required.") from None
    except (
        ConnectionNotFoundError,
        ConnectionTargetForbiddenError,
        WorkspaceNotFoundError,
    ):
        raise ApiProblem(
            404, "workspace_not_found", "Snapshot workspace was not found."
        ) from None
    except WorkspaceConflictError as error:
        raise _workspace_conflict(error) from None
    except WorkingError as error:
        raise working_problem(error) from None
    except BackendUnavailableError as error:
        raise ApiProblem(503, error.code, str(error)) from None
    except SnapshotReadError as error:
        raise snapshot_problem(error) from None
    except DefinitionError as error:
        code = public_reason(error.code)
        if code in {
            "sqlite_unavailable",
            "snapshot_cancelled",
            "snapshot_timeout",
            "snapshot_busy",
        }:
            raise snapshot_problem(SnapshotReadError(code)) from None
        details = {}
        if type(error.ordinal) is int and error.ordinal >= 0:
            details["ordinal"] = error.ordinal
        raise ApiProblem(
            422, code, "The SQLite definition could not be validated.", details=details
        ) from None
    except (ApiProblem, MetadataStorageUnavailableError):
        raise
    except Exception:
        # Native diagnostics may contain source SQL, file paths or private identities.
        raise ApiProblem(
            503,
            "snapshot_unavailable",
            "The SQLite design is unavailable.",
            retryable=True,
        ) from None


class DesignResponse(Response):
    """A disconnect interrupts scratch validation and any stalled transport send."""

    def __init__(
        self,
        guard: RevisionGuard,
        build: Callable[[], DesignDelivery],
        attachment: Literal["json", "sql"] | None = None,
    ) -> None:
        super().__init__()
        self.guard = guard
        self.build = build
        self.attachment = attachment

    def _work(self) -> tuple[DesignDelivery, Response]:
        delivery = self.build()
        self.guard.budget.check()
        headers = {}
        if self.attachment:
            headers["Content-Disposition"] = (
                f'attachment; filename="sqlite-design.{self.attachment}"'
            )
        response = Response(
            delivery.body,
            media_type="application/sql"
            if self.attachment == "sql"
            else "application/json",
            headers=headers,
        )
        return delivery, response

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        budget = self.guard.budget
        delivery = anyio.CancelScope(deadline=budget.deadline)
        started = False
        worker: asyncio.Task

        async def disconnect() -> None:
            try:
                while (await receive())["type"] != "http.disconnect":
                    pass
            except Exception:
                # A failed channel cannot prove the client is still present.
                pass
            budget.cancel.cancel()
            delivery.cancel()

        async def checked_send(message: Message) -> None:
            nonlocal worker, started
            # Awaiting the worker and sending headers can both outlive a grant.
            worker = asyncio.create_task(
                anyio.to_thread.run_sync(self.guard.confirm_delivery, result)
            )
            await asyncio.shield(worker)
            budget.check()
            started = True
            await send(message)

        monitor = asyncio.create_task(disconnect())
        worker = asyncio.create_task(anyio.to_thread.run_sync(self._work))
        try:
            with _errors():
                try:
                    with delivery:
                        result, response = await asyncio.shield(worker)
                        await anyio.lowlevel.checkpoint()
                        budget.check()
                        await response(scope, receive, checked_send)
                    if delivery.cancel_called:
                        budget.check()
                        raise SnapshotReadError("snapshot_timeout")
                except Exception:
                    if started:
                        # Never attempt a second status or send a stale body.
                        raise asyncio.CancelledError from None
                    raise
        finally:
            monitor.cancel()
            if not worker.done() or delivery.cancel_called:
                budget.cancel.cancel()
            # Cancelling an await cannot stop or join a native worker.
            with anyio.CancelScope(shield=True):
                while not worker.done() or not monitor.done():
                    try:
                        await asyncio.wait((worker, monitor))
                    except asyncio.CancelledError:
                        continue
            if not worker.cancelled():
                worker.exception()
            if not monitor.cancelled():
                monitor.result()
