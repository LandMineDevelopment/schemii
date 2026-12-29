"""PostgreSQL catalog v1 through the registered design and migration interfaces."""

import hashlib
import json
from unittest import TestCase
from unittest.mock import Mock

from schemii.common.backends import TargetIdentity, TargetResource, registry
from schemii.common.backends.ddl import DDLDialect, DDLPlan
from schemii.common.backends.design import DesignValidationError, SchemiiDesignContent
from schemii.common.connections.operations import TargetBinding
from schemii.schemii.migrations.errors import MigrationServiceError
from schemii.schemii.migrations.planner import reconcile_designs
from schemii.schemii.migrations.review import verified_design
from schemii.schemii.migrations.service import MigrationService
from schemii.schemii.workspaces.models import WorkspaceCreateRecord


DIALECT = registry.design_dialect({"engine": "postgresql", "version": 1})


def catalog(
    version,
    *,
    generated="stored",
    unique="UNIQUE (label)",
    check="CHECK (label > 0)",
    index="",
    columnless=False,
):
    """Fingerprint the complete native evidence, including absent v1 optional values."""
    label = dict(
        name="label",
        ordinal=1,
        data_type="integer",
        nullable=True,
        default_expression=None,
        identity=None,
        generated=None,
        collation_schema=None,
        collation_name=None,
    )
    constraint = dict(table="items", columns=["label"], validated=True)
    table = dict(
        namespace="books",
        name="items",
        kind="table",
        is_partition=False,
        partition_key=None,
        primary_key=None,
        triggers=[],
        exclusion_constraints=[],
        not_null_constraints=[],
        columns=[
            label,
            dict(
                label,
                name="amount",
                ordinal=2,
                generated=generated,
                default_expression="label * 2",
            ),
        ],
        unique_constraints=[
            dict(
                constraint,
                name="one_label",
                definition=unique,
                deferrable=False,
                initially_deferred=False,
            )
        ],
        checks=[
            dict(
                constraint,
                name="positive",
                definition=check,
                columns=[] if columnless else ["label"],
                validated="NOT ENFORCED" not in check,
            )
        ],
        indexes=[
            dict(
                name="by_label",
                table="items",
                method="btree",
                valid=True,
                unique=True,
                predicate=None,
                definition="CREATE UNIQUE INDEX by_label ON books.items USING btree (label)"
                + index,
            )
        ],
    )
    if columnless:
        table.update(columns=[], unique_constraints=[], indexes=[])
    source = dict(
        database="library",
        namespace="books",
        server_version=str(version),
        server_version_num=version * 10000,
        server_timezone="UTC",
        types=[],
        tables=[table],
        relationships=[],
        functions=[],
        views=[],
        materialized_views=[],
    )
    encoded = json.dumps(source, sort_keys=True, separators=(",", ":")).encode()
    source.update(
        captured_at="2026-01-01T00:00:00Z",
        fingerprint=hashlib.sha256(encoded).hexdigest(),
    )
    return DIALECT.load_schema(json.dumps(source))


