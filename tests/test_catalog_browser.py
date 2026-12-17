from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from schemii.common.postgres.console.execution import ConsoleQueryResult
from schemii.common.postgres.console.models import ConsoleResultColumn
from schemii.common.postgres.models import (
    PostgresColumn,
    PostgresTable,
    PostgresView,
    build_postgres_catalog,
)
from schemii.schemii.catalog.service import RelationBrowserError, RelationBrowserService
from tests.test_workspace_operations import workspace_connections


CONNECTION = "pg_" + "1" * 32


def catalog():
    columns = (
        PostgresColumn(name="id", ordinal=1, data_type="bigint", nullable=False),
        PostgresColumn(name="name", ordinal=2, data_type="text", nullable=False),
    )
    return build_postgres_catalog(
        database="demo",
        namespace="public",
        server_version="17.2",
        server_version_num=170002,
        server_timezone="UTC",
        tables=(PostgresTable(namespace="public", name="customers", kind="table", is_partition=False, columns=columns),),
        relationships=(),
        functions=(),
        views=(PostgresView(namespace="public", name="customer_names", columns=columns, query_definition="SELECT id, name FROM customers"),),
        materialized_views=(),
        captured_at=datetime.now(timezone.utc),
    )


class Workspaces:
    def get(self, owner_id, workspace_id):
        assert owner_id == "owner"
        return SimpleNamespace(
            id=workspace_id, connection_id=CONNECTION, connection_owner_id="owner",
            database="demo", namespace="public",
        )


class Postgres:
    def __init__(self):
        self.value = catalog()
        self.statements = []

    def introspect(self, connection, namespace):
        assert namespace == "public"
        return self.value

    def execute_console(self, connection, namespace, statements, *, on_started):
        assert on_started(42)
        self.statements.extend(statements)
        return (ConsoleQueryResult(
            statement_index=0,
            command="SELECT",
            columns=(ConsoleResultColumn(name="id", data_type="bigint"), ConsoleResultColumn(name="name", data_type="text")),
            rows=((1, "Ada"), (2, "Grace")),
            truncated=False,
        ),)


def service():
    postgres = Postgres()
    return RelationBrowserService(
        workspaces=Workspaces(), connections=workspace_connections("owner", CONNECTION, "demo"),
        postgres=postgres,
    ), postgres


def test_relation_browser_derives_refs_details_rows_and_view_analysis():
    browser, postgres = service()
    listing = browser.list("owner", "ws_" + "1" * 32, cursor=None, page_size=10, search=None)
    assert [(item.kind, item.name, item.column_count) for item in listing.relations] == [
        ("table", "customers", 2),
        ("view", "customer_names", 2),
    ]

    table = listing.relations[0]
    detail = browser.detail("owner", listing.workspace_id, table.ref)
    assert detail.relation.name == "customers"
    rows = browser.rows("owner", listing.workspace_id, table.ref, cursor=None, page_size=10)
    assert rows.rows == [[1, "Ada"], [2, "Grace"]]
    assert rows.columns[0].data_type == "bigint"
    assert postgres.statements == ['SELECT * FROM "public"."customers" OFFSET 0 LIMIT 11']

    view = listing.relations[1]
    lineage = browser.lineage("owner", listing.workspace_id, view.ref)
    assert lineage.analysis is not None
    assert lineage.analysis.sources[0].name == "customers"
    assert lineage.nodes[1].relation_ref == table.ref
    assert any(edge.classification == "dependency" for edge in lineage.edges)


def test_lineage_resolves_shared_targets_once_per_live_catalog():
    from tests.test_design_import import catalog as order_catalog

    browser, postgres = service()
    source = build_postgres_catalog(
        **order_catalog().model_dump(exclude={"fingerprint", "database"}), database="demo",
    )
    fk = source.relationships[0]
    postgres.value = build_postgres_catalog(
        **source.model_dump(exclude={"fingerprint", "relationships"}),
        relationships=(fk, fk.model_copy(update={"name": "second_customer_fk"})),
    )
    workspace_id = "ws_" + "4" * 32
    listing = browser.list("owner", workspace_id, cursor=None, page_size=10, search=None)
    customers, orders, _ = listing.relations
    with patch.object(browser, "_relations", wraps=browser._relations) as relations:
        lineage = browser.lineage("owner", workspace_id, customers.ref)
        relations.assert_called_once()
    assert lineage.relation_fingerprint == customers.fingerprint
    assert [node.relation_ref for node in lineage.nodes] == [customers.ref, orders.ref, orders.ref]
    assert [edge.target_id for edge in lineage.edges] == ["selected", "selected"]

    postgres.value = source
    with pytest.raises(RelationBrowserError, match="not found"):
        browser.lineage("owner", workspace_id, customers.ref)


def test_relation_cursor_is_bound_to_search_and_catalog_fingerprint():
    browser, _ = service()
    workspace_id = "ws_" + "2" * 32
    first = browser.list("owner", workspace_id, cursor=None, page_size=1, search=None)
    assert first.next_cursor
    second = browser.list("owner", workspace_id, cursor=first.next_cursor, page_size=1, search=None)
    assert second.relations[0].name == "customer_names"
    with pytest.raises(RelationBrowserError, match="restart browsing"):
        browser.list("owner", workspace_id, cursor=first.next_cursor, page_size=1, search="view")


def test_relation_browser_rejects_a_changed_managed_identity_before_reading():
    browser, postgres = service()
    browser._workspaces.get = lambda owner_id, workspace_id: SimpleNamespace(
        id=workspace_id,
        connection_id=CONNECTION,
        connection_owner_id="role-expected",
        database="demo",
        namespace="public",
    )
    with pytest.raises(RelationBrowserError) as error:
        browser.list("owner", "ws_" + "3" * 32, cursor=None, page_size=10, search=None)
    assert error.value.code == "workspace_target_changed"
    assert postgres.statements == []
