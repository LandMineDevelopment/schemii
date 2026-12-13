from datetime import datetime, timezone
import json

import pytest

from schemii.common.postgres.models import (
    PostgresCatalog,
    PostgresCheckConstraint,
    PostgresColumn,
    PostgresForeignKeyRelationship,
    PostgresFunction,
    PostgresIndex,
    PostgresPrimaryKey,
    PostgresTable,
    PostgresTrigger,
    PostgresType,
    PostgresUniqueConstraint,
    PostgresView,
    build_postgres_catalog,
    compute_catalog_fingerprint,
)
from schemii.schemii.designs.importer import import_postgres_catalog
from schemii.schemii.designs.models import SchemiiDesignContent
from schemii.schemii.designs.postgres_store import PostgresDesignRepository
from schemii.schemii.designs.store import design_fingerprint
from schemii.schemii.migrations.repository import PostgresMigrationRepository
from schemii.schemii.migrations.planner import (
    compile_migration_steps,
    new_baseline_content,
    reconcile_designs,
)


def catalog():
    customer_columns = (
        PostgresColumn(name="id", ordinal=1, data_type="bigint", nullable=False),
        PostgresColumn(name="name", ordinal=2, data_type="text", nullable=False),
        PostgresColumn(
            name="normalized_name",
            ordinal=3,
            data_type="text",
            nullable=True,
            default_expression="lower(name)",
            generated="stored",
        ),
    )
    order_columns = (
        PostgresColumn(name="id", ordinal=1, data_type="bigint", nullable=False),
        PostgresColumn(name="customer_id", ordinal=2, data_type="bigint", nullable=False),
    )
    customer_key = PostgresPrimaryKey(
        name="customers_pkey",
        table="customers",
        columns=("id",),
        definition="PRIMARY KEY (id)",
        validated=True,
        deferrable=False,
        initially_deferred=False,
    )
    order_key = PostgresPrimaryKey(
        name="orders_pkey",
        table="orders",
        columns=("id",),
        definition="PRIMARY KEY (id)",
        validated=True,
        deferrable=False,
        initially_deferred=False,
    )
    return build_postgres_catalog(
        database="analytics",
        namespace="public",
        server_version="17.2",
        server_version_num=170002,
        server_timezone="UTC",
        types=(
            PostgresType(
                namespace="public",
                name="customer_state",
                kind="enum",
                definition="CREATE TYPE customer_state AS ENUM ('active', 'paused')",
            ),
        ),
        tables=(
            PostgresTable(
                namespace="public",
                name="customers",
                kind="table",
                is_partition=False,
                columns=customer_columns,
                primary_key=customer_key,
                unique_constraints=(
                    PostgresUniqueConstraint(
                        name="customers_name_key",
                        table="customers",
                        columns=("name",),
                        definition="UNIQUE (name)",
                        validated=True,
                        deferrable=False,
                        initially_deferred=False,
                    ),
                ),
                checks=(
                    PostgresCheckConstraint(
                        name="customers_name_check",
                        table="customers",
                        columns=("name",),
                        definition="CHECK (char_length(name) > 0)",
                        validated=True,
                    ),
                ),
                indexes=(
                    PostgresIndex(
                        name="customers_lower_name_idx",
                        table="customers",
                        definition=(
                            "CREATE INDEX customers_lower_name_idx ON public.customers "
                            "USING btree (lower(name)) WHERE name IS NOT NULL"
                        ),
                        method="btree",
                        unique=False,
                        valid=True,
                        predicate="name IS NOT NULL",
                    ),
                    PostgresIndex(
                        name="customers_name_covering_idx",
                        table="customers",
                        definition=(
                            "CREATE INDEX customers_name_covering_idx ON public.customers "
                            "USING btree (name) INCLUDE (id, normalized_name)"
                        ),
                        method="btree",
                        unique=False,
                        valid=True,
                    ),
                ),
                triggers=(
                    PostgresTrigger(
                        name="customers_touch",
                        table="customers",
                        definition=(
                            "CREATE TRIGGER customers_touch BEFORE UPDATE OF name "
                            "ON public.customers FOR EACH ROW "
                            "EXECUTE FUNCTION public.touch_customer()"
                        ),
                        enabled="origin",
                    ),
                ),
            ),
            PostgresTable(
                namespace="public",
                name="orders",
                kind="table",
                is_partition=False,
                columns=order_columns,
                primary_key=order_key,
            ),
        ),
        relationships=(
            PostgresForeignKeyRelationship(
                name="orders_customer_id_fkey",
                source_namespace="public",
                source_table="orders",
                source_columns=("customer_id",),
                target_namespace="public",
                target_table="customers",
                target_columns=("id",),
                definition="FOREIGN KEY (customer_id) REFERENCES customers(id)",
                on_update="NO ACTION",
                on_delete="CASCADE",
                match_type="SIMPLE",
                validated=True,
                deferrable=False,
                initially_deferred=False,
            ),
        ),
        functions=(
            PostgresFunction(
                namespace="public",
                name="touch_customer",
                kind="function",
                identity_arguments="",
                arguments="",
                return_type="trigger",
                language="plpgsql",
                definition=(
                    "CREATE FUNCTION public.touch_customer() RETURNS trigger "
                    "LANGUAGE plpgsql AS $$ BEGIN RETURN NEW; END $$"
                ),
            ),
        ),
        views=(
            PostgresView(
                namespace="public",
                name="customer_names",
                columns=(
                    PostgresColumn(name="id", ordinal=1, data_type="bigint", nullable=True),
                    PostgresColumn(name="name", ordinal=2, data_type="text", nullable=True),
                ),
                query_definition="SELECT id, name FROM public.customers",
            ),
        ),
        materialized_views=(),
        captured_at=datetime.now(timezone.utc),
    )


