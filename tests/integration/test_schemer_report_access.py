"""Fresh, single-statement Schemer decisions on the real metadata schema."""

from contextlib import nullcontext
from hashlib import sha256
from types import SimpleNamespace
from uuid import uuid4

import pytest

from schemii.common.api.errors import ApiProblem
from schemii.common.auth.store import AuthStore
from schemii.common.connections.models import SCHEMII_CONNECTION_OWNER_ID as POOL
from schemii.common.connections.operations import TargetChangedError, TargetOperation
from schemii.common.connections.service import ConnectionService
from schemii.common.connections.store import ConnectionNotFoundError, InMemoryConnectionRepository
from schemii.schemer.access import OwnerReportAccess, prepare_dashboard
from schemii.schemer.streaming import _delivery_check
from schemii.schemoo.models import ModelCreate
from schemii.schemoo.store import PostgresModelRepository


@pytest.fixture
def report(postgres_metadata):
    actor, role, token = (uuid4().hex for _ in range(3))
    private, managed = ("pg_" + uuid4().hex for _ in range(2))
    with (
        postgres_metadata.connection_factory() as db,
        db.transaction(force_rollback=True),
    ):
        db.execute(
            "INSERT INTO metadata.users(id,display_name) VALUES (%s,'A')", (actor,)
        )
        db.execute(
            "INSERT INTO metadata.auth_accounts(user_id,username,password_hash) VALUES (%s,%s,'unused')",
            (actor, actor),
        )
        db.execute(
            "INSERT INTO metadata.auth_sessions VALUES (%s,%s,extract(epoch FROM now())+60)",
            (sha256(token.encode()).hexdigest(), actor),
        )
        db.execute(
            """INSERT INTO metadata.auth_roles VALUES (%s,%s,'["schemer:access","schemer:author"]')""",
            (role, role),
        )
        db.execute("INSERT INTO metadata.auth_user_roles VALUES (%s,%s)", (actor, role))
        for key, owner, kind in ((private, actor, "user"), (managed, POOL, "schemii")):
            db.execute(
                """INSERT INTO metadata.postgres_connections
                   (id,owner_id,ownership,name,host,port,database_name,username,ssl_mode,connect_timeout)
                   VALUES (%s,%s,%s,'Source','db',5432,'sales','reader','require',5)""",
                (key, owner, kind),
            )
        db.execute(
            "INSERT INTO metadata.auth_role_connections VALUES (%s,%s,%s,true)",
            (role, managed, POOL),
        )
        reads = []

        def acquire():
            reads.append(1)
            return nullcontext(db)

        services = SimpleNamespace(
            connections=ConnectionService(InMemoryConnectionRepository(), ()),
            console=None,
            model_catalogs=None,
        )
        auth = SimpleNamespace(store=AuthStore(acquire), enabled=True)
        request = SimpleNamespace(
            app=SimpleNamespace(state=SimpleNamespace(auth=auth, services=services)),
            cookies={"schemii_session": token},
        )
        access = OwnerReportAccess(services, auth, actor, "report", token)
        yield db, request, access, role, private, managed, reads


def test_model_creation_rechecks_the_locked_source_before_insert(report):
    db, _, access, _, private, _, _ = report
    actor = access.actor
    profile = access.get(actor, private)
    binding = access.services.connections.check_profile_operation(
        actor, "schemoo", profile, TargetOperation.MODEL_READ
    )
    repository = PostgresModelRepository(lambda: nullcontext(db))
    request = ModelCreate(
        name="Sales", connection_id=private, database="sales", namespace="public"
    )
    # Same database and revision, different physical server after inspection.
    db.execute(
        "UPDATE metadata.postgres_connections SET host='other' WHERE id=%s", (private,)
    )
    with pytest.raises(TargetChangedError):
        repository.create(actor, request, check_source=lambda: binding)
    assert repository.list(actor) == []


def test_author_frames_check_current_actor_and_same_role_source(report):
    db, _, access, role, private, managed, reads = report
    actor = access.actor
    for key, owner in ((private, actor), (managed, POOL)):
        model = SimpleNamespace(
            connection_id=key, connection_owner_id=owner, database="sales"
        )
        scoped = OwnerReportAccess(
            access.services, access.auth, actor, "report", access.token
        )
        check = _delivery_check(scoped, actor, model)
        reads.clear()
        assert scoped.get(actor, key).owner_id == owner
        check()
        db.execute(
            "UPDATE metadata.postgres_connections SET revision=2 WHERE id=%s", (key,)
        )
        with pytest.raises(ApiProblem) as error:
            check()
        assert error.value.code == "report_connection_changed"
        assert len(reads) == 3

    # Product rights still exist across roles, but only a single role can
    # grant authoring on a managed connection.
    other = uuid4().hex
    db.execute(
        """UPDATE metadata.auth_roles SET capabilities='["schemer:access"]' WHERE id=%s""",
        (role,),
    )
    db.execute(
        """INSERT INTO metadata.auth_roles VALUES (%s,%s,'["schemer:author"]')""",
        (other, other),
    )
    db.execute("INSERT INTO metadata.auth_user_roles VALUES (%s,%s)", (actor, other))
    assert access.get(actor, private).owner_id == actor
    with pytest.raises(ConnectionNotFoundError):
        access.get(actor, managed)
    with pytest.raises(ApiProblem, match="removed"):
        check()
    db.execute("DELETE FROM metadata.auth_sessions WHERE user_id=%s", (actor,))
    with pytest.raises(ApiProblem, match="removed"):
        access.get(actor, private)


def test_viewer_opens_exact_granted_source_and_rechecks_export(report):
    db, request, access, role, private, managed, reads = report
    actor = access.actor
    model, dashboard = "model_" + uuid4().hex, "dashboard_" + uuid4().hex
    db.execute(
        """UPDATE metadata.auth_roles SET capabilities='["schemer:access"]' WHERE id=%s""",
        (role,),
    )
    db.execute(
        """INSERT INTO schemoo.models
           (id,owner_id,connection_owner_id,connection_id,database,namespace,name,definition,layout,explore)
           VALUES (%s,%s,%s,%s,'sales','public','Sales','{}','{}','{}')""",
        (model, actor, actor, private),
    )
    db.execute(
        "INSERT INTO schemer.dashboards(id,owner_id,name,model_id,model_revision) VALUES (%s,%s,'Sales',%s,1)",
        (dashboard, actor, model),
    )
    db.execute(
        "INSERT INTO metadata.auth_role_dashboards VALUES (%s,%s,%s,%s,%s,true,false)",
        (role, dashboard, actor, managed, POOL),
    )
    saved, scoped, permissions = prepare_dashboard(
        request, actor, dashboard, export=True
    )
    assert len(reads) == 3  # owner decision, shared opening, bound recheck
    assert saved.model_id == model and scoped.report_access.profile.id == managed
    assert scoped.report_access.operation is TargetOperation.REPORT_EXPORT
    assert permissions == {"edit": False, "export": True, "drill": False}
    db.execute(
        "UPDATE metadata.postgres_connections SET host='other' WHERE id=%s", (private,)
    )
    with pytest.raises(ApiProblem, match="must target"):
        prepare_dashboard(request, actor, dashboard)
    reads.clear()
    with pytest.raises(ApiProblem, match="must target"):
        scoped.report_access.check()
    assert len(reads) == 1
    db.execute(
        "UPDATE metadata.auth_role_dashboards SET can_export=false WHERE role_id=%s",
        (role,),
    )
    with pytest.raises(ApiProblem, match="changed"):
        scoped.report_access.check()
