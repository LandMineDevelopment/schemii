"""Coherent metadata decisions against a disposable PostgreSQL schema."""

import pytest

from schemii.common.connections.models import SCHEMII_CONNECTION_OWNER_ID as POOL
from schemii.schemer import ai_tools as reports
from schemii.schemer.dashboard_models import DashboardCreate
from schemii.schemer.dashboard_store import PostgresDashboardRepository
from schemii.schemoo import ai_tools as models
from schemii.schemoo.models import ModelCreate
from schemii.schemoo.store import PostgresModelRepository
from tests.integration import test_schemer_report_access

report = test_schemer_report_access.report


def _model(services, actor, owner, key):
    return services.models.create(
        actor,
        ModelCreate(
            name="Sales", connection_id=key, database="sales", namespace="public"
        ),
        connection_owner_id=owner,
    )


def test_schemoo_delivery_uses_one_bounded_projection(report):
    db, request, access, role, private, managed, reads = report
    actor = access.actor
    services, auth = access.services, request.app.state.auth
    services.connections.set_authority(auth)
    services.models = PostgresModelRepository(auth.store.factory)
    db.execute(
        """UPDATE metadata.auth_roles SET capabilities='["schemoo:access"]' WHERE id=%s""",
        (role,),
    )
    first = _model(services, actor, actor, private)
    second = _model(services, actor, POOL, managed)
    _model(services, actor, actor, private)
    keys = {first.id, second.id, managed}

    def decision():
        reads.clear()
        result = models.inventory_evidence(services, actor, None, keys)
        assert len(reads) == 1
        return result

    previous = decision()
    assert previous.keys() == keys
    db.execute(
        "UPDATE metadata.postgres_connections SET revision=2 WHERE id=%s", (managed,)
    )
    after = decision()
    assert after[managed].revision == 2
    assert after[second.id].authority != previous[second.id].authority
    assert after[first.id] == previous[first.id]
    db.execute(
        "UPDATE schemoo.models SET revision=2, layout_revision=3, explore_revision=4 WHERE id=%s",
        (second.id,),
    )
    current = decision()[second.id]
    assert (current.revision, current.layout_revision, current.explore_revision) == (
        2,
        3,
        4,
    )
    db.execute(
        "UPDATE metadata.auth_role_connections SET allow_authoring=false WHERE role_id=%s",
        (role,),
    )
    assert decision() == {first.id: previous[first.id]}
    db.execute(
        "UPDATE metadata.auth_accounts SET disabled=true WHERE user_id=%s", (actor,)
    )
    assert not decision()


@pytest.mark.parametrize(
    "change", ["dashboard", "profile", "source", "model", "grant", "none"]
)
def test_viewer_delivery_checks_revisions_after_last_lookup(
    report, monkeypatch, change
):
    db, request, access, role, private, managed, reads = report
    actor = access.actor
    services, auth = access.services, request.app.state.auth
    services.models = PostgresModelRepository(auth.store.factory)
    services.dashboards = PostgresDashboardRepository(auth.store.factory)
    db.execute(
        """UPDATE metadata.auth_roles SET capabilities='["schemer:access"]' WHERE id=%s""",
        (role,),
    )
    model = _model(services, actor, actor, private)
    ids = []
    for name in ("Sales", "Expenses"):
        dashboard = services.dashboards.create(
            actor, DashboardCreate(name=name, model_id=model.id, model_revision=1)
        )
        ids.append(dashboard.id)
        db.execute(
            "INSERT INTO metadata.auth_role_dashboards VALUES (%s,%s,%s,%s,%s,true,false)",
            (role, dashboard.id, actor, managed, POOL),
        )
    expected = reports.inventory_evidence(services, actor, request, ids)
    assert set(expected) == set(ids)
    authorize = reports.authorize

    def after_lookup(*args):
        bundle = authorize(*args)
        if bundle.dashboard.id == ids[-1]:
            if change == "dashboard":
                db.execute(
                    "UPDATE schemer.dashboards SET revision=2 WHERE id=%s", (ids[0],)
                )
            elif change in {"profile", "source"}:
                db.execute(
                    "UPDATE metadata.postgres_connections SET revision=2 WHERE id=%s",
                    (managed if change == "profile" else private,),
                )
            elif change == "model":
                db.execute(
                    "UPDATE schemoo.models SET revision=2 WHERE id=%s", (model.id,)
                )
            elif change == "grant":
                db.execute(
                    "DELETE FROM metadata.auth_role_dashboards WHERE dashboard_id=%s",
                    (ids[0],),
                )
            reads.clear()
        return bundle

    monkeypatch.setattr(reports, "authorize", after_lookup)
    current = reports.inventory_evidence(services, actor, request, ids)
    assert len(reads) == 1
    if change == "none":
        assert current == expected
    elif change in {"dashboard", "grant"}:
        assert current == {ids[1]: expected[ids[1]]}
    else:
        assert not current
