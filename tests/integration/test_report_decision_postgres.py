"""One current metadata row per shared dashboard check."""

from contextlib import contextmanager, nullcontext
from hashlib import sha256
from types import SimpleNamespace
from uuid import uuid4

import pytest

from schemii.common.api.errors import ApiProblem
from schemii.common.auth.store import AuthStore
from schemii.common.connections.models import SCHEMII_CONNECTION_OWNER_ID as POOL
from schemii.common.connections.service import ConnectionService
from schemii.common.connections.store import InMemoryConnectionRepository
from schemii.schemer.access import ReportAccess, _shared_source, report_grant
from schemii.schemer.dashboard_store import PostgresDashboardRepository
from schemii.schemer.report_decision import inventory_decision


@contextmanager
def _viewer(postgres_metadata):
    actor, role, other, token = (uuid4().hex for _ in range(4))
    with (
        postgres_metadata.connection_factory() as db,
        db.transaction(force_rollback=True),
    ):
        db.execute(
            "INSERT INTO metadata.users(id,display_name) VALUES (%s,'Viewer')", (actor,)
        )
        db.execute(
            "INSERT INTO metadata.auth_accounts(user_id,username,password_hash) VALUES (%s,%s,'unused')",
            (actor, actor),
        )
        db.execute(
            "INSERT INTO metadata.auth_sessions VALUES (%s,%s,extract(epoch FROM now())+60)",
            (sha256(token.encode()).hexdigest(), actor),
        )
        for name in (role, other):
            db.execute(
                """INSERT INTO metadata.auth_roles VALUES (%s,%s,'["schemer:access"]')""",
                (name, name),
            )
            db.execute(
                "INSERT INTO metadata.auth_user_roles VALUES (%s,%s)", (actor, name)
            )
        yield db, actor, role, other, token


def test_bound_grant_checks_one_row_and_all_matching_roles(postgres_metadata):
    dashboard = "dashboard_" + uuid4().hex
    model = "model_" + uuid4().hex
    with _viewer(postgres_metadata) as (db, actor, role, other, token):
        db.execute(
            """INSERT INTO schemer.dashboards(id,owner_id,name,model_id,model_revision)
                   VALUES (%s,%s,'Sales',%s,1)""",
            (dashboard, actor, model),
        )
        store = AuthStore(lambda: nullcontext(db))
        auth = SimpleNamespace(store=store)
        reads = []
        query = store.query

        def counted(*args):
            rows = query(*args)
            reads.append(len(rows))
            assert all("tiles" not in row and "selections" not in row for row in rows)
            return rows

        store.query = counted
        for index in range(25):
            profile = "pg_" + uuid4().hex
            db.execute(
                """INSERT INTO metadata.postgres_connections
                (id,owner_id,ownership,name,host,port,database_name,username,ssl_mode,connect_timeout)
                VALUES (%s,%s,'schemii','Profile','db',5432,'sales','reader','require',5)""",
                (profile, POOL),
            )
            db.execute(
                "INSERT INTO metadata.auth_role_connections VALUES (%s,%s,%s,false)",
                (role, profile, POOL),
            )
            db.execute(
                "INSERT INTO metadata.auth_role_dashboards VALUES (%s,%s,%s,%s,%s,true,false)",
                (
                    role,
                    dashboard if index == 0 else "dashboard_" + uuid4().hex,
                    actor,
                    profile,
                    POOL,
                ),
            )
            if index == 0:
                db.execute(
                    """INSERT INTO schemoo.models
                    (id,owner_id,connection_owner_id,connection_id,database,namespace,name,definition,layout,explore)
                    VALUES (%s,%s,%s,%s,'sales','public','Sales','{}','{}','{}')""",
                    (model, actor, POOL, profile),
                )
                services = SimpleNamespace(
                    connections=ConnectionService(InMemoryConnectionRepository(), ())
                )
                grant = report_grant(auth, actor, token, dashboard, export=True, opening=True)
                access = ReportAccess(
                    services,
                    auth,
                    actor,
                    grant,
                    *_shared_source(services, auth, grant),
                    token,
                    export=True,
                )
            if index in (0, 24):
                reads.clear()
                access.check()
                assert reads == [1]

        db.execute(
            "INSERT INTO metadata.auth_role_connections VALUES (%s,%s,%s,false)",
            (other, profile, POOL),
        )
        db.execute(
            "INSERT INTO metadata.auth_role_dashboards VALUES (%s,%s,%s,%s,%s,false,true)",
            (other, dashboard, actor, profile, POOL),
        )
        with pytest.raises(ApiProblem) as error:
            access.check()
        assert error.value.code == "report_access_ambiguous"
        db.execute(
            "DELETE FROM metadata.auth_user_roles WHERE user_id=%s AND role_id=%s",
            (actor, other),
        )
        db.execute("UPDATE schemer.dashboards SET revision=2 WHERE id=%s", (dashboard,))
        with pytest.raises(ApiProblem) as error:
            access.check()
        assert error.value.code == "dashboard_revision_conflict"
        db.execute("DELETE FROM metadata.auth_sessions WHERE user_id=%s", (actor,))
        with pytest.raises(ApiProblem) as error:
            access.check()
        assert error.value.code == "report_access_revoked"


