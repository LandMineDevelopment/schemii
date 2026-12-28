"""Open independent metadata clients and the shared read target for owner checks."""

import asyncio
from contextlib import closing, contextmanager
from pathlib import Path
from types import SimpleNamespace


@contextmanager
def repository(env):
    from schemii.common.admin_config import AdminConfig
    from schemii.common.backends.registry import BackendRegistry
    from schemii.common.connections.service import ConnectionService
    from schemii.common.metadata import create_metadata_repositories

    with (
        closing(
            create_metadata_repositories(env, limit_event_retention_days=1)
        ) as metadata,
        closing(BackendRegistry.from_config(AdminConfig())) as backends,
    ):
        assert metadata.durable
        connections = ConnectionService(
            metadata.connections,
            (),
            backends=backends,
            target_policy=metadata.target_policy,
        )
        yield SimpleNamespace(metadata=metadata, connections=connections, env=env)


def refuse_serving(state, packages):
    from schemii.common.metadata.serving import AlreadyServing

    async def compete():
        try:
            async with state.metadata.serving.admit(packages):
                raise AssertionError("second serving owner admitted")
        except AlreadyServing:
            assert not state.metadata.serving.live

    asyncio.run(compete())


def capacity(state, requested):
    with state.metadata.connection_factory() as db:
        row = db.execute("""
            SELECT current_database() AS db, inet_server_port() AS port,
                   current_setting('max_connections')::int
                     - current_setting('superuser_reserved_connections')::int AS slots
        """).fetchone()
        assert (row["db"], row["port"]) == ("claims", 55432)
        # Bound this disposable run by the actual metadata service, never a product limit.
        if requested > row["slots"]:
            raise ValueError("fixture capacity")


def seed(state, owner="owner_fixture"):
    from schemii.common.connections.models import PostgresConnectionCreate

    _, reader = Path("/run/logins").read_text().splitlines()
    profile = PostgresConnectionCreate(
        name="Owners",
        host="127.0.0.1",
        database="conformance",
        username="reader",
        ssl_mode="disable",
        password=reader,
    )
    return state.connections.create(owner, profile).id


def read_target(state, profile):
    from schemii.common.backends import TargetOperation
    from schemii.common.backends.results import Statement

    access = state.connections.for_product("schemii")
    with (
        access.use_operation(
            "owner_fixture", profile, TargetOperation.CONSOLE_READ
        ) as target,
        target.adapter.session("public") as session,
    ):
        (result,) = session.execute((Statement("SELECT id FROM notes ORDER BY id"),))
        assert result.rows == ((1,), (2,), (3,))
