"""Propagate one request deadline and disconnect signal to snapshot workers."""

import asyncio
from collections.abc import AsyncIterator
from typing import Annotated, Any

import anyio
from fastapi import Depends, Request

from schemii.common.api.errors import ApiProblem
from schemii.common.connections.snapshots import is_snapshot_id

from .errors import SnapshotError
from .reader import ReadBudget, SnapshotReadError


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


async def snapshot_budget(request: Request) -> AsyncIterator[ReadBudget | None]:
    """Watch after body parsing, while FastAPI owns the synchronous worker."""
    connection_id = request.path_params.get("connection_id")
    if connection_id is not None and not is_snapshot_id(connection_id):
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
