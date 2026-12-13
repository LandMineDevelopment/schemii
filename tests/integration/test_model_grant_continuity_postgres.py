"""A model write must see authority changes committed during its profile lock wait."""

from concurrent.futures import ThreadPoolExecutor, TimeoutError
from contextlib import contextmanager
from threading import Event
from uuid import uuid4

import pytest

from schemii.common.auth.service import AuthService
from schemii.common.connections.models import SCHEMII_CONNECTION_OWNER_ID as POOL
from schemii.common.connections.operations import TargetOperation
from schemii.common.connections.service import ConnectionService
from schemii.schemoo.models import ModelCreate
from schemii.schemoo.store import ModelNotFoundError, PostgresModelRepository


@pytest.mark.parametrize(
    "change", ["split_roles", "revoke_grant", "disable_private_author"]
)
def test_creation_rechecks_after_waiting_for_profile(postgres_metadata, change):
    factory = postgres_metadata.connection_factory
    actor = postgres_metadata.owner_id
    owner = actor if change == "disable_private_author" else POOL
    profile = "pg_" + uuid4().hex
    role, other = uuid4().hex, uuid4().hex
    with factory() as db:
        db.execute(
            "INSERT INTO metadata.users(id,display_name) VALUES (%s,'Author')", (actor,)
        )
        db.execute(
            "INSERT INTO metadata.auth_accounts(user_id,username,password_hash) VALUES (%s,%s,'unused')",
            (actor, actor),
        )
        for key in (role, other):
            db.execute(
                """INSERT INTO metadata.auth_roles VALUES (%s,%s,'["schemoo:access"]')""",
                (key, key),
            )
            db.execute(
                "INSERT INTO metadata.auth_user_roles VALUES (%s,%s)", (actor, key)
            )
        db.execute(
            """INSERT INTO metadata.postgres_connections
               (id,owner_id,ownership,name,host,port,database_name,username,ssl_mode,connect_timeout)
               VALUES (%s,%s,%s,'People','db',5432,'sales','reader','require',5)""",
            (profile, owner, "user" if owner == actor else "schemii"),
        )
        if owner == POOL:
            db.execute(
                "INSERT INTO metadata.auth_role_connections VALUES (%s,%s,%s,true)",
                (role, profile, owner),
            )

    try:
        connections = ConnectionService(postgres_metadata.repositories.connections, ())
        connections.set_authority(
            AuthService(factory, enabled=True, setup_token="unused")
        )
        access = connections.for_product("schemoo")
        body = ModelCreate(
            name="People", connection_id=profile, database="sales", namespace="public"
        )

        def check_source():
            return access.check_operation(actor, profile, TargetOperation.MODEL_READ)

        def save(store):
            return store.create(
                actor,
                body,
                connection_owner_id=owner,
                check_source=check_source,
                require_account=access.requires_account,
            )

        repository = PostgresModelRepository(factory)
        first = save(repository)
        started = Event()
        checkouts = []

        @contextmanager
        def writer():
            with factory() as connection:
                checkouts.append(connection)
                started.set()
                yield connection

        with ThreadPoolExecutor(max_workers=1) as worker:
            with factory() as blocker:
                blocker.execute(
                    "SELECT id FROM metadata.postgres_connections WHERE id=%s AND owner_id=%s FOR UPDATE",
                    (profile, owner),
                )
                pending = worker.submit(save, PostgresModelRepository(writer))
                assert started.wait(5)
                with pytest.raises(TimeoutError):
                    pending.result(timeout=0.2)
                if change == "split_roles":
                    # The other role still confers product access, but has no grant.
                    blocker.execute(
                        "UPDATE metadata.auth_roles SET capabilities='[]' WHERE id=%s",
                        (role,),
                    )
                elif change == "revoke_grant":
                    blocker.execute(
                        "UPDATE metadata.auth_role_connections SET allow_authoring=false WHERE role_id=%s",
                        (role,),
                    )
                else:
                    blocker.execute(
                        "UPDATE metadata.auth_accounts SET disabled=true WHERE user_id=%s",
                        (actor,),
                    )
            with pytest.raises(ModelNotFoundError):
                pending.result(timeout=5)
        assert len(checkouts) == 1
        assert [model.id for model in repository.list(actor)] == [first.id]
    finally:
        with factory() as db:
            db.execute("DELETE FROM schemoo.models WHERE owner_id=%s", (actor,))
            db.execute(
                "DELETE FROM metadata.auth_roles WHERE id IN (%s,%s)", (role, other)
            )
            db.execute("DELETE FROM metadata.auth_accounts WHERE user_id=%s", (actor,))
            db.execute(
                "DELETE FROM metadata.postgres_connections WHERE id=%s AND owner_id=%s",
                (profile, owner),
            )
