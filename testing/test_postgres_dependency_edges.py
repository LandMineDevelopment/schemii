"""Cross-object dependencies exercised through offline export and DDL review."""

from unittest import TestCase

from schemii.common.backends.design import (
    DesignColumn,
    DesignTrigger,
    DesignValidationError,
    SchemiiDesignContent,
)
from testing.test_migration_sources import COLUMN, DIALECT, EMPTY, table_design
from testing.test_postgres_dependencies import (
    design_type,
    export,
    function,
    review,
    two_columns,
    view,
)


def expression_table(kind, target="books.d"):
    expr = f"CAST(label AS {target})"
    if kind == "checks":
        return table_design(
            checks=[
                dict(
                    id="check_" + "1" * 32,
                    name="valid",
                    expression=expr + " IS NOT NULL",
                )
            ]
        )
    if kind == "generated":
        design = table_design()
        design.tables[0].columns.append(
            DesignColumn(
                id="column_" + "3" * 32,
                name="computed",
                data_type="text",
                generated_expression=expr + "::text",
                generated_source_column_ids=[COLUMN],
            )
        )
        return design
    index: dict[str, object] = dict(id="index_" + "1" * 32, name="by_label")
    if kind == "predicate":
        index.update(
            columnIds=[COLUMN],
            predicate=f"label IS DISTINCT FROM CAST(NULL AS {target})",
        )
    else:
        index.update(expression=f"({expr})")
    return table_design(indexes=[index])


