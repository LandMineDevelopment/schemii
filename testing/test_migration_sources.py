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


class NamespaceBinding(TestCase):
    def test_type_and_call_lookup_use_design_names_not_a_catalog_list(self):
        from testing.test_postgres_dependencies import (
            design_type,
            export,
            function,
            review,
            view,
        )

        for kind, routine in (
            ("regrole", "pg_backend_pid"),
            ("int4multirange", "version"),
        ):
            design = table_design(kind)
            design.types = [design_type(1, f"CREATE TYPE {kind} AS ENUM ('ready')")]
            design.functions = [
                function(
                    f"CREATE FUNCTION {routine}() RETURNS int LANGUAGE sql AS $$ SELECT -1 $$"
                )
            ]
            design.views = [
                view(
                    1,
                    "facts",
                    f"SELECT /* é */ {routine}() AS local_pid, "
                    f"pg_catalog.{routine}() AS system_pid, '{routine}()' AS note",
                )
            ]
            plan = review(design)
            self.assertFalse(plan.blockers)
            for sql in (export(design), "\n".join(s.sql for s in plan.steps)):
                self.assertIn(f'"label" "books".{kind}', sql)
                self.assertIn(
                    f'/* é */ "books".{routine}() AS local_pid, '
                    f"pg_catalog.{routine}() AS system_pid", sql
                )
                self.assertIn(f"'{routine}()' AS note", sql)
            design.views[0].definition = f"SELECT '{kind}'::regtype AS kind"
            with self.assertRaisesRegex(DesignValidationError, "views.facts"):
                export(design)
            self.assertEqual(review(design).blockers[0].object_path, "views.facts")

    def test_relation_row_type_binds_including_arrays_but_not_literal_inputs(self):
        from testing.test_postgres_dependencies import export, review, view

        design = table_design("regrole[]")
        other = table_design().tables[0]
        other.id = "table_" + "3" * 32
        other.columns[0].id = "column_" + "4" * 32
        other.name = "regrole"
        design.tables.append(other)
        plan = review(design)
        self.assertFalse(plan.blockers)
        for sql in (export(design), "\n".join(step.sql for step in plan.steps)):
            self.assertIn('"label" "books".regrole[]', sql)
        design.views = [view(1, "facts", "SELECT 'regrole'::regtype AS typ")]
        with self.assertRaisesRegex(DesignValidationError, "views.facts"):
            export(design)
        self.assertEqual(review(design).blockers[0].object_path, "views.facts")

    def test_catalog_shadowing_requires_an_explicit_source(self):
        from testing.test_postgres_dependencies import design_type, export, review, view

        design = table_design("name")
        design.tables[0].name = "pg_class"
        design.tables[0].columns[0].name = "relname"
        query = view(1, "names", "SELECT relname FROM pg_class")
        design.views = [query]
        with self.assertRaisesRegex(DesignValidationError, "views.names.*pg_class"):
            export(design)
        rejected = review(design)
        self.assertFalse(rejected.steps)
        self.assertEqual(rejected.blockers[0].object_path, "views.names")
        self.assertIn(query.definition, DIALECT.export_design(design, "json"))
        for source in (
            "SELECT relname FROM books.pg_class",
            "SELECT relname FROM pg_catalog.pg_class",
            "WITH pg_class AS (SELECT 'ok' AS relname) SELECT relname FROM pg_class",
        ):
            query.definition = source
            self.assertIn(source, export(design))
            self.assertFalse(review(design).blockers)

        design = table_design("text")
        design.types = [design_type(1, "CREATE TYPE text AS ENUM ('ready')")]
        with self.assertRaisesRegex(DesignValidationError, "items.*text"):
            export(design)
        design.tables[0].columns[0].data_type = "pg_catalog.text"
        self.assertIn("pg_catalog.text", export(design))

    def test_only_owned_declarations_are_qualified(self):
        from testing.test_postgres_dependencies import review

        design = table_design('"Status"')
        design = SchemiiDesignContent.model_validate(
            dict(
                tables=design.tables,
                types=[
                    dict(
                        id="type_" + "1" * 32,
                        definition="""CREATE /* résumé */ TYPE "Status" AS ENUM ('ready')""",
                    )
                ],
                functions=[
                    dict(
                        id="routine_" + "2" * 32,
                        definition='CREATE /* é */ FUNCTION "f.g"() RETURNS trigger '
                        "LANGUAGE plpgsql AS $$ BEGIN RETURN NEW; END; $$",
                    ),
                    dict(
                        id="routine_" + "3" * 32,
                        definition="CREATE PROCEDURE proc() LANGUAGE sql AS $$ SELECT other.f() $$",
                    ),
                ],
                triggers=[
                    dict(
                        id="trigger_" + "4" * 32,
                        definition='CREATE TRIGGER "ON" BEFORE UPDATE ON /* ü */ items '
                        'FOR EACH ROW EXECUTE FUNCTION "f.g"()',
                    ),
                    dict(
                        id="trigger_" + "5" * 32,
                        definition="CREATE TRIGGER ext AFTER INSERT ON items "
                        'FOR EACH ROW EXECUTE PROCEDURE other."f.g"()',
                    ),
                ],
            )
        )
        saved = DIALECT.export_design(design, "json")
        script = DIALECT.export_design(
            design, "sql", namespace="books", include_drops=True
        )
        self.assertIn('DROP TRIGGER IF EXISTS "ON" ON "books"."items";', script)
        self.assertNotIn(" CASCADE;", script)
        plan = review(design)
        self.assertFalse(plan.blockers)
        for sql in [script, "\n".join(step.sql for step in plan.steps)]:
            for part in [
                'TYPE "books"."Status"',
                'TABLE "books"."items"',
                '/* é */ FUNCTION "books"."f.g"()',
                'PROCEDURE "books".proc()',
                "AS $$ SELECT other.f() $$",
                'ON /* ü */ "books".items',
                'EXECUTE FUNCTION "books"."f.g"()',
                'EXECUTE PROCEDURE other."f.g"()',
            ]:
                self.assertIn(part, sql)
        changed = design.model_copy(deep=True)
        routine = changed.functions[0]
        routine.definition = routine.definition.replace("RETURN NEW", "RETURN OLD")
        (step,) = review(changed, design).steps
        self.assertIn('/* é */ OR REPLACE FUNCTION "books"."f.g"', step.sql)
        self.assertEqual(DIALECT.export_design(design, "json"), saved)

    def test_stale_or_qualified_declarations_cannot_redirect_the_write(self):
        from testing.test_postgres_dependencies import function, review

        design = table_design()
        design.functions = [
            function("CREATE FUNCTION f() RETURNS int LANGUAGE sql AS $$ SELECT 1 $$")
        ]
        for name in ["other.f", "g"]:
            design.functions[
                0
            ].definition = (
                f"CREATE FUNCTION {name}() RETURNS int LANGUAGE sql AS $$ SELECT 1 $$"
            )
            with self.assertRaisesRegex(DesignValidationError, "functions.f"):
                DIALECT.export_design(design, "sql", namespace="books")
            plan = review(design)
            self.assertFalse(plan.steps)
            self.assertEqual(plan.blockers[0].object_path, "functions.f")

    def test_invalid_or_special_destination_names_do_not_rebind(self):
        for schema in ["", "$user", "pg_temp", "ä" * 32, "a\x00b"]:
            with (
                self.subTest(schema=schema),
                self.assertRaisesRegex(DesignValidationError, "destination"),
            ):
                DIALECT.export_design(table_design(), "sql", namespace=schema)

    def test_view_trigger_round_trip_and_historical_fingerprint(self):
        import hashlib
        import json
        from testing.test_import_fidelity import catalog

        source = json.loads(DIALECT.dump_schema(catalog(17)))
        view = dict(
            namespace="books",
            name="entry",
            columns=[],
            query_definition="SELECT 1 AS id",
        )
        source["views"] = [view]
        for with_trigger in (False, True):
            if with_trigger:
                view["triggers"] = [
                    dict(
                        name="edit",
                        table="entry",
                        enabled="origin",
                        definition="CREATE TRIGGER edit INSTEAD OF INSERT ON books.entry "
                        "FOR EACH ROW EXECUTE FUNCTION other.process()",
                    )
                ]
            facts = {
                k: v
                for k, v in source.items()
                if k not in {"captured_at", "fingerprint"}
            }
            encoded = json.dumps(facts, sort_keys=True, separators=(",", ":")).encode()
            source["fingerprint"] = hashlib.sha256(encoded).hexdigest()
            schema = DIALECT.load_schema(json.dumps(source))
            self.assertEqual(json.loads(DIALECT.dump_schema(schema)), source)
            self.assertEqual(len(schema.views[0].triggers), int(with_trigger))
            imported = DIALECT.import_design(schema)
            self.assertFalse(imported.issues)
            sql = DIALECT.export_design(imported.document, "sql", namespace="new")
            self.assertEqual('ON "new".entry' in sql, with_trigger)
            self.assertEqual("other.process()" in sql, with_trigger)
