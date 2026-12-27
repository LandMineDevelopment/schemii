"""Schemii-only browsing and single-record corrections on managed SQLite copies."""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from typing import Annotated, Literal

import anyio
from fastapi import APIRouter, Depends, Path, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.routing import APIRoute
from pydantic import UUID4, Field, model_validator
from starlette.exceptions import HTTPException
from starlette.types import Message, Receive, Scope, Send

from schemii.common.api.errors import ApiProblem
from schemii.common.api.models import ApiModel
from schemii.common.auth.service import COOKIE
from schemii.common.auth.sessions import SessionEndedError, WriteSession
from schemii.common.backends import TargetOperation
from schemii.common.backends.adapter import DatabaseSession
from schemii.common.backends.budgets import ReadBudget
from schemii.common.backends.files import SnapshotReadError, WorkingError
from schemii.common.backends.results import BrowseRequest, RowPatch
from schemii.common.backends.working import WorkingWrite
from schemii.common.connections.operations import TargetBinding, TargetChangedError
from schemii.common.connections.store import ConnectionNotFoundError
from schemii.common.metadata import Principal, get_current_principal
from schemii.common.connections.file_http import (
    SnapshotRequestBudget,
    budget_options,
    working_problem,
)

from .snapshot_values import PAGE_LIMIT, Blob, Scalar, format_rows
from .working_service import Outcome, WorkingOutcomes


@contextmanager
def _errors() -> Iterator[None]:
    try:
        yield
    except ApiProblem:
        raise
    except SessionEndedError:
        raise ApiProblem(401, "working_denied", "Sign in again.") from None
    except TargetChangedError:
        raise working_problem(WorkingError("working_stale")) from None
    except ConnectionNotFoundError:
        raise ApiProblem(404, "working_denied", "Working copy not found.") from None
    except WorkingError as error:
        raise working_problem(error) from None
    except SnapshotReadError as error:
        raise working_problem(
            WorkingError(error.code.replace("snapshot_", "working_"))
        ) from None
    except Exception:
        # Keep native messages, identifiers and values out of HTTP and logs.
        raise working_problem(WorkingError("working_unavailable")) from None


class _WorkingRoute(APIRoute):
    """Bound chunked input before parsing. Never echo a submitted field name."""

    def get_route_handler(self):
        handler = super().get_route_handler()

        async def validated(request: Request) -> Response:
            remaining = 512 * 1024  # A 64 KiB row may expand sixfold in JSON.

            async def receive():
                nonlocal remaining
                message = await request.receive()
                remaining -= len(message.get("body", b""))
                if remaining < 0:
                    raise HTTPException(422)
                return message

            try:
                if request.query_params:
                    raise HTTPException(422)
                return await handler(Request(request.scope, receive))
            except (RequestValidationError, HTTPException) as error:
                if isinstance(error, HTTPException) and error.status_code not in (
                    400,
                    422,
                ):
                    raise
                code = "working_limit" if remaining < 0 else "working_invalid"
                raise working_problem(WorkingError(code)) from None

        return validated


class _CheckedResponse(Response):
    """Reauthorize the prepared body, including after a blocked header send."""

    def __init__(self, data: ApiModel, confirm: Callable[[], None]):
        super().__init__(
            data.model_dump_json(by_alias=True, exclude_unset=True),
            media_type="application/json",
        )
        self.confirm = confirm

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        async def checked(message: Message) -> None:
            try:
                with _errors():
                    await anyio.to_thread.run_sync(self.confirm)
            except ApiProblem:
                if message["type"] == "http.response.body":
                    # The status has already been sent. Withhold the stale body.
                    raise asyncio.CancelledError from None
                raise
            await send(message)

        await super().__call__(scope, receive, checked)


router = APIRouter(
    prefix="/working-copies", tags=["schemii-workspaces"], route_class=_WorkingRoute
)
ProfileId = Annotated[str, Path(pattern=r"^work_[0-9a-f]{32}$")]
Name = Annotated[str, Field(min_length=1, max_length=8192, repr=False)]
Digest = Annotated[str, Field(pattern=r"^[0-9a-f]{64}$", repr=False)]


class Binding(ApiModel):
    actor_id: str = Field(min_length=1, max_length=128)
    revision: int = Field(strict=True, ge=1, le=2**31 - 1)