def test_catalog_import_derives_a_editable_design_and_stable_layout() -> None:
    source = catalog()

    imported = import_postgres_catalog(source)

    assert imported.summary.complete is True
    assert imported.summary.catalog_fingerprint == source.fingerprint
    assert imported.summary.imported_objects == {
        "tables": 2,
        "columns": 5,
        "keys": 3,
        "checks": 1,
        "indexes": 2,
        "relationships": 1,
        "functions": 1,
        "views": 1,
        "triggers": 1,
        "types": 1,
    }
    customers = imported.content.tables[0]
    columns = {column.name: column for column in customers.columns}
    assert columns["normalized_name"].generated_expression == "lower(name)"
    assert columns["normalized_name"].generated_source_column_ids == [
        columns["name"].id
    ]
    assert customers.checks[0].expression == "char_length(name) > 0"
    assert customers.checks[0].column_ids == [columns["name"].id]
    assert customers.indexes[0].expression == "(lower(name))"
    assert customers.indexes[0].predicate == "name IS NOT NULL"
    covering = next(item for item in customers.indexes if item.name == "customers_name_covering_idx")
    assert covering.include_column_ids == [columns["id"].id, columns["normalized_name"].id]
    assert imported.content.functions[0].definition.startswith(
        "CREATE FUNCTION touch_customer()"
    )
    assert " ON customers " in imported.content.triggers[0].definition
    assert imported.content.relationships[0].on_delete == "CASCADE"
    assert imported.content.types[0].enum_values == ["active", "paused"]
    assert {position.layer for position in imported.layout.objects} == {
        "tables",
        "views",
    }

    repeated = import_postgres_catalog(source)
    assert repeated.content == imported.content
    assert repeated.layout == imported.layout


