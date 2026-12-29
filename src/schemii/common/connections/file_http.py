"""Propagate one request deadline and disconnect signal to managed-file workers."""

import asyncio
from collections.abc import AsyncIterator
from typing import Annotated, Any

import anyio
from fastapi import Depends, Request

from schemii.common.api.errors import ApiProblem
from schemii.common.backends.budgets import ReadBudget
from schemii.common.backends.files import (
    RebuildBlocker,
    SnapshotError,
    SnapshotReadError,
    WorkingError,
)
from schemii.common.connections.models import is_file_id

_SNAPSHOT_ERRORS = {
    "sqlite_unavailable": (503, "SQLite is unavailable on this installation."),
    "snapshot_unavailable": (503, "The snapshot is unavailable."),
    "snapshot_invalid": (422, "The snapshot did not pass validation."),
    "snapshot_stale": (409, "The snapshot changed. Register the current generation."),
    "snapshot_limit": (422, "The snapshot exceeds a configured limit."),
    "snapshot_denied": (403, "The snapshot operation is not allowed."),
    "snapshot_busy": (503, "The snapshot is busy. Try again shortly."),
    "snapshot_cancelled": (409, "The snapshot operation was cancelled."),
    "snapshot_timeout": (504, "The snapshot operation timed out."),
}


def snapshot_problem(error: SnapshotError | SnapshotReadError) -> ApiProblem:
    status, message = _SNAPSHOT_ERRORS[error.code]
    return ApiProblem(
        status,
        error.code,
        message,
        retryable=error.code in {"snapshot_busy", "snapshot_timeout"},
    )


_WORKING_ERRORS = {
    "working_unavailable": (503, "This SQLite working copy is unavailable."),
    "working_backup_required": (
        409,
        "Ask an administrator to provide a verified backup of the current working copy, then review again.",
    ),
    "working_stale": (409, "The working copy or row changed. Reload before editing."),
    "working_quarantined": (
        409,
        "This diagram is locked to protect an unresolved change. "
        "Ask an administrator to check the working copy and arrange recovery.",
    ),
    "working_invalid": (
        422,
        "The working copy or requested change did not pass validation.",
    ),
    "working_limit": (422, "The working copy operation exceeds a configured limit."),
    "working_denied": (403, "This working copy operation is not allowed."),
    "working_busy": (503, "The working copy is busy. Try again shortly."),
    "working_cancelled": (409, "The working copy operation was cancelled."),
    "working_timeout": (504, "The working copy operation timed out."),
    "working_rolled_back": (409, "The change was rolled back."),
    "working_uncertain": (
        503,
        "Check the operation status before making any more changes.",
    ),
}


def working_problem(error: WorkingError) -> ApiProblem:
    status, message = _WORKING_ERRORS[error.code]
    details = {}
    if error.code == "working_denied" and isinstance(error.rebuild, RebuildBlocker):
        details["rebuild"] = error.rebuild.value
    return ApiProblem(
        status,
        error.code,
        message,
        retryable=error.code == "working_busy",
        details=details,
    )


async def snapshot_budget(request: Request) -> AsyncIterator[ReadBudget | None]:
    """Watch after body parsing, while FastAPI owns the synchronous worker."""
    connection_id = request.path_params.get("connection_id")
    if connection_id is not None and not is_file_id(connection_id):
        yield None
        return

    try:
        budget = ReadBudget.start()
    except SnapshotReadError as error:
        raise snapshot_problem(error) from error

    async def listen():
        try:
            while (await request.receive())["type"] != "http.disconnect":
                continue
        finally:
            budget.cancel.cancel()

    # The assistant derives public inputs from the two shared discovery
    # signatures. Those endpoints use a decorator dependency and request state.
    request.state.snapshot_budget = budget
    listener = asyncio.create_task(listen())
    try:
        yield budget
    finally:
        del request.state.snapshot_budget
        listener.cancel()
        with anyio.CancelScope(shield=True):
            await asyncio.wait({listener})
        if not listener.cancelled():
            listener.result()


SnapshotRequestBudget = Annotated[ReadBudget | None, Depends(snapshot_budget)]


def budget_options(budget: ReadBudget | None) -> dict[str, Any]:
    return dict(deadline=budget.deadline, cancel=budget.cancel) if budget else {}