class ImportFidelity(TestCase):
    def test_unsupported_native_modifiers_never_become_exportable_designs(self):
        for version, changes, category, name, feature in (
            (18, dict(generated="virtual"), "column", "amount", "VIRTUAL"),
            (
                15,
                dict(unique="UNIQUE NULLS NOT DISTINCT (label)"),
                "constraint",
                "one_label",
                "NULLS NOT DISTINCT",
            ),
            (
                14,
                dict(check="CHECK (label > 0) NO INHERIT"),
                "constraint",
                "positive",
                "NO INHERIT",
            ),
            (
                17,
                dict(index=" NULLS NOT DISTINCT"),
                "index",
                "by_label",
                "NULLS NOT DISTINCT",
            ),
            (
                17,
                dict(columnless=True, check="CHECK (true) NO INHERIT"),
                "constraint",
                "positive",
                "NO INHERIT",
            ),
        ):
            with self.subTest(version=version, feature=feature):
                schema = catalog(version, **changes)
                original = DIALECT.dump_schema(schema)
                with self.assertRaises(DesignValidationError) as refused:
                    DIALECT.import_design(schema)
                details = refused.exception.details
                self.assertEqual(details["operation"], "import_design")
                self.assertEqual(details["catalogFingerprint"], schema.fingerprint)
                (issue,) = details["issues"]
                self.assertEqual(issue["category"], category)
                self.assertEqual(issue["objectName"], f"books.items.{name}")
                self.assertIn(feature, issue["reason"])
                self.assertIn(issue["objectName"], str(refused.exception))
                self.assertEqual(DIALECT.dump_schema(schema), original)

    def test_workspace_and_review_refuse_all_affected_objects_before_persistence(self):
        identity = TargetIdentity(
            TargetResource("postgresql", ()), "owner", "pg_" + "1" * 32, 1, "role"
        )
        schema = catalog(
            18,
            generated="virtual",
            unique="UNIQUE NULLS NOT DISTINCT (label)",
            check="CHECK (label > 0) NO INHERIT NOT ENFORCED",
            index=" NULLS NOT DISTINCT WITH (fillfactor=70)",
        ).model_copy(update={"identity": identity})
        workspaces = Mock()
        service = MigrationService(
            workspaces=workspaces,
            repository=Mock(),
            connection_access=Mock(),
            designs=Mock(),
        )
        request = WorkspaceCreateRecord(
            connection_id=identity.profile_id,
            database=schema.database,
            namespace=schema.namespace,
        )
        with self.assertRaises(MigrationServiceError) as creation:
            service.create_import_workspace(
                "owner", request, TargetBinding("owner", "schemii", identity), schema
            )
        workspaces.create_import.assert_not_called()
        empty = SchemiiDesignContent()
        with self.assertRaises(MigrationServiceError) as review:
            reconcile_designs(empty, empty, schema)
        for error in (creation.exception, review.exception):
            self.assertEqual(error.status, 422)
            self.assertFalse(error.retryable)
            self.assertEqual(error.code, "unsupported_design_import")
            self.assertEqual(
                [issue["objectName"] for issue in error.details["issues"]],
                [
                    "books.items.amount",
                    "books.items.one_label",
                    "books.items.positive",
                    "books.items.by_label",
                ],
            )

    def test_unrepresentable_result_is_a_precommit_mismatch(self):
        before = catalog(17)
        intended = DIALECT.import_design(before).document
        assert isinstance(intended, SchemiiDesignContent)
        assert isinstance(DIALECT, DDLDialect)
        identity = TargetIdentity(
            TargetResource("postgresql", ()), "owner", "profile", 1, "role"
        )
        plan = DDLPlan(
            binding=TargetBinding("owner", "schemii", identity),
            namespace=before.namespace,
            catalog_fingerprint=before.fingerprint,
            target_identity={},
            live=intended,
            desired=intended,
            steps=(),
            conversions=(),
            rebuilds=(),
            required_empty_tables=(),
            rebuild_table_ids=(),
            blockers=(),
        )
        after = catalog(17, index=" NULLS NOT DISTINCT")
        with self.assertRaises(MigrationServiceError) as refused:
            verified_design(plan, after, DIALECT)
        self.assertEqual(refused.exception.code, "migration_result_mismatch")
        self.assertEqual(refused.exception.status, 409)
        self.assertEqual(
            refused.exception.details["catalogFingerprint"], after.fingerprint
        )
        self.assertEqual(
            refused.exception.details["issues"][0]["objectName"], "books.items.by_label"
        )

    def test_supported_features_export_and_reconcile_without_loss(self):
        for version in (14, 15, 17, 18):
            with self.subTest(version=version):
                schema = catalog(
                    version,
                    unique="UNIQUE NULLS DISTINCT (label)"
                    if version >= 15
                    else "UNIQUE (label)",
                    check="CHECK (label > 0 AND 'NO INHERIT' <> 'NULLS NOT DISTINCT')",
                )
                imported = DIALECT.import_design(schema)
                self.assertFalse(imported.issues)
                assert isinstance(imported.document, SchemiiDesignContent)
                sql = DIALECT.export_design(imported.document, "sql")
                self.assertIn("GENERATED ALWAYS AS (label * 2) STORED", sql)
                self.assertIn('CONSTRAINT "one_label" UNIQUE ("label")', sql)
                self.assertIn('CONSTRAINT "positive" CHECK', sql)
                self.assertIn('CREATE UNIQUE INDEX "by_label"', sql)
                review = reconcile_designs(imported.document, imported.document, schema)
                self.assertTrue(review.import_complete)
                self.assertFalse(review.conflicts)

    def test_unrelated_unsupported_index_keeps_its_import_warning(self):
        imported = DIALECT.import_design(catalog(17, index=" WITH (fillfactor=70)"))
        (issue,) = imported.issues
        self.assertEqual(issue.object_name, "books.items.by_label")
        self.assertIn("storage parameters", issue.reason)