class Browse(Binding):
    table: Name
    offset: int = Field(default=0, ge=0, le=2**31 - 1, strict=True)
    limit: int = Field(default=50, ge=1, le=PAGE_LIMIT, strict=True)


class Key(ApiModel):
    storage_class: Literal["integer"]
    value: str = Field(pattern=r"^(0|-?[1-9][0-9]{0,18})$", repr=False)


class ReadRow(Binding):
    table: Name
    key: Key


class TextValue(ApiModel):
    storage_class: Literal["text"]
    value: str = Field(max_length=65536, repr=False)


class NullValue(ApiModel):
    storage_class: Literal["null"]
    value: None


class Change(ApiModel):
    column: Name
    value: TextValue | Key | NullValue


class Save(ReadRow):
    operation_id: UUID4
    schema_fingerprint: Digest
    row_digest: Digest
    changes: list[Change] = Field(min_length=1, max_length=64, repr=False)

    @model_validator(mode="after")
    def distinct_columns(self) -> Save:
        if len({change.column for change in self.changes}) != len(self.changes):
            raise ValueError("A column may only be changed once.")
        return self


class Status(Binding):
    operation_id: UUID4


class Profile(ApiModel):
    id: str
    name: str
    revision: int
    allow_row_updates: bool


class Copies(ApiModel):
    actor_id: str
    profiles: list[Profile]


class Catalog(ApiModel):
    tables: list[str] = Field(repr=False)
    allow_row_updates: bool


class Preview(Scalar):
    truncated: bool = False


class Page(ApiModel):
    columns: list[str] = Field(repr=False)
    rows: list[list[Preview | Blob]] = Field(repr=False)
    offset: int
    limit: int
    stable_key: bool
    has_more: bool
    allow_row_updates: bool
    key_index: int | None
    read_only_reason: str | None
    row_reasons: list[str | None]


class EditableField(ApiModel):
    kind: Literal["text", "integer"]
    nullable: bool


class Record(ApiModel):
    columns: list[str] = Field(repr=False)
    row: list[Scalar | Blob] = Field(repr=False)
    fields: list[EditableField | None]
    schema_fingerprint: Digest
    row_digest: Digest
    read_only_reason: str | None


class Result(ApiModel):
    operation_id: UUID4
    outcome: Outcome


class _Access:
    def __init__(self, request: Request, principal: Principal, budget: ReadBudget):
        self.actor = principal.user_id
        self.session = WriteSession(request.app.state.auth, request.cookies.get(COOKIE))
        self.copies = request.app.state.services.connections.working
        self.access = request.app.state.services.connections.for_product("schemii")
        self.outcomes: WorkingOutcomes = request.app.state.working_outcomes
        self.budget = budget

    def _options(self, body: Binding) -> dict:
        if body.actor_id != self.actor:
            raise ApiProblem(403, "working_denied", "The signed-in account changed.")
        return dict(
            write_session=self.session, expected_revision=body.revision,
            **budget_options(self.budget),
        )

    def run(
        self,
        connection_id: str,
        body: Binding,
        operation: TargetOperation,
        build: Callable[[DatabaseSession, bool], ApiModel],
    ) -> Response:
        options = self._options(body)
        with (
            _errors(),
            self.access.use_operation(self.actor, connection_id, operation, **options) as target,
            target.adapter.session("main") as session,
        ):
            binding, permissions = target.binding, target.permissions
            data = build(session, permissions.allow_row_updates)

        def confirm() -> None:
            self.access.check_operation(
                self.actor, connection_id, operation, expected=binding,
                expected_permissions=permissions, **options,
            )

        return _CheckedResponse(data, confirm)

    def outcome(self, connection_id: str, body: Save | Status) -> Response:
        # Replays and status remain useful when a file is offline. Only the
        # winner of the durable operation-ID claim may open a live writer.
        options = self._options(body)

        def checked(expected: TargetBinding | None = None) -> TargetBinding:
            return self.access.check_outcome(self.actor, connection_id, expected=expected, **options)

        def update(write: WorkingWrite) -> None:
            assert isinstance(body, Save)
            patch = RowPatch(
                body.table, body.key.value, body.schema_fingerprint, body.row_digest,
                {c.column: (c.value.storage_class, c.value.value) for c in body.changes},
            )
            with (
                self.access.use_operation(
                    self.actor, connection_id, TargetOperation.UPDATE_ROW,
                    expected=binding, write=write, **options,
                ) as target,
                target.adapter.session("main") as session,
            ):
                session.update_row(patch)

        with _errors():
            binding = checked()
            if isinstance(body, Save):
                outcome = self.outcomes.save(
                    binding, body.operation_id, body.model_dump_json().encode(), update,
                )
            else:
                outcome = self.outcomes.status(binding, body.operation_id)
            data = Result(operation_id=body.operation_id, outcome=outcome)

        def confirm() -> None:
            checked(binding)

        return _CheckedResponse(data, confirm)


