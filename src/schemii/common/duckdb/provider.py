"""Offline DuckDB codec and optional managed read-only runtime."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from functools import partial
from hashlib import sha256
import logging
import os
from typing import TYPE_CHECKING

from schemii.common.backends import BackendUnavailableError
from schemii.common.backends.files import SnapshotReadError
from schemii.common.backends.placement import Locality, PlacementPolicy, SessionTrait
from schemii.common.backends.registry import Registration
from schemii.common.connections.models import ManagedFileProfile, ResolvedManagedFile

from . import DATABASE
from .adapter import OPERATIONS, DuckDBAdapter
from .dialect import DuckDBDialect
from .storage import DuckFiles, identity_for

if TYPE_CHECKING:
    from pydantic import BaseModel

    from schemii.common.admin_config import AdminConfig
    from schemii.common.connections.operations import OperationScope


MANAGED_FILE_VERSIONS = (1,)


def dialect(version: int) -> DuckDBDialect:
    if type(version) is not int or version != 1:
        raise BackendUnavailableError()
    return DuckDBDialect()


@contextmanager
def _open(
    files: DuckFiles,
    target: BaseModel,
    scope: OperationScope,
) -> Iterator[DuckDBAdapter]:
    if type(target) is not ResolvedManagedFile:
        raise BackendUnavailableError()
    adapter = DuckDBAdapter(target, files, scope)
    adapter.confirm()
    yield adapter
    adapter.confirm()


def _proof(target: BaseModel) -> bytes:
    # These two fields already bind physical stamp and complete bytes. A
    # different copy of the same file cannot attest this publication.
    if type(target) is not ResolvedManagedFile:
        raise BackendUnavailableError()
    return sha256(f"{target.resource_id}:{target.generation}".encode()).digest()


def register(config: AdminConfig, *, serving: bool) -> tuple[Registration, ...]:
    # Keep saved profiles identifiable after retirement. Only a verified
    # launcher mount can enable the runtime or trigger a native driver import.
    files = None
    expected = os.environ.get("SCHEMII_DUCKDB_BINDING")
    try:
        DATABASE.lstat()
        files = DuckFiles()
    except FileNotFoundError:
        pass
    except (SnapshotReadError, OSError) as error:
        code = (
            error.code
            if isinstance(error, SnapshotReadError)
            else "snapshot_unavailable"
        )
        logging.getLogger(__name__).warning("DuckDB mount disabled (%s)", code)
    if expected is not None and (files is None or files.publication != expected):
        raise BackendUnavailableError()
    return (
        Registration(
            backend="duckdb",
            profile_type=ManagedFileProfile,
            resolved_type=ResolvedManagedFile,
            profile_version=1,
            namespace=DuckDBDialect.namespace,
            mode="read_only",
            placement=PlacementPolicy(
                Locality.IMMUTABLE,
                OPERATIONS,
                frozenset({SessionTrait.RETAINED, SessionTrait.PINNED_REPORT}),
            ),
            identity_for=identity_for,
            immutable_proof=_proof,
            open=partial(_open, files) if files is not None else None,
            files=files,
        ),
    )