def test_disclosed_dashboards_share_one_current_grant_decision(postgres_metadata):
    publisher = uuid4().hex
    profile, unrelated = ("pg_" + uuid4().hex for _ in range(2))
    first, second, third, hidden = ("dashboard_" + uuid4().hex for _ in range(4))
    with _viewer(postgres_metadata) as (db, actor, role, other, token):
        db.execute(
            "INSERT INTO metadata.users(id,display_name) VALUES (%s,'Publisher')",
            (publisher,),
        )
        for key in (profile, unrelated):
            db.execute(
                """INSERT INTO metadata.postgres_connections
                (id,owner_id,ownership,name,host,port,database_name,username,ssl_mode,connect_timeout)
                VALUES (%s,%s,'schemii',%s,'db',5432,'sales','reader','require',5)""",
                (key, POOL, key),
            )
            for member in (role, other):
                db.execute(
                    "INSERT INTO metadata.auth_role_connections VALUES (%s,%s,%s,true)",
                    (member, key, POOL),
                )

        def assign(member, key, source=profile):
            db.execute(
                "INSERT INTO metadata.auth_role_dashboards VALUES (%s,%s,%s,%s,%s,false,true)",
                (member, key, publisher, source, POOL),
            )
            return dict(
                role_id=member,
                dashboard_id=key,
                owner_id=publisher,
                connection_id=source,
                connection_owner_id=POOL,
                can_export=False,
                can_drill=True,
            )

        shared = {
            first: assign(role, first),
            second: assign(other, second),
            third: assign(role, third),
        }
        assign(other, first)  # Equally privileged, but not the bound role.
        assign(role, hidden, unrelated)
        owned = {"private": (actor, "private-source"), "managed": (POOL, profile)}
        store = AuthStore(lambda: nullcontext(db))
        auth = SimpleNamespace(enabled=True, store=store)
        query, reads = store.query, []

        def counted(sql, params):
            rows = query(sql, params)
            reads.append(len(rows))
            assert len(rows[0]["roles"]) <= 2
            assert hidden not in str(rows) and unrelated not in str(rows)
            return rows

        store.query = counted

        services = SimpleNamespace(dashboards=PostgresDashboardRepository(store.factory))

        def current():
            reads.clear()
            result, _ = inventory_decision(services, auth, actor, token, owned, shared)
            assert reads == [1]
            return result

        assert current() == {first, second, third}
        db.execute(
            "DELETE FROM metadata.auth_role_dashboards WHERE role_id=%s AND dashboard_id=%s",
            (role, first),
        )
        assert current() == {second, third}
        db.execute(
            """UPDATE metadata.auth_roles SET capabilities='["schemer:author"]' WHERE id=%s""",
            (other,),
        )
        # Split access and author rights work only for a private source.
        assert current() == {third, "private"}
        db.execute(
            """UPDATE metadata.auth_roles SET capabilities='["schemer:access","schemer:author"]'
               WHERE id=%s""",
            (other,),
        )
        assert current() == {second, third, "private", "managed"}
        db.execute(
            "DELETE FROM metadata.auth_role_connections WHERE role_id=%s AND connection_id=%s",
            (role, profile),
        )
        assert current() == {second, "private", "managed"}
        db.execute("DELETE FROM metadata.auth_sessions WHERE user_id=%s", (actor,))
        assert not current()
