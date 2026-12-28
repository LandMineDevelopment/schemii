"""Attach a public opaque handle to the exact native lease at acquisition."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Any
from uuid import UUID

from schemii.common.errors import MetadataCapacityError


@dataclass(frozen=True)
class _Handle:
    kind: str
    resource: str
    workspace: str | None
    actor: str
    binding_revision: int
    grant_revision: int
    console: str | None


_current: ContextVar[_Handle | None] = ContextVar("retained_handle", default=None)


@contextmanager
def retaining(
    kind: str,
    resource: str,
    workspace: str | None,
    binding: Any,
    permissions: Any = None,
    *,
    console: str | None = None,
) -> Iterator[None]:
    revision = getattr(
        permissions if permissions is not None else binding, "grant_revision", 0
    )
    token = _current.set(
        _Handle(
            kind,
            resource,
            workspace,
            binding.actor_id,
            binding.identity.revision,
            revision,
            console,
        )
    )
    try:
        yield
    finally:
        _current.reset(token)


def publish(cursor: Any, actor: str | None, generation: UUID) -> None:
    handle = _current.get()
    if handle is None:
        return
    if handle.actor != actor:
        raise PermissionError
    cursor.execute(
        """
        INSERT INTO metadata.retained_handles
           (generation,actor,kind,resource_id,workspace_id,binding_revision,grant_revision,console_id)
        VALUES (%s,%s,%s,%s,%s,%s,%s,%s) ON CONFLICT DO NOTHING
    """,
        (
            generation,
            actor,
            handle.kind,
            handle.resource,
            handle.workspace,
            handle.binding_revision,
            handle.grant_revision,
            handle.console,
        ),
    )
    if cursor.rowcount != 1:
        raise MetadataCapacityError("This resource is already retained.")