def test_expression_dependencies_use_table_order_for_migration_verification() -> None:
    source = catalog()
    customers = source.tables[0]
    reverse_order_check = PostgresCheckConstraint(
        name="customers_order_check",
        table="customers",
        columns=("id", "name"),
        definition="CHECK (name <> '' OR id > 0)",
        validated=True,
    )
    source = build_postgres_catalog(
        **source.model_dump(exclude={"fingerprint", "captured_at", "tables"}),
        tables=(
            customers.model_copy(update={
                "checks": (*customers.checks, reverse_order_check),
            }),
            source.tables[1],
        ),
        captured_at=source.captured_at,
    )

    desired = import_postgres_catalog(source).content
    table = desired.tables[0]
    columns = {column.name: column.id for column in table.columns}
    check = next(item for item in table.checks if item.name == reverse_order_check.name)

    assert check.column_ids == [columns["id"], columns["name"]]

    desired = desired.model_copy(deep=True)
    desired_check = next(
        item
        for item in desired.tables[0].checks
        if item.name == reverse_order_check.name
    )
    desired_check.column_ids.reverse()
    refreshed, issues, complete = new_baseline_content(source, desired)
    remaining, blockers = compile_migration_steps("public", refreshed, desired)
    reconciled = reconcile_designs(refreshed, desired, source)

    assert complete is True
    assert issues == []
    assert remaining == []
    assert blockers == []
    assert reconciled.conflicts == []
    assert reconciled.external_changes == []
    assert reconciled.merged is not None
    merged_check = next(
        item
        for item in reconciled.merged.tables[0].checks
        if item.name == reverse_order_check.name
    )
    assert merged_check.column_ids == desired_check.column_ids


def test_catalog_import_reports_unrepresentable_source_state() -> None:
    source = catalog()
    first = source.tables[0]
    unsupported_index = PostgresIndex(
        name="customers_covering_idx",
        table="customers",
        definition=(
            "CREATE INDEX customers_covering_idx ON public.customers "
            "USING btree (name) INCLUDE (normalized_name)"
        ),
        method="btree",
        unique=False,
        valid=True,
    )
    source = build_postgres_catalog(
        **source.model_dump(
            exclude={"fingerprint", "captured_at", "tables"},
        ),
        tables=(
            first.model_copy(update={
                "kind": "partitioned_table",
                "partition_key": "LIST (name)",
                "indexes": (*first.indexes, unsupported_index),
            }),
            source.tables[1],
        ),
        captured_at=source.captured_at,
    )

    imported = import_postgres_catalog(source)

    assert imported.summary.complete is False
    assert {issue.category for issue in imported.summary.issues} == {"table"}
    covering = next(item for item in imported.content.tables[0].indexes if item.name == "customers_covering_idx")
    columns = {column.name: column.id for column in imported.content.tables[0].columns}
    assert covering.include_column_ids == [columns["normalized_name"]]
    assert imported.summary.imported_objects["indexes"] == 3


def test_catalog_import_preserves_constraint_names_scoped_to_source_tables() -> None:
    source = catalog()
    repeated_name = source.relationships[0].name
    self_reference = PostgresForeignKeyRelationship(
        name=repeated_name,
        source_namespace="public",
        source_table="customers",
        source_columns=("name",),
        target_namespace="public",
        target_table="customers",
        target_columns=("name",),
        definition="FOREIGN KEY (name) REFERENCES customers(name)",
        on_update="NO ACTION",
        on_delete="NO ACTION",
        match_type="SIMPLE",
        validated=True,
        deferrable=False,
        initially_deferred=False,
    )
    source = build_postgres_catalog(
        **source.model_dump(
            exclude={"fingerprint", "captured_at", "relationships"},
        ),
        relationships=(*source.relationships, self_reference),
        captured_at=source.captured_at,
    )

    imported = import_postgres_catalog(source)

    assert [relationship.name for relationship in imported.content.relationships] == [
        repeated_name,
        repeated_name,
    ]
    assert len({relationship.source_table_id for relationship in imported.content.relationships}) == 2


# Frozen from 7b03aae1's PostgreSQL 18 importer. Digests come from that build,
# independent of the current serializer and fingerprint functions.
_RETAINED_CATALOG = """{
    "database":"historical", "namespace":"public", "server_version":"18.0",
    "server_version_num":180000, "server_timezone":"UTC", "types":[],
    "tables":[{"namespace":"public", "name":"items", "kind":"table", "is_partition":false,
        "columns":[{"name":"value","ordinal":1,"data_type":"bigint","nullable":false}],
        "not_null_constraints":[{"name":"items_value_not_null","table":"items",
            "columns":["value"],"definition":"NOT NULL value","validated":true,
            "is_local":true,"inheritance_count":0,"no_inherit":false}]}],
    "relationships":[], "functions":[], "views":[], "materialized_views":[],
    "captured_at":"2026-01-01T00:00:00Z", "fingerprint_version":2,
    "safety":{"version":2, "dependencies":[], "dependency_complete":true,
        "unknown_reasons":[], "preservation":[{
            "identity":{"kind":"relation","namespace":"public","name":"items"},
            "relation_kind":"r","owner":"author","actor":"author","acl":[],"column_acl":[],
            "identity_sequence_owner":null,"reloptions":[],"tablespace":null,
            "access_method":"heap","partition_bound":null,"partition_parents":[],
            "indexes":[],"default_grantees":[],"properties":"{}"}]},
    "fingerprint":"518fd8246a215a903d22e10a88cb189b8c7ca047aab628644a63c181cca009b5"
}"""


