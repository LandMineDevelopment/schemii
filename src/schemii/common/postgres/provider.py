"""Audited PostgreSQL registration. Offline dialect selection never opens a target."""

from collections.abc import Iterator
from contextlib import contextmanager

from pydantic import BaseModel

from schemii.common.admin_config import AdminConfig
from schemii.common.backends import BackendUnavailableError
from schemii.common.backends.placement import Locality, PlacementPolicy, SessionTrait
from schemii.common.backends.registry import Registration
from schemii.common.connections.models import (
    PostgresConnectionProfile,
    ResolvedPostgresConnection,
)
from schemii.common.connections.operations import OperationScope

from .adapter import PostgresAdapter, identity_for
from .admission import PostgresRuntime
from .dialect import PostgresDialect
from .inspection import build_developer_database_document

MANAGED_FILE_VERSIONS: tuple[int, ...] = ()


def dialect(version: int) -> PostgresDialect:
    if type(version) is not int or version != PostgresDialect.version:
        raise BackendUnavailableError()
    return PostgresAdapter.dialect


def register(config: AdminConfig, *, serving: bool) -> tuple[Registration, ...]:
    runtime = PostgresRuntime(config)

    @contextmanager
    def open_target(
        target: BaseModel, scope: OperationScope
    ) -> Iterator[PostgresAdapter]:
        if type(target) is not ResolvedPostgresConnection:
            raise BackendUnavailableError()
        yield PostgresAdapter(target, scope, runtime)

    return (
        Registration(
            backend=PostgresDialect.engine,
            profile_type=PostgresConnectionProfile,
            resolved_type=ResolvedPostgresConnection,
            profile_version=1,
            placement=PlacementPolicy(
                Locality.NETWORK,
                PostgresAdapter.operations,
                frozenset(
                    {
                        SessionTrait.RETAINED,
                        SessionTrait.PINNED_REPORT,
                        SessionTrait.RAW,
                        SessionTrait.COPY,
                        SessionTrait.SQL_BATCH,
                        SessionTrait.DDL,
                    }
                ),
            ),
            identity_for=identity_for,
            open=open_target,
            close=runtime.close,
            diagnostics=build_developer_database_document,
            observation_snapshot=runtime.observation_snapshot,
            register_retained_connection_reclaimer=runtime.register_retained_connection_reclaimer,
        ),
    )
