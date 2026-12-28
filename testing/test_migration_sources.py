"""Offline design and migration boundaries for PostgreSQL."""

from unittest import TestCase

from schemii.common.backends import TargetIdentity, TargetResource, registry
from schemii.common.backends.ddl import DDLPlan, DDLDialect
from schemii.common.backends.design import (
    DesignColumn,
    DesignView,
    DesignValidationError,
    SchemiiDesignContent,
)
from schemii.common.connections.operations import TargetBinding

DIALECT = registry.design_dialect({"engine": "postgresql", "version": 1})
EMPTY = SchemiiDesignContent()
COLUMN = "column_" + "1" * 32


def table_design(kind="text", **objects):
    column = dict(id=COLUMN, name="label", dataType=kind, nullable=False)
    column.update(objects.pop("column", {}))
    table = dict(id="table_" + "2" * 32, name="items", columns=[column], **objects)
    return SchemiiDesignContent.model_validate({"tables": [table]})


def compare(desired, live=EMPTY):
    identity = TargetIdentity(
        TargetResource("postgresql", ()), None, "profile", 1, "role"
    )
    plan = DDLPlan(
        binding=TargetBinding("author", "schemii", identity),
        target_identity={},
        namespace="books",
        catalog_fingerprint="0" * 64,
        live=live,
        desired=desired,
        steps=(),
        conversions=(),
        rebuilds=(),
        required_empty_tables=(),
        rebuild_table_ids=(),
        blockers=(),
    )
    assert isinstance(DIALECT, DDLDialect)
    return DIALECT.compare_ddl(plan, live)


class MigrationSources(TestCase):
    def assert_rejected(self, design, reason):
        with self.assertRaisesRegex(DesignValidationError, reason):
            DIALECT.edit_design(EMPTY, design)
        with self.assertRaisesRegex(DesignValidationError, reason):
            DIALECT.export_design(design, "sql")
        self.assertIn("items", DIALECT.export_design(design, "json"))
        result = compare(design)
        self.assertEqual(result.remaining_step_count, 0)
        self.assertRegex(result.blockers[0].message, reason)

    def test_missing_columns_despite_empty_or_incomplete_dependencies(self):
        check = dict(id="check_" + "3" * 32, name="required", expression="absent > 0")
        index = dict(id="index_" + "4" * 32, name="labels", columnIds=[COLUMN])
        self.assert_rejected(table_design(checks=[check]), "absent")
        partial = dict(index, predicate="label <> absent", predicateColumnIds=[COLUMN])
        self.assert_rejected(table_design(indexes=[partial]), "absent")
        expression = dict(index, expression='lower("Absent")')
        self.assert_rejected(table_design(indexes=[expression]), "Absent")
        self.assert_rejected(
            table_design(column={"generatedExpression": "absent"}), "absent"
        )

    def test_literals_functions_quoted_columns_and_ordered_keys(self):
        check = dict(id="check_" + "3" * 32, name="ok", expression="TRUE")
        index = dict(
            id="index_" + "4" * 32,
            name="labels",
            expression='lower("label") DESC NULLS LAST',
            predicate="pg_catalog.lower(items.LABEL) <> 'absent'::text",
        )
        design = table_design(checks=[check], indexes=[index])
        DIALECT.validate_design(design)
        self.assertIn("NULLS LAST", DIALECT.export_design(design, "sql"))
        self.assertFalse(compare(design).blockers)

    def test_sequence_types_and_aliases(self):
        for mode in ("always", "by_default"):
            for kind in ("text", "numeric", "integer[]", "serial", '"INT4"'):
                with self.subTest(kind=kind, mode=mode):
                    self.assert_rejected(
                        table_design(kind, column={"identity": mode}), "Identity"
                    )
            for kind in (
                "smallint",
                "INT",
                "integer",
                "bigint",
                "int2",
                "pg_catalog.int4",
                "int8",
            ):
                design = table_design(kind, column={"identity": mode})
                self.assertIn("AS IDENTITY", DIALECT.export_design(design, "sql"))

    def test_only_physical_references_to_the_defined_view_block_the_step(self):
        view = dict(id="view_" + "5" * 32, name="preview", kind="view")
        for source, recursive in (
            ("SELECT id FROM PREVIEW", True),
            ('SELECT id FROM "books"."preview"', True),
            ("SELECT id FROM db.books.preview", True),
            ("SELECT id FROM other.preview", False),
            ('SELECT id FROM "Preview"', False),
            ("WITH preview AS (SELECT 1 AS id) SELECT id FROM preview", False),
            (
                "(WITH preview AS (SELECT 1 AS id) SELECT id FROM preview) "
                "UNION ALL SELECT id FROM preview",
                True,
            ),
            ("WITH preview AS (SELECT id FROM preview) SELECT id FROM preview", True),
            (
                "WITH preview AS (SELECT 1 AS id), x AS (SELECT id FROM preview) "
                "SELECT id FROM x",
                False,
            ),
        ):
            with self.subTest(source=source):
                design = SchemiiDesignContent.model_validate(
                    {"views": [dict(view, definition=source)]}
                )
                DIALECT.validate_design(design)
                result = compare(design)
                self.assertEqual(result.remaining_step_count, 0 if recursive else 1)
                self.assertEqual(
                    [b.code for b in result.blockers],
                    ["recursive_reference"] if recursive else [],
                )

    def test_view_dependencies_follow_changed_columns_and_whole_rows(self):
        for source, dependent in (
            ("SELECT a.id FROM books.items AS a", False),
            ("SELECT count(*) FROM books.items", False),
            ("WITH items AS (SELECT 1 AS label) SELECT label FROM items", False),
            ("SELECT b.label FROM items a JOIN external.items b ON a.id = b.id", False),
            ("SELECT label FROM items", True),
            ("SELECT a.id FROM books.items a WHERE a.label > 0", True),
            ("SELECT id FROM items JOIN external.prices USING (label)", True),
            ("SELECT * FROM items", True),
            ("SELECT a.* FROM books.items a", True),
            ("SELECT a FROM items a", True),
        ):
            with self.subTest(source=source):
                live = table_design("integer")
                live.tables[0].columns.append(
                    DesignColumn(
                        id="column_" + "9" * 32, name="id", data_type="integer"
                    )
                )
                live.views.append(
                    DesignView(
                        id="view_" + "6" * 32,
                        name="summary",
                        kind="view",
                        definition=source,
                    )
                )
                desired = live.model_copy(deep=True)
                desired.tables[0].columns[0].data_type = "bigint"
                result = compare(desired, live)
                self.assertEqual(
                    [b.code for b in result.blockers],
                    ["column_type_dependency_requires_review"] if dependent else [],
                )
                self.assertEqual(result.remaining_step_count, 0 if dependent else 1)