def test_retained_import_reopens_design_and_baseline_with_original_fingerprints() -> None:
    column = {
        "name": "value", "id": "column_299ab5df97669002692b4fb4b35a4249",
        "data_type": "bigint", "nullable": False, "not_null_constraint_name": "items_value_not_null",
    }
    content = {"tables": [{
        "id": "table_654472592ddce45a627bde387164d487", "name": "items", "columns": [column],
    }]}
    digest = "139f34308cf3ba2cf3b2f56c0b88dbf3fc7247fffa695df3c053718fca44533d"
    workspace = "ws_" + "1" * 32
    design = PostgresDesignRepository(lambda: None)._design(
        workspace, {"content": content, "revision": 1, "fingerprint": digest}
    )
    baseline = PostgresMigrationRepository(lambda: None)._baseline({
        "id": "mbl_" + "2" * 32, "owner_id": "owner", "workspace_id": workspace,
        "revision": 1, "predecessor_id": None, "connection_id": "pg_" + "3" * 32,
        "connection_revision": 1, "database_name": "historical", "namespace": "public",
        "design_revision": 1, "design_content": content, "catalog": _RETAINED_CATALOG,
        "complete": True, "issues": [], "source": "import", "source_execution_id": None,
        "created_at": datetime(2026, 1, 1, tzinfo=timezone.utc),
    })
    assert design.content == baseline.content
    assert design.fingerprint == design_fingerprint(baseline.content) == digest
    assert baseline.catalog.fingerprint == compute_catalog_fingerprint(baseline.catalog)
    assert baseline.catalog.safety.preservation[0].column_acl == ()
    assert design.content.tables[0].columns[0].not_null_constraint_name == "items_value_not_null"
    column.pop("not_null_constraint_name")
    assert design_fingerprint(SchemiiDesignContent.model_validate(content)) == (
        "9c89973bf9d6fe8bb8d9e91ee5535f7dc96061b8685e1bf29b649f13ed3ea9dd"
    )


def test_retained_catalog_validates_evidence_against_its_original_format() -> None:
    doc = json.loads(_RETAINED_CATALOG)
    descriptor = doc["safety"]["preservation"][0]
    descriptor["owner"] = "changed"
    with pytest.raises(ValueError, match="fingerprint does not match"):
        PostgresCatalog.model_validate_json(json.dumps(doc))
    descriptor["owner"] = "author"
    doc["safety"]["version"] = 1
    with pytest.raises(ValueError, match="historical evidence"):
        PostgresCatalog.model_validate_json(json.dumps(doc))
    del descriptor["column_acl"], descriptor["identity_sequence_owner"]
    with pytest.raises(ValueError, match="NOT NULL ownership"):
        PostgresCatalog.model_validate_json(json.dumps(doc))
    constraint = doc["tables"][0]["not_null_constraints"][0]
    del constraint["is_local"], constraint["inheritance_count"], constraint["no_inherit"]
    doc["fingerprint"] = "45f24eae997373fb8a487829e23558571cac571920b972d5ee95a5c9cd71833c"
    assert PostgresCatalog.model_validate_json(json.dumps(doc)).safety.version == 1
    del doc["fingerprint_version"], doc["safety"]
    doc["fingerprint"] = "c6d73ab9d78c8af624d3cfe362c0eacdfd091c70e6925f047b28bd0c0cbf925c"
    assert PostgresCatalog.model_validate_json(json.dumps(doc)).safety is None
