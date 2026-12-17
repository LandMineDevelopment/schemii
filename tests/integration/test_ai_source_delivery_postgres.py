"""Check the final assistant disclosure using one real metadata checkout."""

import pytest

from schemii.common.connections.models import PostgresConnectionCreate
from schemii.common.connections.operations import TargetOperation
from schemii.schemii.ai.source_decision import current_targets
from tests.integration.test_metadata_target_checks_postgres import _writer


@pytest.mark.parametrize("loss", ["grant", "revision", "split_role", "disabled"])
def test_assistant_delivery_checks_only_disclosed_profiles_together(
    postgres_metadata, monkeypatch, loss
):
    actor = postgres_metadata.owner_id
    with _writer(postgres_metadata, True) as (service, managed, role, factory):
        access = service._connections
        connections = access._connections
        private = connections.create(
            actor,
            PostgresConnectionCreate(
                name="Personal",
                host="application-postgres",
                database="demo",
                username="reader",
            ),
        )
        try:
            primary, peer = (
                access.check_operation(actor, profile.id, TargetOperation.AI_READ)
                for profile in (managed, private)
            )
            store = connections._auth.store
            query = store.query
            selections = []

            def read(sql, parameters):
                assert factory.admission_snapshot().active == 0
                assert "postgres_connection_credentials" not in sql
                selections.append(set(parameters["ids"]))
                return query(sql, parameters)

            monkeypatch.setattr(store, "query", read)

            def decision():
                before = factory.admission_snapshot()
                visible = current_targets(connections, actor, [primary, peer, peer])
                after = factory.admission_snapshot()
                assert after.active == 0 and after.peak_active == 1
                assert after.admitted == before.admitted + 1
                assert after.rejected == before.rejected == 0
                return set(visible)

            assert decision() == {primary, peer}
            with factory() as db:
                if loss == "grant":
                    db.execute(
                        "UPDATE metadata.auth_role_connections SET allow_authoring=false WHERE role_id=%s",
                        (role,),
                    )
                elif loss == "revision":
                    db.execute(
                        "UPDATE metadata.postgres_connections SET revision=revision+1 WHERE owner_id=%s AND id=%s",
                        (managed.owner_id, managed.id),
                    )
                elif loss == "split_role":
                    # A separate membership still allows private authoring.
                    db.execute(
                        "UPDATE metadata.auth_roles SET capabilities='[]' WHERE id=%s",
                        (role,),
                    )
                else:
                    db.execute(
                        "UPDATE metadata.auth_accounts SET disabled=true WHERE user_id=%s",
                        (actor,),
                    )
            assert decision() == (set() if loss == "disabled" else {peer})
            assert selections == [{managed.id, private.id}] * 2
        finally:
            with factory() as db:
                db.execute(
                    "DELETE FROM metadata.postgres_connections WHERE owner_id=%s AND id=%s",
                    (actor, private.id),
                )