class PostgreSQLDependencyEdges(TestCase):
    def blocked(self, desired, live, *owners):
        plan = review(desired, live)
        self.assertFalse(plan.steps)
        self.assertTrue(plan.blockers)
        for owner in owners:
            self.assertIn(owner, plan.blockers[0].message)

    def refused(self, design, *owners):
        saved = DIALECT.export_design(design, "json")
        with self.assertRaises(DesignValidationError) as error:
            export(design)
        for owner in owners:
            self.assertIn(owner, str(error.exception))
        self.blocked(design, EMPTY, *owners)
        self.assertEqual(DIALECT.export_design(design, "json"), saved)

    def test_table_row_types_order_both_directions_including_arrays(self):
        design = table_design('books."z_items"[]')
        other = two_columns().tables[0]
        other.name = "z_items"
        other.id = "table_" + "3" * 32
        other.columns.pop(0)
        design.tables.append(other)
        for _ in range(2):
            sql = export(design, True)
            self.assertLess(
                sql.index('CREATE TABLE "books"."z_items"'), sql.index('CREATE TABLE "books"."items"')
            )
            self.assertLess(
                sql.index('DROP TABLE IF EXISTS "books"."items"'),
                sql.index('DROP TABLE IF EXISTS "books"."z_items"'),
            )
            order = ["tables.z_items", "tables.items"]
            for plan, expected in [
                (review(design), order),
                (review(EMPTY, design), order[::-1]),
            ]:
                self.assertFalse(plan.blockers)
                self.assertEqual([s.object_path for s in plan.steps], expected)
            design.tables.reverse()
        other.columns[0].data_type = "items"
        self.refused(design, "items", "z_items")

    def test_unavailable_view_row_type_names_the_column_and_view(self):
        for sql in ("SELECT 1 AS n", "SELECT label FROM items"):
            with self.subTest(sql=sql):
                design = table_design("books.z")
                design.views = [view(1, "z", sql)]
                self.refused(design, "items.label", "z")

    def test_new_and_replaced_views_cannot_read_a_removed_column(self):
        for fresh in (False, True):
            with self.subTest(fresh=fresh):
                live = two_columns()
                if not fresh:
                    live.views = [view(1, "v", "SELECT id FROM items")]
                desired = live.model_copy(deep=True)
                desired.tables[0].columns.pop(0)
                desired.views = [
                    view(1, "v", "SELECT t.LABEL::integer AS id FROM books.items t")
                ]
                self.blocked(desired, live, "items.label", "views.v")
                desired.views = [view(1, "v", "SELECT id FROM items")]
                self.assertFalse(review(desired, live).blockers)
                if fresh:
                    desired.views = [view(1, "v", "SELECT * FROM items")]
                    self.assertFalse(review(desired, live).blockers)

    def test_changed_check_or_index_releases_the_old_domain_before_drop(self):
        for kind in ("checks", "predicate", "expression"):
            with self.subTest(kind=kind):
                live = expression_table(kind)
                live.types = [design_type(1, "CREATE DOMAIN d AS text")]
                plan = review(expression_table(kind, "text"), live)
                self.assertFalse(plan.blockers)
                self.assertEqual(
                    [s.operation for s in plan.steps], ["drop", "drop", "create"]
                )
                self.assertEqual(plan.steps[1].object_path, "types.d")

    def test_retained_expression_dependencies_block_drops_and_externals_are_listed(
        self,
    ):
        for kind in ("checks", "predicate", "generated", "expression"):
            with self.subTest(kind=kind, action="drop"):
                live = expression_table(kind)
                live.types = [design_type(1, "CREATE DOMAIN d AS text")]
                self.blocked(live.model_copy(update={"types": []}), live, "items", "d")
                self.assertFalse(review(EMPTY, live).blockers)
                if kind == "checks":
                    live.tables[0].checks[0].expression = "books.d(label) IS NOT NULL"
                    self.blocked(
                        live.model_copy(update={"types": []}), live, "valid", "d"
                    )
            with self.subTest(kind=kind, action="create"):
                design = expression_table(kind, 'other."D"')
                note = '-- External prerequisite: type "other"."D"'
                self.assertIn(note, export(design))
                for plan in (review(design), review(design, table_design())):
                    self.assertFalse(plan.blockers)
                    self.assertIn(note, plan.steps[-1].sql)

    def test_default_and_rebuild_steps_retain_their_own_prerequisites(self):
        before = two_columns()
        after = before.model_copy(deep=True)
        after.tables[0].columns[0].default_expression = "'x'::other.t::text"
        note = '-- External prerequisite: type "other"."t"'
        with self.subTest(action="default"):
            self.assertIn(note, export(after))
            self.assertIn(note, review(after, before).steps[0].sql)
        after.tables[0].checks = (
            expression_table("checks", "other.check_type").tables[0].checks
        )
        after.tables[0].indexes = (
            expression_table("predicate", "other.index_type").tables[0].indexes
        )
        reordered = after.model_copy(deep=True)
        reordered.tables[0].columns.reverse()
        plan = review(reordered, after)
        self.assertFalse(plan.blockers)
        restored = {
            step.object_path: step.sql
            for step in plan.steps
            if step.operation.startswith("restore")
        }
        for path, kind in [
            ("columns.label", "t"),
            ("constraints.valid", "check_type"),
            ("indexes.by_label", "index_type"),
        ]:
            with self.subTest(path=path):
                self.assertIn(
                    f'type "other"."{kind}"', restored["tables.items." + path]
                )

    def test_replaced_table_cannot_silently_lose_a_retained_trigger(self):
        live = table_design()
        live.triggers = [
            DesignTrigger.model_validate(
                dict(
                    id="trigger_" + "1" * 32,
                    definition="CREATE TRIGGER audit BEFORE INSERT ON items FOR EACH ROW EXECUTE FUNCTION log_row()",
                )
            )
        ]
        desired = live.model_copy(deep=True)
        desired.tables[0].id = "table_" + "4" * 32
        desired.tables[0].columns[0].id = "column_" + "4" * 32
        self.blocked(desired, live, "items", "audit")

    def test_early_bound_relation_and_type_names_respect_sql_quoting(self):
        for cast, name in (
            ("'books.z'::regclass", "z"),
            ("CAST('books.z' AS pg_catalog.regtype)", "z"),
            ("regclass 'BOOKS.Z'", "z"),
            ("'books.z[]'::regtype", "z"),
            ("""'books."Z.dot"'::pg_catalog.regclass""", "Z.dot"),
        ):
            with self.subTest(cast=cast):
                design = SchemiiDesignContent(
                    views=[
                        view(1, "a", f"SELECT {cast} AS ref"),
                        view(2, name, "SELECT 1 AS n"),
                    ]
                )
                sql = export(design, True)
                self.assertLess(
                    sql.index(f'CREATE VIEW "books"."{name}"'), sql.index('CREATE VIEW "books"."a"')
                )
                self.assertLess(
                    sql.index('DROP VIEW IF EXISTS "books"."a"'),
                    sql.index(f'DROP VIEW IF EXISTS "books"."{name}"'),
                )
                self.assertEqual(
                    [s.object_path for s in review(design).steps],
                    [f"views.{name}", "views.a"],
                )
                self.assertEqual(
                    [s.object_path for s in review(EMPTY, design).steps],
                    ["views.a", f"views.{name}"],
                )
                self.blocked(
                    design.model_copy(update={"views": design.views[:1]}),
                    design,
                    "views.a",
                    name,
                )
        external = view(
            1,
            "z",
            """SELECT 'other.z'::regclass AS x, 'books."Z"'::regtype AS y, '::regclass' AS s""",
        )
        design = SchemiiDesignContent(views=[external])
        for sql in [export(design), review(design).steps[0].sql]:
            self.assertIn('relation "other"."z"', sql)
            self.assertIn('type "books"."Z"', sql)
            self.assertIn(external.definition, sql)

    def test_unknown_object_id_is_refused_and_ordinary_literals_are_untouched(self):
        design = SchemiiDesignContent(
            views=[view(1, "a", "SELECT '12345'::regclass AS ref")]
        )
        self.refused(design, "a", "regclass")
        design.views[0].definition = "SELECT 'books.a'::text AS ref, 'regclass' AS kind"
        self.assertNotIn("prerequisite", export(design))
        self.assertFalse(review(design).blockers)

    def test_index_binding_cannot_survive_an_early_index_drop(self):
        design = expression_table("expression", "text")
        design.views = [view(1, "refs", "SELECT 'books.by_label'::regclass AS ref")]
        self.refused(design, "refs", "by_label")
        self.blocked(table_design(), design, "refs", "by_label")

    def test_removed_columns_follow_scoped_wildcards_and_row_fields(self):
        live = two_columns()
        desired = live.model_copy(deep=True)
        desired.tables[0].columns.pop(0)
        for query in (
            "WITH x AS (SELECT * FROM books.items) SELECT x.{} FROM x",
            "SELECT q.{} FROM (SELECT i.* FROM books.items i) q",
            "SELECT (i).{} FROM books.items i",
            "SELECT (q.r).{} FROM (SELECT i AS r FROM books.items i) q",
            "WITH q AS (SELECT i AS r FROM items i) SELECT (r).{} FROM q",
            "SELECT (NULL::books.items).{}",
            "SELECT ((SELECT i FROM items i LIMIT 1)).{}",
            "SELECT q.{} FROM (SELECT (i).* FROM books.items i) q",
            "SELECT i.{} FROM items i TABLESAMPLE SYSTEM (10)",
            "WITH x AS (SELECT * FROM items), y AS (SELECT * FROM x) SELECT q.{} FROM y q",
            "SELECT x.{} FROM (SELECT * FROM items i, other.orders o) x",
            "SELECT i.id FROM items i WHERE EXISTS (SELECT 1 WHERE i.{} IS NOT NULL)",
        ):
            with self.subTest(query=query):
                desired.views = [view(1, "v", query.format("label"))]
                self.blocked(desired, live, "views.v", "items.label")
                desired.views = [view(1, "v", query.format("id"))]
                self.assertFalse(review(desired, live).blockers)
        for sql in (
            "SELECT * FROM (SELECT * FROM items) q",
            "SELECT o.label FROM (SELECT * FROM items) q, other.orders o",
            "SELECT (NULL::other.items).label FROM items i",
            "SELECT q.label FROM (SELECT id AS label FROM items) q",
            "WITH x AS (SELECT i.* FROM items i) SELECT i.label FROM other.orders i, x",
        ):
            with self.subTest(query=sql):
                desired.views = [view(1, "v", sql)]
                self.assertFalse(review(desired, live).blockers)
        desired.views = [
            view(1, "v", "SELECT q.value FROM (SELECT * FROM items) q(value, id)")
        ]
        self.blocked(desired, live, "views.v", "items.label")

    def test_implicit_regtype_defaults_require_their_named_type(self):
        domain = design_type(1, "CREATE DOMAIN a AS regtype DEFAULT 'books.z'")
        enum = design_type(2, "CREATE TYPE z AS ENUM ('a')")
        design = SchemiiDesignContent(types=[domain, enum])
        sql = export(design, True)
        self.assertLess(sql.index('CREATE TYPE "books".z'), sql.index('CREATE DOMAIN "books".a'))
        self.assertLess(
            sql.index('DROP DOMAIN IF EXISTS "books"."a"'), sql.index('DROP TYPE IF EXISTS "books"."z"')
        )
        order = ["types.z", "types.a"]
        self.assertEqual([s.object_path for s in review(design).steps], order)
        self.assertEqual(
            [s.object_path for s in review(EMPTY, design).steps], order[::-1]
        )
        missing = SchemiiDesignContent(types=[domain])
        self.blocked(missing, design, "types.a", "z")
        note = 'type "books"."z"'
        self.assertIn(note, export(missing))
        self.assertIn(note, review(missing).steps[0].sql)
        column = table_design(
            "pg_catalog.regtype", column={"defaultExpression": "'books.z'"}
        )
        self.assertIn(note, export(column))
        self.assertIn(note, review(column).steps[0].sql)
        self.blocked(column, column.model_copy(update={"types": [enum]}), "items", "z")

    def test_implicit_regclass_arguments_bind_only_in_catalog_positions(self):
        z = view(2, "z", "SELECT 1 AS n", "materialized_view")
        for call in (
            "pg_catalog.pg_relation_size('books.z')",
            "pg_relation_size('books.z', 'main')",
            "pg_total_relation_size('books.z')",
            "pg_basetype('books.z')",
        ):
            with self.subTest(call=call):
                a = view(1, "a", f"SELECT {call} AS n")
                design = SchemiiDesignContent(views=[a, z])
                sql = export(design, True)
                self.assertLess(
                    sql.index('CREATE MATERIALIZED VIEW "books"."z"'),
                    sql.index('CREATE VIEW "books"."a"'),
                )
                self.assertLess(
                    sql.index('DROP VIEW IF EXISTS "books"."a"'),
                    sql.index('DROP MATERIALIZED VIEW IF EXISTS "books"."z"'),
                )
                order = ["views.z", "views.a"]
                self.assertEqual([s.object_path for s in review(design).steps], order)
                self.assertEqual(
                    [s.object_path for s in review(EMPTY, design).steps], order[::-1]
                )
                missing = SchemiiDesignContent(views=[a])
                self.blocked(missing, design, "views.a", "z")
                for text in (export(missing), review(missing).steps[0].sql):
                    self.assertIn('"books"."z"', text)
                    self.assertNotIn('"main"', text)
        for call in (
            "other.pg_relation_size('books.a')",
            "to_regclass('books.a')",
            "length('books.a')",
        ):
            with self.subTest(call=call):
                design = SchemiiDesignContent(
                    views=[view(1, "a", f"SELECT {call} AS n")]
                )
                self.assertNotIn("prerequisite", export(design))
                self.assertFalse(review(design).blockers)

    def test_routine_view_binding_is_refused_in_both_directions(self):
        def routine(arg, result="integer"):
            return function(
                f"CREATE FUNCTION inspect_row(r {arg}) RETURNS {result} LANGUAGE sql AS $$ SELECT 1 $$"
            )

        design = SchemiiDesignContent(views=[view(1, "z", "SELECT 1 AS n")])
        for declaration in (routine("books.z"), routine("int", "books.z")):
            design.functions = [declaration]
            self.refused(design, "functions.inspect_row", "view z")
            self.blocked(EMPTY, design, "functions.inspect_row", "view z")
        design.functions = [routine("other.z")]
        for text in (export(design), review(design).steps[0].sql):
            self.assertIn('type "other"."z"', text)

    def test_parsed_routine_bodies_bind_relations_at_creation(self):
        signature = "CREATE FUNCTION f() RETURNS integer LANGUAGE SQL "
        design = SchemiiDesignContent(views=[view(1, "z", "SELECT 1 AS n")])
        for body in (
            "BEGIN ATOMIC SELECT n FROM books.z; END",
            "RETURN (SELECT n FROM books.z)",
        ):
            with self.subTest(body=body):
                design.functions = [function(signature + body)]
                self.refused(design, "functions.f", "view z")
                missing = SchemiiDesignContent(functions=design.functions)
                self.blocked(missing, design, "functions.f", "view z")
                for sql in (export(missing), review(missing).steps[0].sql):
                    self.assertIn('relation "books"."z"', sql)
        for body in (
            "AS $$ SELECT n FROM books.z $$",
            "BEGIN ATOMIC WITH z AS (SELECT 1 AS n) SELECT n FROM z; END",
        ):
            design.functions = [function(signature + body)]
            self.assertFalse(review(design).blockers)
            self.assertNotIn("prerequisite", export(design))
        live = two_columns()
        desired = live.model_copy(deep=True)
        desired.tables[0].columns.pop(0)
        desired.functions = [
            function(signature + "RETURN (SELECT length(label) FROM items)")
        ]
        self.blocked(desired, live, "functions.f", "items.label")
        live.functions = desired.functions
        desired.functions = [function(signature + "AS $$ SELECT 1 $$")]
        self.blocked(desired, live, "functions.f", "items.label")
        desired.functions = []
        self.assertFalse(review(desired, live).blockers)

    def test_domains_inherit_object_bindings_through_aliases(self):
        for kind in ("regtype", "regclass"):
            with self.subTest(kind=kind):
                types = [
                    design_type(1, "CREATE DOMAIN lookup AS base"),
                    design_type(2, f"CREATE DOMAIN base AS pg_catalog.{kind}"),
                ]
                design = SchemiiDesignContent(
                    types=types,
                    views=[
                        view(1, "a", "SELECT 'books.z'::books.lookup AS ref"),
                        view(2, "z", "SELECT 1 AS n"),
                    ],
                )
                sql = export(design, True)
                self.assertLess(
                    sql.index('CREATE VIEW "books"."z"'), sql.index('CREATE VIEW "books"."a"')
                )
                for plan, expected in [
                    (review(design), ["views.z", "views.a"]),
                    (review(EMPTY, design), ["views.a", "views.z"]),
                ]:
                    self.assertEqual(
                        [s.object_path for s in plan.steps if s.object_kind == "view"],
                        expected,
                    )
                self.blocked(
                    design.model_copy(update={"views": design.views[:1]}),
                    design,
                    "views.a",
                    "z",
                )
                column = table_design(
                    "lookup", column={"defaultExpression": "'books.z'"}
                )
                column.types = types
                self.assertIn('"books"."z"', export(column))
                column.views = design.views[1:]
                self.refused(column, "items.label", "view z")

    def test_trigger_when_holds_type_until_detached(self):
        def trigger(target):
            return DesignTrigger.model_validate(
                dict(
                    id="trigger_" + "1" * 32,
                    definition="CREATE TRIGGER audit BEFORE UPDATE ON items FOR EACH ROW "
                    f"WHEN (NEW.label::{target} IS NOT NULL) EXECUTE FUNCTION log_row()",
                )
            )

        live = two_columns()
        live.triggers = [trigger("books.d")]
        live.types = [design_type(1, "CREATE DOMAIN d AS text")]
        desired = live.model_copy(update={"types": []})
        self.blocked(desired, live, "triggers.items.audit", "d")
        desired.triggers = [trigger("other.d")]
        plan = review(desired, live)
        self.assertFalse(plan.blockers)
        self.assertEqual(
            [step.operation for step in plan.steps], ["drop", "drop", "create"]
        )
        self.assertIn('type "other"."d"', plan.steps[-1].sql)
        self.assertIn('type "other"."d"', export(desired))
        rebuilt = desired.model_copy(deep=True)
        rebuilt.tables[0].columns.reverse()
        plan = review(rebuilt, desired)
        self.assertFalse(plan.blockers)
        self.assertEqual(plan.steps[-1].operation, "restore_after_physical_reorder")
        self.assertIn('type "other"."d"', plan.steps[-1].sql)
