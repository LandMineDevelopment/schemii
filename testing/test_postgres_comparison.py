"""Saved PostgreSQL evidence through the public review and verification boundaries."""

import hashlib
import json
from unittest import TestCase

from schemii.common.backends import TargetIdentity, TargetResource, registry
from schemii.common.backends.ddl import DDLDialect, DDLPlan
from schemii.common.backends.design import (
    DesignCheckConstraint,
    DesignValidationError,
    SchemiiDesignContent,
)
from schemii.common.connections.operations import TargetBinding
from schemii.schemii.migrations.errors import MigrationServiceError
from schemii.schemii.migrations.planner import reconcile_designs
from schemii.schemii.migrations.review import verified_design


DIALECT = registry.design_dialect({"engine": "postgresql", "version": 1})
assert isinstance(DIALECT, DDLDialect)
DDL: DDLDialect = DIALECT


def catalog(kind="text", default=None):
    column = dict(
        name="label",
        ordinal=1,
        data_type=kind,
        nullable=False,
        default_expression=default,
        identity=None,
        generated=None,
        collation_schema=None,
        collation_name=None,
    )
    table = dict(
        namespace="books",
        name="items",
        kind="table",
        is_partition=False,
        partition_key=None,
        columns=[column],
        primary_key=None,
        unique_constraints=[],
        checks=[],
        not_null_constraints=[],
        exclusion_constraints=[],
        indexes=[],
        triggers=[],
    )
    data = dict(
        database="library",
        namespace="books",
        server_version="17.0",
        server_version_num=170000,
        server_timezone="UTC",
        types=[],
        tables=[table],
        relationships=[],
        functions=[],
        views=[],
        materialized_views=[],
    )
    encoded = json.dumps(data, sort_keys=True, separators=(",", ":")).encode()
    data["fingerprint"] = hashlib.sha256(encoded).hexdigest()
    data["captured_at"] = "2026-01-01T00:00:00Z"
    return DIALECT.load_schema(json.dumps(data))


def plan(schema, live, desired):
    identity = TargetIdentity(
        TargetResource("postgresql", ()), None, "profile", 1, "role"
    )
    return DDLPlan(
        binding=TargetBinding("author", "schemii", identity),
        target_identity={},
        namespace=schema.namespace,
        catalog_fingerprint=schema.fingerprint,
        live=live,
        desired=desired,
        steps=(),
        conversions=(),
        rebuilds=(),
        required_empty_tables=(),
        rebuild_table_ids=(),
        blockers=(),
    )