def _access(
    request: Request,
    budget: SnapshotRequestBudget,
    principal: Principal = Depends(get_current_principal),
) -> _Access:
    if principal.authentication_source != "session" or budget is None:
        raise ApiProblem(403, "working_denied", "A signed-in account is required.")
    return _Access(request, principal, budget)


Access = Annotated[_Access, Depends(_access)]


@router.get("", response_model=Copies)
def list_copies(access: Access) -> Response:
    def granted() -> list[Profile]:
        grants = access.copies.list_granted(
            access.actor, access.session, **budget_options(access.budget)
        )
        return [Profile.model_validate(item, from_attributes=True) for item in grants]

    with _errors():
        copies = Copies(actor_id=access.actor, profiles=granted())

    def confirm() -> None:
        if copies.profiles != granted():
            raise TargetChangedError()
        access.budget.check()

    return _CheckedResponse(copies, confirm)


@router.post("/{connection_id}/catalog", response_model=Catalog)
def catalog(connection_id: ProfileId, body: Binding, access: Access) -> Response:
    def inspect(session: DatabaseSession, editable: bool) -> Catalog:
        tables = session.inspect_catalog().tables
        return Catalog(
            tables=[table.name for table in tables if table.browsable],
            allow_row_updates=editable,
        )

    return access.run(connection_id, body, TargetOperation.INSPECT_CATALOG, inspect)


@router.post("/{connection_id}/browse", response_model=Page)
def browse(connection_id: ProfileId, body: Browse, access: Access) -> Response:
    def read(session: DatabaseSession, editable: bool) -> Page:
        page = session.browse(BrowseRequest(body.table, body.offset, body.limit))
        table = page.table
        columns = [column.name for column in page.result.columns]
        rows = format_rows(page.result, check=access.budget.check)
        for row, lengths in zip(rows, page.truncated, strict=True):
            for cell, length in zip(row, lengths, strict=True):
                if length is not None:
                    cell["truncated"] = True
                    if cell["storage_class"] == "blob":
                        cell["byte_length"] = length
        return Page.model_validate(
            dict(
                columns=columns,
                rows=rows,
                offset=body.offset,
                limit=body.limit,
                stable_key=table.stable_key,
                has_more=page.has_more,
                allow_row_updates=editable,
                key_index=columns.index(table.key)
                if table.key is not None
                else None,
                read_only_reason=table.reason,
                row_reasons=page.row_reasons,
            )
        )

    return access.run(connection_id, body, TargetOperation.BROWSE_ROWS, read)


@router.post("/{connection_id}/row", response_model=Record)
def read_row(connection_id: ProfileId, body: ReadRow, access: Access) -> Response:
    def read(session: DatabaseSession, editable: bool) -> Record:
        record = session.row(body.table, body.key.value)
        (row,) = format_rows(record.result, check=access.budget.check)
        fields = [
            EditableField.model_validate(field, from_attributes=True)
            if field.kind
            else None
            for field in record.fields
        ]
        return Record.model_validate(
            dict(
                columns=[column.name for column in record.result.columns],
                row=row,
                fields=fields,
                schema_fingerprint=record.schema_fingerprint,
                row_digest=record.row_digest,
                read_only_reason=None
                if any(fields)
                else "This row has no editable text or integer values.",
            )
        )

    return access.run(connection_id, body, TargetOperation.UPDATE_ROW, read)


@router.post("/{connection_id}/save", response_model=Result)
def save(connection_id: ProfileId, body: Save, access: Access) -> Response:
    return access.outcome(connection_id, body)


@router.post("/{connection_id}/status", response_model=Result)
def status(connection_id: ProfileId, body: Status, access: Access) -> Response:
    return access.outcome(connection_id, body)
