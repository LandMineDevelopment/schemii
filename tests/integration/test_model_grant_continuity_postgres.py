"""A model write must see authority changes committed during its profile lock wait."""

from concurrent.futures import ThreadPoolExecutor, TimeoutError
from contextlib import contextmanager
from threading import Event
from types import SimpleNamespace
from unittest.mock import Mock
from uuid import uuid4

import pytest

from schemii.common.api.errors import ApiProblem
from schemii.common.auth.service import AuthService
from schemii.common.connections.models import SCHEMII_CONNECTION_OWNER_ID as POOL
from schemii.common.connections.operations import TargetOperation
from schemii.common.connections.service import ConnectionService
from schemii.common.metadata.factory import create_metadata_repositories
from schemii.common.postgres.models import PostgresColumn
from schemii.schemoo import ai_tools
from schemii.schemoo.catalog import ModelCatalogs
from schemii.schemoo.models import ModelCreate
from schemii.schemoo.store import ModelNotFoundError, PostgresModelRepository
from tests.integration.test_metadata_runtime_limits import MIGRATION_PACKAGES


@contextmanager
def author(postgres_metadata, owner):
    factory = postgres_metadata.connection_factory
    actor = postgres_metadata.owner_id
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
        yield profile, role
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


@pytest.mark.parametrize(
    "change", ["split_roles", "revoke_grant", "disable_private_author"]
)
def test_creation_rechecks_after_waiting_for_profile(postgres_metadata, change):
    factory = postgres_metadata.connection_factory
    actor = postgres_metadata.owner_id
    owner = actor if change == "disable_private_author" else POOL
    with author(postgres_metadata, owner) as (profile, role):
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


@pytest.mark.parametrize("managed", [False, True])
def test_assistant_edits_recheck_after_model_wait_on_one_checkout(
    postgres_metadata, managed, monkeypatch
):
    actor = postgres_metadata.owner_id
    owner = POOL if managed else actor
    metadata = create_metadata_repositories(
        dict(postgres_metadata.environment, SCHEMII_METADATA_MAXIMUM_CONNECTIONS="1"),
        migration_packages=MIGRATION_PACKAGES,
    )
    try:
        with author(postgres_metadata, owner) as (profile, role):
            factory = metadata.connection_factory
            connections = ConnectionService(
                metadata.connections, (), target_policy=metadata.target_policy
            )
            connections.set_authority(
                AuthService(factory, enabled=True, setup_token="unused")
            )
            models = PostgresModelRepository(factory)
            services = SimpleNamespace(
                connections=connections,
                models=models,
                model_catalogs=ModelCatalogs(),
                postgres=Mock(),
            )
            column = PostgresColumn(
                name="id", ordinal=1, data_type="integer", nullable=False
            )
            live = SimpleNamespace(
                tables=[SimpleNamespace(name="people", columns=[column])],
                relationships=[],
                fingerprint="native",
            )
            services.postgres.introspect.return_value = live
            services.postgres.introspect_readable.return_value = (
                live,
                {("people", "id")},
            )
            rules = {
                "root": "people",
                "nodes": [{"id": "people", "table": "people", "label": "People"}],
            }
            created = ai_tools.execute_action(
                services,
                actor,
                None,
                {
                    "operation": "create_model",
                    "args": {
                        "connectionId": profile,
                        "namespace": "public",
                        "name": "People",
                        "definition": rules,
                    },
                },
            )
            model_id = created["id"]

            def run(operation, **args):
                action = {"operation": operation, "args": args}
                binding = ai_tools.target_binding(
                    services, actor, model_id, None, action
                )
                return ai_tools.execute_action(
                    services, actor, model_id, action, expected=binding
                )

            run("patch_model", name="Edited", expectedRevision=1)
            run("create_preview", name="First", explore={})
            copy = run(
                "duplicate_model",
                name="Copy",
                expectedRevision=2,
                expectedLayoutRevision=1,
                expectedExploreRevision=1,
            )
            assert len(models.list_previews(actor, copy["id"])) == 1
            before = models.get(actor, model_id)
            assert before.revision == 2 and before.catalog_fingerprint == "native"

            waiting = Event()
            row = models._row

            def wait_for_model(*args, lock=False):
                if lock:
                    assert factory.admission_snapshot().active == 1
                    waiting.set()
                return row(*args, lock=lock)

            monkeypatch.setattr(models, "_row", wait_for_model)
            with ThreadPoolExecutor(max_workers=1) as worker:
                with postgres_metadata.connection_factory() as peer:
                    peer.execute(
                        "SELECT id FROM schemoo.models WHERE owner_id=%s AND id=%s FOR UPDATE",
                        (actor, model_id),
                    )
                    pending = worker.submit(
                        run,
                        "update_model",
                        name="Rejected",
                        definition=rules,
                        expectedRevision=2,
                    )
                    assert waiting.wait(5)
                    with pytest.raises(TimeoutError):
                        pending.result(timeout=0.2)
                    if managed:
                        # The other role still permits Schemoo but has no authoring grant.
                        peer.execute(
                            "UPDATE metadata.auth_roles SET capabilities='[]' WHERE id=%s",
                            (role,),
                        )
                    else:
                        peer.execute(
                            "UPDATE metadata.auth_accounts SET disabled=true WHERE user_id=%s",
                            (actor,),
                        )
                with pytest.raises(ApiProblem) as denied:
                    pending.result(timeout=5)
            assert denied.value.code == "model_source_not_found"
            assert models.get(actor, model_id) == before
            state = factory.admission_snapshot()
            assert state.peak_active == 1 and state.active == state.rejected == 0
    finally:
        metadata.close()