class PostgreSQLComparison(TestCase):
    def reviewed(self, schema, **changes):
        baseline = DIALECT.import_design(schema).document
        assert isinstance(baseline, SchemiiDesignContent)
        desired = baseline.model_copy(deep=True)
        column = desired.tables[0].columns[0]
        for key, value in changes.items():
            setattr(column, key, value)
        saved = DIALECT.export_design(desired, "json")
        desired = SchemiiDesignContent.model_validate_json(saved)
        result = reconcile_designs(baseline, desired, schema)
        self.assertEqual(result.conflicts, [])
        self.assertEqual(result.merged, desired)
        return plan(schema, result.live, result.merged)

    def assert_mismatch(self, schema, ddl):
        with self.assertRaises(MigrationServiceError) as error:
            verified_design(ddl, schema, DDL)
        self.assertEqual(error.exception.code, "migration_result_mismatch")

    def test_type_identity_and_modifiers_survive_review_and_reinspection(self):
        for old, new, expected in (
            ('books."Case"', 'books."case"', "blocked"),
            ('books."a  b"', 'books."a b"', "blocked"),
            ('"B"."a""b"', '"b"."a""b"', "blocked"),
            ('books."Case"(3)', 'books."Case"(4)', "blocked"),
            ('"int4"', "bigint", "blocked"),
            ('"varchar"(5)', "varchar(5)", "blocked"),
            ("numeric(8,2)", "numeric(8,3)", "blocked"),
            ("timestamp(0)", "timestamp(3)", "safe"),
            ("timestamp", "timestamp(6)", "safe"),
            ("timestamp(6) with time zone", "timestamptz", "safe"),
            ("time(6)", "time", "safe"),
            ("timetz", "time(6) with time zone", "safe"),
            ("time", "time(5)", "blocked"),
            ("timestamp(3)", "timestamp", "safe"),
            ("varchar(4)", "varchar(5)", "safe"),
            ("varchar(4)[]", "varchar(5)[]", "blocked"),
        ):
            with self.subTest(old=old, new=new):
                schema = catalog(old)
                ddl = self.reviewed(schema, data_type=new)
                self.assertEqual(DDL.assess_type_change(old, new).disposition, expected)
                result = DDL.compare_ddl(ddl, ddl.live)
                self.assertEqual(result.remaining_step_count, int(expected == "safe"))
                self.assertEqual(bool(result.blockers), expected == "blocked")
                self.assert_mismatch(schema, ddl)
                verified_design(ddl, catalog(new), DDL)

    def test_aliases_and_unquoted_spacing_converge(self):
        for old, new in (
            ('books."Case"', ' BOOKS . "Case" '),
            ("integer", "INT4"),
            ("numeric(9,0)", "decimal ( 9 )"),
            ("timestamp(6) with time zone", "timestamptz(6)"),
            ("character varying(5)", "varchar (5)"),
        ):
            with self.subTest(new=new):
                schema = catalog(old)
                verified_design(self.reviewed(schema, data_type=new), schema, DDL)

    def test_named_not_null_must_be_verifiable_before_migration(self):
        schema = catalog()
        ddl = self.reviewed(schema, not_null_constraint_name="Must Exist")
        sql = DIALECT.export_design(ddl.desired, "sql")
        self.assertIn('CONSTRAINT "Must Exist" NOT NULL', sql)
        for previous in (ddl.live, SchemiiDesignContent()):
            result = DDL.compare_ddl(ddl, previous)
            self.assertEqual(result.remaining_step_count, 0)
            self.assertEqual(
                result.blockers[0].object_path, "tables.items.columns.label"
            )
            self.assertIn("Must Exist", result.blockers[0].message)
        self.assert_mismatch(schema, ddl)
        self.assertTrue(
            DDL.compare_ddl(plan(schema, ddl.desired, ddl.live), ddl.desired).blockers
        )

        renamed = self.reviewed(schema, not_null_constraint_name="must exist")
        self.assertTrue(DDL.compare_ddl(renamed, ddl.desired).blockers)

    def test_first_default_change_and_no_second_change_after_catalog_cast(self):
        before = catalog()
        ddl = self.reviewed(before, default_expression="'Hello'")
        self.assertEqual(DDL.compare_ddl(ddl, ddl.live).remaining_step_count, 1)
        self.assert_mismatch(before, ddl)
        after = catalog(default="'Hello'::text")
        inspected = verified_design(ddl, after, DDL)
        second = reconcile_designs(inspected, ddl.desired, after)
        self.assertEqual(second.conflicts, [])
        self.assertEqual(second.external_changes, [])
        fresh = plan(after, second.live, second.merged)
        self.assertEqual(DDL.compare_ddl(fresh, second.live).remaining_step_count, 0)

    def test_text_literals_converge_without_changing_the_saved_default(self):
        for old, new in (
            ("'Hello'::text", "'Hello'"),
            ("'O''Neil'", "CAST(('O''Neil') AS pg_catalog.text)"),
            ("''::text", "('')"),
        ):
            with self.subTest(old=old):
                schema = catalog(default=old)
                ddl = self.reviewed(schema, default_expression=new)
                verified = verified_design(ddl, schema, DDL)
                self.assertEqual(verified.tables[0].columns[0].default_expression, old)
                self.assertEqual(
                    ddl.desired.tables[0].columns[0].default_expression, new
                )
                self.assertEqual(DDL.compare_ddl(ddl, verified).remaining_step_count, 0)

    def test_uncertain_casts_and_different_values_still_require_a_step(self):
        for kind, new in (
            ("text", "'hello'::text"),
            ("text", "'Hello '::text"),
            ("text", "'Hello'::varchar(3)"),
            ("text", "'Hello'::books.text"),
            ("text", "'Hello'::\"Text\""),
            ("text", "'Hello'::\"text\""),
            ("text", "CAST('Hello' AS U&\"text\")"),
            ("text", "'Hello'::varchar(3)::text"),
            ("text", "upper('Hello')::text"),
            ("books.text", "'Hello'::text"),
            ("varchar(10)", "'Hello'::text"),
        ):
            with self.subTest(kind=kind, new=new):
                schema = catalog(kind, "'Hello'")
                ddl = self.reviewed(schema, default_expression=new)
                self.assertEqual(DDL.compare_ddl(ddl, ddl.live).remaining_step_count, 1)
                self.assert_mismatch(schema, ddl)

    def test_standalone_sql_requires_sequence_ownership_but_json_is_lossless(self):
        for default in (
            "nextval('books.items_label_seq'::regclass)",
            """1 + pg_catalog."nextval"('books.seq'::regclass)""",
        ):
            schema = catalog("integer", default)
            design = DIALECT.import_design(schema).document
            for drops in (False, True):
                with self.assertRaisesRegex(
                    DesignValidationError, "items.label.*nextval.*ownership"
                ):
                    DIALECT.export_design(design, "sql", include_drops=drops)
            saved = SchemiiDesignContent.model_validate_json(
                DIALECT.export_design(design, "json")
            )
            self.assertEqual(saved.tables[0].columns[0].default_expression, default)
            verified_design(plan(schema, design, design), schema, DDL)
        literal = DIALECT.import_design(catalog(default="'nextval('")).document
        self.assertIn("DEFAULT 'nextval('", DIALECT.export_design(literal, "sql"))

    def test_domain_default_requires_the_same_sequence_prerequisite(self):
        source = "CREATE DOMAIN serial_label AS integer DEFAULT nextval('books.seq'::regclass)"
        design = SchemiiDesignContent.model_validate(
            {"types": [{"id": "type_" + "1" * 32, "definition": source}]}
        )
        with self.assertRaisesRegex(
            DesignValidationError, "serial_label.*nextval.*ownership"
        ):
            DIALECT.export_design(design, "sql")
        self.assertIn(source, DIALECT.export_design(design, "json"))

    def test_check_complexity_keeps_uncertain_changes_visible(self):
        for expression in (
            " + ".join(["amount"] * 150) + " > 0",
            " AND ".join(["amount > 0"] * 3000),
        ):
            self.assertTrue(DDL.equivalent_checks(expression, expression, {}))
            self.assertFalse(DDL.equivalent_checks(expression, f"({expression})", {}))

    def test_type_change_does_not_make_a_previous_check_cast_implicit(self):
        schema = catalog("varchar(10)")
        ddl = self.reviewed(schema, data_type="text")
        for table, expression in (
            (ddl.live.tables[0], "label = 'A'::text"),
            (ddl.desired.tables[0], "label = 'A'"),
        ):
            table.checks.append(
                DesignCheckConstraint(
                    id="check_" + "1" * 32,
                    name="check_label",
                    expression=expression,
                    column_ids=[table.columns[0].id],
                )
            )
        result = DDL.compare_ddl(ddl, ddl.live)
        self.assertEqual(result.remaining_step_count, 3)  # drop, change type, add

    def test_check_comparison_keeps_literal_types_and_identifier_identity(self):
        columns = {"label": "text", "amount": "numeric(8,2)"}
        for left, right, same in (
            ("label IN ('A', 'B')", "label = ANY(ARRAY['A'::text, 'B'::text])", True),
            ("label IN (1, 2)", "label = ANY(ARRAY[1,2])", False),
            ("amount >= 0", "(amount >= (0)::numeric)", True),
            ("amount >= 0", "amount >= (0)::numeric(3,2)", False),
            ("label = 'abc'", "label = 'abc'::varchar(2)", False),
            ("label = 'abc'", "label = 'abc'::books.text", False),
            ("label = 'abc'", "label = 'abc'::\"TEXT\"", False),
            ("label = '☂'", "label = '☂'::\"text\"", False),
            ("amount > 0", 'amount > 0::"numeric"', False),
            ("label = 'A'::pg_catalog.text", "label = 'A'::\"text\"", False),
            ('"Label" = 1', '"label" = 1', False),
            ("amount > 0", "amount > (", False),
            ("amount > 0", "amount > 0) FROM (items", False),
        ):
            with self.subTest(left=left, right=right):
                self.assertEqual(DDL.equivalent_checks(left, right, columns), same)
        for size in (8, 64):
            left = " AND ".join(f"amount > {i}" for i in range(size))
            right = " AND ".join(f"(amount > {i})" for i in range(size))
            self.assertTrue(DDL.equivalent_checks(left, right, columns))
            self.assertFalse(DDL.equivalent_checks(left, right[:-1] + "0)", columns))
